import html

from flask import current_app, url_for

from .db_firestore import add_notification, get_config
from .db_users import get_all_users, get_user_by_uid
from .email_utils import (
    email_button, email_details_table, email_image, render_branded_email,
    send_email as _send_email,
)
from .gcs_utils import list_equipment_photos, refresh_urls


DEFAULT_ROLE_SETTINGS = {'admin': True, 'quartermaster': False}


def _item_thumbnail_url(item):
    photos = item.get('zdjecia')
    if photos is None:
        photos = list_equipment_photos(item.get('id') or item.get('item_id') or '')
    elif isinstance(photos, str):
        photos = [photos]
    else:
        photos = refresh_urls(photos)
    return next((url for url in photos if url), None)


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
    html_body = render_branded_email(
        'Nowa prośba o wypożyczenie',
        (
            email_image(_item_thumbnail_url(item), item_label)
            + f'<p><strong>{html.escape(requester_name)}</strong> prosi o wypożyczenie sprzętu:</p>'
            + email_details_table([
                ('Sprzęt', f'{item_label} ({request_data.get("item_id")})'),
                ('Osoba wypożyczająca', request_data.get('przez_kogo') or 'Nie podano'),
                ('Termin', f'{request_data.get("od_kiedy")} – {request_data.get("do_kiedy")}'),
                ('E-mail zgłaszającego', request_data.get('requester_email') or 'Nie podano'),
                ('Kontakt', request_data.get('kontakt') or 'Nie podano'),
            ])
            + email_button('Rozpatrz prośbę', request_url)
        ),
        preheader=f'{requester_name} prosi o wypożyczenie: {item_label}.',
    )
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
    result_color = '#176b53' if approved else '#a33b2f'
    rationale_html = (
        f'<div style="padding:14px 16px;margin:20px 0;background-color:#f7f9f8;'
        f'border-left:4px solid {result_color};border-radius:4px;">'
        f'<strong>Informacja od rozpatrującego</strong><br>{html.escape(rationale)}</div>'
        if rationale
        else '<p style="color:#66736d;">Nie podano dodatkowej informacji.</p>'
    )
    html_body = render_branded_email(
        f'Prośba o wypożyczenie została {verdict}',
        (
            email_image(_item_thumbnail_url(item), item_label)
            + '<p>Twoja prośba została rozpatrzona. Oto szczegóły decyzji:</p>'
            + email_details_table([
                ('Werdykt', verdict.capitalize()),
                ('Sprzęt', f'{item_label} ({request_data.get("item_id")})'),
                ('Osoba wypożyczająca', request_data.get('przez_kogo') or 'Nie podano'),
                ('Termin', f'{request_data.get("od_kiedy")} – {request_data.get("do_kiedy")}'),
            ])
            + rationale_html
            + email_button('Zaloguj się i zobacz powiadomienie', login_url)
        ),
        preheader=message,
    )
    _send_email([recipient_email], f'Prośba o wypożyczenie została {verdict}', text, html_body)
