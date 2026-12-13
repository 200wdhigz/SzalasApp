from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask, session
from jinja2 import ChoiceLoader, DictLoader

from src import admin, auth, email_utils, oauth


@pytest.fixture
def client():
    app = Flask(
        __name__,
        template_folder=str(Path(__file__).resolve().parents[1] / 'templates'),
    )
    app.secret_key = 'test-secret'
    app.config['TESTING'] = True
    app.register_blueprint(auth.auth_bp)
    app.register_blueprint(oauth.oauth_bp)
    app.register_blueprint(admin.admin_bp)
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base.html': '{% block content %}{% endblock %}'}),
        app.jinja_loader,
    ])
    app.jinja_env.globals['csrf_token'] = lambda: 'test-csrf'
    return app.test_client()


def test_login_page_links_to_self_service_password_reset(client):
    response = client.get('/login')

    assert response.status_code == 200
    assert '/password-reset' in response.get_data(as_text=True)


def test_password_reset_sends_link_without_revealing_account_status(client, monkeypatch):
    with client.session_transaction() as sess:
        sess['_csrf_token'] = 'test-csrf'
    firebase_user = SimpleNamespace(disabled=False)
    get_user = Mock(return_value=firebase_user)
    generate_link = Mock(return_value='https://firebase.example/reset-code')
    send_email = Mock()
    monkeypatch.setattr(auth.auth, 'get_user_by_email', get_user)
    monkeypatch.setattr(auth.auth, 'generate_password_reset_link', generate_link)
    monkeypatch.setattr(auth, 'send_email', send_email)

    response = client.post('/password-reset', data={
        '_csrf_token': 'test-csrf',
        'email': '  User@Example.com ',
    }, follow_redirects=True)

    page = response.get_data(as_text=True)
    assert response.status_code == 200
    assert 'Jeśli podany adres jest przypisany do aktywnego konta' in page
    get_user.assert_called_once_with('user@example.com')
    generate_link.assert_called_once_with('user@example.com')
    send_email.assert_called_once()
    assert send_email.call_args.args[0] == ['user@example.com']
    assert 'https://firebase.example/reset-code' in send_email.call_args.args[2]


def test_password_reset_does_not_disclose_unknown_email(client, monkeypatch):
    with client.session_transaction() as sess:
        sess['_csrf_token'] = 'test-csrf'
    send_email = Mock()
    monkeypatch.setattr(
        auth.auth,
        'get_user_by_email',
        Mock(side_effect=auth.auth.UserNotFoundError('not found')),
    )
    monkeypatch.setattr(auth, 'send_email', send_email)

    response = client.post('/password-reset', data={
        '_csrf_token': 'test-csrf',
        'email': 'unknown@example.com',
    }, follow_redirects=True)

    assert response.status_code == 200
    assert 'Jeśli podany adres jest przypisany do aktywnego konta' in response.get_data(as_text=True)
    send_email.assert_not_called()


def test_admin_account_creation_sends_password_setup_email(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='admin-1', user_role='admin', _csrf_token='test-csrf')
    create_firebase_user = Mock(return_value=SimpleNamespace(uid='user-1'))
    create_user_record = Mock()
    send_email = Mock()
    monkeypatch.setattr(admin.firebase_auth, 'create_user', create_firebase_user)
    monkeypatch.setattr(admin.firebase_auth, 'set_custom_user_claims', Mock())
    monkeypatch.setattr(admin.firebase_auth, 'generate_password_reset_link', Mock(
        return_value='https://firebase.example/setup-code'
    ))
    monkeypatch.setattr(admin, 'create_user', create_user_record)
    monkeypatch.setattr(admin, 'send_email', send_email)

    response = client.post('/admin/users/new', data={
        '_csrf_token': 'test-csrf',
        'email': 'new@example.com',
        'password': 'temporary-password',
        'first_name': 'New',
        'last_name': 'User',
        'role': 'reporter',
    })

    assert response.status_code == 302
    create_user_record.assert_called_once()
    send_email.assert_called_once()
    assert send_email.call_args.args[0] == ['new@example.com']
    assert 'https://firebase.example/setup-code' in send_email.call_args.args[2]


def test_admin_account_creation_reports_mail_failure_without_undoing_account(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='admin-1', user_role='admin', _csrf_token='test-csrf')
    create_user_record = Mock()
    monkeypatch.setattr(
        admin.firebase_auth,
        'create_user',
        Mock(return_value=SimpleNamespace(uid='user-1')),
    )
    monkeypatch.setattr(admin.firebase_auth, 'set_custom_user_claims', Mock())
    monkeypatch.setattr(
        admin.firebase_auth,
        'generate_password_reset_link',
        Mock(return_value='https://firebase.example/setup-code'),
    )
    monkeypatch.setattr(admin, 'create_user', create_user_record)
    monkeypatch.setattr(admin, 'send_email', Mock(side_effect=RuntimeError('SMTP unavailable')))

    response = client.post('/admin/users/new', data={
        '_csrf_token': 'test-csrf',
        'email': 'new@example.com',
        'password': 'temporary-password',
        'role': 'reporter',
    })

    assert response.status_code == 302
    create_user_record.assert_called_once()
    with client.session_transaction() as sess:
        assert any('nie udało się wysłać wiadomości' in message for _, message in sess['_flashes'])


def test_admin_user_creation_requires_csrf_token(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='admin-1', user_role='admin')
    create_user = Mock()
    monkeypatch.setattr(admin.firebase_auth, 'create_user', create_user)

    response = client.post('/admin/users/new', data={
        'email': 'new@example.com',
        'password': 'temporary-password',
    })

    assert response.status_code == 302
    create_user.assert_not_called()


def test_send_email_uses_tls_and_deduplicates_recipients(monkeypatch):
    monkeypatch.setenv('SMTP_USER', 'sender@example.com')
    monkeypatch.setenv('SMTP_PASSWORD', 'smtp-secret')
    monkeypatch.setenv('SMTP_HOST', 'smtp.example.com')
    monkeypatch.setenv('SMTP_PORT', '587')
    smtp = Mock()
    smtp.__enter__ = Mock(return_value=smtp)
    smtp.__exit__ = Mock(return_value=False)
    smtp_factory = Mock(return_value=smtp)
    monkeypatch.setattr(email_utils.smtplib, 'SMTP', smtp_factory)

    email_utils.send_email(
        ['user@example.com', ' user@example.com ', 'other@example.com'],
        'Test',
        'Text body',
        '<p>HTML body</p>',
    )

    smtp_factory.assert_called_once_with('smtp.example.com', 587, timeout=15)
    smtp.starttls.assert_called_once()
    smtp.login.assert_called_once_with('sender@example.com', 'smtp-secret')
    message = smtp.send_message.call_args.args[0]
    assert message['To'] == 'other@example.com, user@example.com'
    assert message.get_body(preferencelist=('plain',)).get_content().strip() == 'Text body'


def test_send_email_fails_explicitly_without_smtp_credentials(monkeypatch):
    monkeypatch.delenv('SMTP_USER', raising=False)
    monkeypatch.delenv('SMTP_PASSWORD', raising=False)

    with pytest.raises(RuntimeError, match='SMTP credentials not configured'):
        email_utils.send_email(['user@example.com'], 'Test', 'Text', '<p>Text</p>')
