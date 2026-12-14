import html
import os
import smtplib
from email.message import EmailMessage


def email_button(label, url):
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:24px 0;">'
        '<tr><td align="center" bgcolor="#176b53" style="border-radius:7px;">'
        f'<a href="{html.escape(url, quote=True)}" '
        'style="display:inline-block;padding:13px 22px;color:#ffffff;text-decoration:none;'
        f'font-family:Arial,sans-serif;font-size:15px;font-weight:bold;">{html.escape(label)}</a>'
        '</td></tr></table>'
    )


def email_details_table(rows):
    table_rows = ''.join(
        '<tr>'
        '<td style="padding:10px 12px;border-bottom:1px solid #e8eeeb;color:#66736d;font-size:14px;">'
        f'{html.escape(str(label))}</td>'
        '<td style="padding:10px 12px;border-bottom:1px solid #e8eeeb;color:#26332d;font-size:14px;font-weight:600;">'
        f'{html.escape(str(value))}</td>'
        '</tr>'
        for label, value in rows
    )
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="border:1px solid #e8eeeb;border-radius:8px;border-collapse:separate;margin:20px 0;">'
        f'{table_rows}</table>'
    )


def email_image(url, alt_text):
    if not url:
        return ''
    return (
        '<div style="margin:0 0 20px;text-align:center;">'
        f'<img src="{html.escape(url, quote=True)}" alt="{html.escape(alt_text)}" width="180" '
        'style="display:inline-block;width:180px;max-width:100%;height:auto;border-radius:9px;'
        'border:1px solid #e8eeeb;">'
        '</div>'
    )


def render_branded_email(title, content_html, preheader=''):
    return f"""<!doctype html>
<html lang="pl">
<body style="margin:0;padding:0;background-color:#f2f5f3;font-family:Arial,Helvetica,sans-serif;color:#26332d;">
    <div style="display:none;font-size:1px;line-height:1px;max-height:0;max-width:0;opacity:0;overflow:hidden;mso-hide:all;">
        {html.escape(preheader)}
    </div>
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color:#f2f5f3;">
        <tr><td align="center" style="padding:32px 12px;">
            <table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0"
                   style="width:100%;max-width:600px;background-color:#ffffff;border-radius:12px;overflow:hidden;">
                <tr><td bgcolor="#174c3b" style="padding:24px 32px;">
                    <div style="color:#ffffff;font-size:22px;font-weight:700;letter-spacing:.3px;">SzałasApp</div>
                    <div style="color:#d7e9df;font-size:13px;margin-top:5px;">Zarządzanie sprzętem szczepu</div>
                </td></tr>
                <tr><td style="padding:30px 32px 34px;">
                    <h1 style="margin:0 0 20px;color:#20352b;font-size:23px;line-height:1.3;">{html.escape(title)}</h1>
                    <div style="font-size:15px;line-height:1.65;color:#3c4942;">{content_html}</div>
                </td></tr>
                <tr><td style="padding:18px 32px;background-color:#f7f9f8;border-top:1px solid #e8eeeb;
                               color:#748078;font-size:12px;line-height:1.5;">
                    To automatyczna wiadomość z aplikacji SzałasApp. Prosimy na nią nie odpowiadać.
                </td></tr>
            </table>
        </td></tr>
    </table>
</body>
</html>"""


def send_email(recipients, subject, text, html_body):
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
