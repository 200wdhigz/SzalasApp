import html
import os
import smtplib
from email.message import EmailMessage

from flask import current_app, url_for

from .db_firestore import add_notification, get_config
from .db_users import get_all_users, get_user_by_uid


DEFAULT_ROLE_SETTINGS = {'admin': True, 'quartermaster': False}


def _role_settings():
    settings = get_config().get('loan_request_notify_roles')
    if not isinstance(settings, dict):
        settings = {}
    return {
        role: bool(settings.get(role, enabled))
        for role, enabled in DEFAULT_ROLE_SETTINGS.items()
    }


def _reviewer_recipients():
    enabled_roles = _role_settings()
    recipients = []
    for user in get_all_users():
        if not user.get('active', True):
            continue
        role = 'admin' if user.get('is_admin') else user.get('role')
        if enabled_roles.get(role) and user.get('email') and user.get('id'):
            recipients.append(user)
    return recipients


def _send_email(recipients, subject, text, html_body):
    recipients = sorted({str(email).strip() for email in recipients if email and str(email).strip()})
    if not recipients:
        return
    smtp_user = os.getenv('SMTP_USER')
    smtp_password = os.getenv('SMTP_PASSWORD')
    if not smtp_user or not smtp_password:
        raise RuntimeError('SMTP credentials not configured')

    message = EmailMessage()
    message['Subject'] = subject
    message['From'] = os.getenv('FROM_EMAIL', smtp_user)
    message['To'] = ', '.join(recipients)
    message.set_content(text)
    message.add_alternative(html_body, subtype='html')

    host = os.getenv('SMTP_HOST', 'smtp.gmail.com')
    port = int(os.getenv('SMTP_PORT', '587'))
    with smtplib.SMTP(host, port, timeout=15) as server:
        server.starttls()
        server.login(smtp_user, smtp_password)
        server.send_message(message)


def notify_new_loan_request(request_data, item):
    item_label = item.get('nazwa') or item.get('typ') or request_data.get('item_id')
    request_path = url_for(
        'views.loans_list',
        tab='requests',
        request_id=request_data['id'],
        _anchor=f"request-{request_data['id']}",
    )
    request_url = url_for(
        'views.loans_list',
        tab='requests',
        request_id=request_data['id'],
        _anchor=f"request-{request_data['id']}",
        _external=True,
    )
    requester_name = request_data.get('requester_name') or 'Reporter'
    recipients = _reviewer_recipients()
    for recipient in recipients:
        try:
            add_notification(recipient['id'], {
                'type': 'loan_request',
                'title': 'Nowa prośba o wypożyczenie',
                'message': f"{requester_name} prosi o wypożyczenie: {item_label}.",
                'link': request_path,
                'request_id': request_data['id'],
            })
        except Exception:
            current_app.logger.exception('Nie udało się zapisać powiadomienia o nowym żądaniu.')

    addresses = [user.get('email') for user in recipients]
    if not addresses:
        return
    text = (
        f"Nowa prośba o wypożyczenie sprzętu {item_label} ({request_data.get('item_id')}).\n"
        f"Przez kogo: {request_data.get('przez_kogo')}\n"
        f"Od: {request_data.get('od_kiedy')} do: {request_data.get('do_kiedy')}\n"
        f"Zgłaszający: {requester_name}\n"
        f"E-mail zgłaszającego: {request_data.get('requester_email') or 'brak'}\n"
        f"Kontakt: {request_data.get('kontakt') or 'brak'}\n\n"
        f"Rozpatrz prośbę: {request_url}"
    )
    escaped = html.escape(text).replace('\n', '<br>')
    html_body = f'<html><body><p>{escaped}</p><p><a href="{html.escape(request_url, quote=True)}">Przejdź do prośby</a></p></body></html>'
    _send_email(addresses, 'Nowa prośba o wypożyczenie sprzętu', text, html_body)


def notify_loan_request_decision(request_data, item):
    requester_id = request_data.get('requester_id')
    requester = None
    if requester_id:
        try:
            requester = get_user_by_uid(requester_id)
        except Exception:
            current_app.logger.exception('Nie udało się odczytać konta wnioskującego.')
    item_label = item.get('nazwa') or item.get('typ') or request_data.get('item_id')
    approved = request_data.get('status') == 'approved'
    verdict = 'zaakceptowana' if approved else 'odrzucona'
    rationale = (request_data.get('rationale') or '').strip()
    message = (
        f"Prośba o wypożyczenie {item_label} od {request_data.get('od_kiedy')} "
        f"do {request_data.get('do_kiedy')} została {verdict}."
    )
    if rationale:
        message = f'{message}\nInformacja od rozpatrującego: {rationale}'
    notification_path = url_for('views.sprzet_card', sprzet_id=request_data.get('item_id'))
    if requester_id:
        try:
            add_notification(requester_id, {
                'type': 'loan_request_decision',
                'title': f'Prośba o wypożyczenie {verdict}',
                'message': message,
                'link': notification_path,
                'request_id': request_data.get('id'),
                'item_id': request_data.get('item_id'),
            })
        except Exception:
            current_app.logger.exception('Nie udało się zapisać powiadomienia o rozstrzygnięciu prośby.')

    recipient_email = (requester or {}).get('email') or request_data.get('requester_email')
    if not recipient_email:
        return
    login_url = url_for(
        'auth.login',
        next=notification_path,
        _external=True,
    )
    text = (
        f"Twoja prośba o wypożyczenie sprzętu {item_label} ({request_data.get('item_id')}) "
        f"od {request_data.get('od_kiedy')} do {request_data.get('do_kiedy')} została {verdict}.\n"
        f"Osoba wypożyczająca: {request_data.get('przez_kogo')}\n"
        f"Informacja od rozpatrującego: {rationale or 'Nie podano dodatkowej informacji.'}\n\n"
        f"Zaloguj się, aby zobaczyć powiadomienie: {login_url}"
    )
    escaped = html.escape(text).replace('\n', '<br>')
    html_body = f'<html><body><p>{escaped}</p><p><a href="{html.escape(login_url, quote=True)}">Zaloguj się i zobacz powiadomienie</a></p></body></html>'
    _send_email([recipient_email], f'Prośba o wypożyczenie została {verdict}', text, html_body)
