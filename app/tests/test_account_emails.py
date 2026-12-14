from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask, session
from jinja2 import ChoiceLoader, DictLoader

from src import admin, auth, db_users, email_utils, oauth, views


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
    app.register_blueprint(views.views_bp)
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


def test_legal_information_pages_are_public_and_show_operator_details(client, monkeypatch):
    monkeypatch.setenv('LEGAL_OPERATOR_NAME', 'Szczep Przykład')
    monkeypatch.setenv('LEGAL_OPERATOR_ADDRESS', 'ul. Leśna 1, 00-001 Warszawa')
    monkeypatch.setenv('LEGAL_OPERATOR_EMAIL', 'kontakt@example.org')

    privacy_response = client.get('/privacy')
    cookie_response = client.get('/cookies')
    terms_response = client.get('/terms')

    assert privacy_response.status_code == 200
    privacy_page = privacy_response.get_data(as_text=True)
    assert 'Szczep Przykład' in privacy_page
    assert 'kontakt@example.org' in privacy_page
    assert 'eli.gov.pl/eli/DU/2019/1781/ogl' in privacy_page
    assert 'eur-lex.europa.eu/eli/reg/2016/679' in privacy_page
    assert 'europe-west1 (Belgia)' in privacy_page
    assert 'Warszawie, w Polsce' in privacy_page
    assert 'firebase.google.com/terms/data-processing-terms' in privacy_page
    assert 'potwierdzone w umowach Google i Microsoft' in privacy_page
    assert cookie_response.status_code == 200
    cookie_page = cookie_response.get_data(as_text=True)
    assert 'art. 399' in cookie_page
    assert 'eli.gov.pl/eli/DU/2024/1221' in cookie_page
    for gazette_position in ('2025/637', '2025/820', '2026/252', '2026/815', '2026/1296'):
        assert f'eli.gov.pl/eli/DU/{gazette_position}/ogl' in cookie_page
    assert terms_response.status_code == 200
    terms_page = terms_response.get_data(as_text=True)
    assert 'Regulamin serwisu SzałasApp' in terms_page
    assert 'eli.gov.pl/eli/DU/2024/1513' in terms_page
    assert 'eli.gov.pl/eli/DU/2026/1296/ogl' in terms_page


def test_legal_pages_use_verified_choragiew_contact_defaults(client, monkeypatch):
    for key in (
        'LEGAL_OPERATOR_NAME', 'LEGAL_OPERATOR_ADDRESS', 'LEGAL_OPERATOR_EMAIL',
        'LEGAL_OPERATOR_PHONE', 'LEGAL_DPO_NAME', 'LEGAL_DPO_EMAIL',
    ):
        monkeypatch.delenv(key, raising=False)

    response = client.get('/privacy')
    page = response.get_data(as_text=True)

    assert response.status_code == 200
    assert 'Chorągiew Stołeczna Związku Harcerstwa Polskiego' in page
    assert 'ul. Piaskowa 4, 01-067 Warszawa' in page
    assert 'stoleczna@zhp.pl' in page
    assert 'Justyna Sikorska' in page
    assert 'rodo@zhp.pl' in page


def test_linked_google_account_can_use_google_or_password_login(client, monkeypatch):
    with client.session_transaction() as sess:
        sess['_csrf_token'] = 'test-csrf'
    monkeypatch.setattr(
        auth.requests,
        'post',
        Mock(side_effect=auth.requests.exceptions.HTTPError('invalid credentials')),
    )
    monkeypatch.setattr(db_users, 'get_user_by_email', Mock(return_value={
        'google_id': 'google-1',
    }))

    response = client.post('/login', data={
        'email': 'user@example.com',
        'password': 'wrong-password',
    })

    assert response.status_code == 302
    with client.session_transaction() as sess:
        message = ' '.join(text for _, text in sess.get('_flashes', []))
    assert 'Możesz użyć przycisku dostawcy' in message
    assert 'zalogować się hasłem' in message


def test_password_reset_sends_link_without_revealing_account_status(client, monkeypatch):
    with client.session_transaction() as sess:
        sess['_csrf_token'] = 'test-csrf'
    firebase_user = SimpleNamespace(disabled=False)
    get_user = Mock(return_value=firebase_user)
    generate_link = Mock(return_value='https://szalas.example/password-reset/confirm?oobCode=reset-code')
    send_email = Mock()
    monkeypatch.setattr(auth.auth, 'get_user_by_email', get_user)
    monkeypatch.setattr(auth, 'generate_password_action_url', generate_link)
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
    assert 'https://szalas.example/password-reset/confirm?oobCode=reset-code' in send_email.call_args.args[2]


def test_password_action_link_uses_app_url_and_firebase_action_code(monkeypatch):
    monkeypatch.setenv('BASE_URL', 'https://szalas.example/')
    monkeypatch.setattr(
        auth.auth,
        'generate_password_reset_link',
        Mock(return_value='https://firebase.example/action?mode=resetPassword&oobCode=one-time-code&apiKey=key'),
    )

    assert auth.generate_password_action_url('user@example.com') == (
        'https://szalas.example/password-reset/confirm?oobCode=one-time-code'
    )


def test_password_reset_confirmation_renders_form_for_valid_code(client, monkeypatch):
    response_from_firebase = Mock(status_code=200)
    response_from_firebase.json.return_value = {
        'email': 'user@example.com',
        'requestType': 'PASSWORD_RESET',
    }
    request_firebase = Mock(return_value=response_from_firebase)
    monkeypatch.setattr(auth, 'GOOGLE_API_KEY', 'firebase-key')
    monkeypatch.setattr(auth.requests, 'post', request_firebase)

    response = client.get('/password-reset/confirm?oobCode=reset-code')

    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert 'user@example.com' in page
    assert 'name="password_confirmation"' in page
    request_firebase.assert_called_once_with(
        'https://identitytoolkit.googleapis.com/v1/accounts:resetPassword?key=firebase-key',
        json={'oobCode': 'reset-code'},
        timeout=10,
    )


def test_password_reset_confirmation_sets_password_through_firebase(client, monkeypatch):
    with client.session_transaction() as sess:
        sess['_csrf_token'] = 'test-csrf'
    response_from_firebase = Mock(status_code=200)
    response_from_firebase.json.return_value = {'email': 'user@example.com'}
    request_firebase = Mock(return_value=response_from_firebase)
    monkeypatch.setattr(auth, 'GOOGLE_API_KEY', 'firebase-key')
    monkeypatch.setattr(auth.requests, 'post', request_firebase)

    response = client.post('/password-reset/confirm', data={
        '_csrf_token': 'test-csrf',
        'oobCode': 'reset-code',
        'password': 'correct horse battery',
        'password_confirmation': 'correct horse battery',
    })

    assert response.status_code == 200
    assert 'Hasło zostało ustawione' in response.get_data(as_text=True)
    request_firebase.assert_called_once_with(
        'https://identitytoolkit.googleapis.com/v1/accounts:resetPassword?key=firebase-key',
        json={'oobCode': 'reset-code', 'newPassword': 'correct horse battery'},
        timeout=10,
    )


def test_password_reset_confirmation_rejects_mismatched_passwords(client, monkeypatch):
    with client.session_transaction() as sess:
        sess['_csrf_token'] = 'test-csrf'
    request_firebase = Mock()
    monkeypatch.setattr(auth, 'GOOGLE_API_KEY', 'firebase-key')
    monkeypatch.setattr(auth.requests, 'post', request_firebase)

    response = client.post('/password-reset/confirm', data={
        '_csrf_token': 'test-csrf',
        'oobCode': 'reset-code',
        'password': 'correct horse battery',
        'password_confirmation': 'different long passphrase',
    })

    assert response.status_code == 200
    assert 'Podane hasła nie są takie same.' in response.get_data(as_text=True)
    request_firebase.assert_not_called()


def test_password_policy_requires_long_nontrivial_passwords():
    assert auth.password_policy_error('Blue7!Wol') is not None
    assert auth.password_policy_error('aaaaaaaaaaaaaaa') is not None
    assert auth.password_policy_error('Blue7!Wolf') is None
    assert auth.password_policy_error('correct horse battery') is None


def test_pin_generator_creates_complex_access_code():
    pin = auth.generate_secure_view_pin()

    assert len(pin) == 10
    assert auth.is_valid_view_pin(pin)
    assert auth.is_valid_view_pin('Eight!A1')
    assert not auth.is_valid_view_pin('Short!1')
    assert not auth.is_valid_view_pin('123456')


def test_current_pin_migrates_legacy_numeric_code(monkeypatch):
    update_config = Mock()
    monkeypatch.setattr(auth, 'get_config', Mock(return_value={
        'view_pin': '123456',
        'pin_rotate_hours': 24,
    }))
    monkeypatch.setattr(auth, 'update_config', update_config)

    pin = auth.get_current_pin()

    assert auth.is_valid_view_pin(pin)
    update_config.assert_called_once()
    assert update_config.call_args.kwargs['view_pin'] == pin


def test_admin_issued_password_requires_change_before_other_pages(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='user-1', user_role='reporter', must_change_password=True)
    monkeypatch.setattr(oauth, 'get_user_by_uid', Mock(return_value={
        'id': 'user-1', 'email': 'user@example.com', 'must_change_password': True,
    }))
    monkeypatch.setattr(oauth, 'get_logs_by_user', Mock(return_value=[]))
    monkeypatch.setattr(oauth.firebase_auth, 'get_user', Mock(return_value=SimpleNamespace(
        provider_data=[SimpleNamespace(provider_id='password')],
    )))

    protected_response = client.get('/admin/users/new')
    account_response = client.get('/auth/account')

    assert protected_response.status_code == 302
    assert protected_response.location.endswith('/auth/account#change-password')
    assert account_response.status_code == 200
    account_page = account_response.get_data(as_text=True)
    assert 'Zmień je przed dalszym korzystaniem z aplikacji' in account_page
    assert 'id="current_password"' not in account_page


def test_password_change_clears_admin_forced_change_flag(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(
            user_id='user-1',
            user_role='reporter',
            must_change_password=True,
            _csrf_token='test-csrf',
        )
    monkeypatch.setattr(oauth, 'get_user_by_uid', Mock(return_value={'email': 'user@example.com'}))
    monkeypatch.setattr(oauth.firebase_auth, 'get_user', Mock(return_value=SimpleNamespace(
        provider_data=[SimpleNamespace(provider_id='password')],
    )))
    sign_in = Mock(status_code=200)
    sign_in_request = Mock(return_value=sign_in)
    monkeypatch.setattr(oauth.requests, 'post', sign_in_request)
    update_firebase_user = Mock()
    monkeypatch.setattr(oauth.firebase_auth, 'update_user', update_firebase_user)
    update_user = Mock()
    monkeypatch.setattr(oauth, 'update_user', update_user)

    response = client.post('/auth/account/change-password', data={
        '_csrf_token': 'test-csrf',
        'new_password': 'correct horse battery',
        'confirm_password': 'correct horse battery',
    })

    assert response.status_code == 302
    sign_in_request.assert_not_called()
    update_firebase_user.assert_called_once_with('user-1', password='correct horse battery')
    update_user.assert_called_once_with('user-1', must_change_password=False)
    with client.session_transaction() as sess:
        assert sess['must_change_password'] is False


def test_oauth_only_user_can_add_password_without_existing_password(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='user-1', user_role='reporter', _csrf_token='test-csrf')
    monkeypatch.setattr(oauth, 'get_user_by_uid', Mock(return_value={
        'email': 'user@example.com',
        'google_id': 'google-1',
    }))
    monkeypatch.setattr(oauth.firebase_auth, 'get_user', Mock(return_value=SimpleNamespace(
        provider_data=[SimpleNamespace(provider_id='google.com')],
    )))
    monkeypatch.setattr(oauth, 'get_logs_by_user', Mock(return_value=[]))
    sign_in = Mock()
    monkeypatch.setattr(oauth.requests, 'post', sign_in)
    update_firebase_user = Mock()
    monkeypatch.setattr(oauth.firebase_auth, 'update_user', update_firebase_user)
    monkeypatch.setattr(oauth, 'update_user', Mock())

    account_response = client.get('/auth/account')
    assert account_response.status_code == 200
    assert 'id="current_password"' not in account_response.get_data(as_text=True)

    response = client.post('/auth/account/change-password', data={
        '_csrf_token': 'test-csrf',
        'new_password': 'correct horse battery',
        'confirm_password': 'correct horse battery',
    })

    assert response.status_code == 302
    sign_in.assert_not_called()
    update_firebase_user.assert_called_once_with('user-1', password='correct horse battery')


def test_login_loads_admin_forced_password_change_flag(client, monkeypatch):
    sign_in = Mock(status_code=200)
    sign_in.json.return_value = {'idToken': 'firebase-token'}
    sign_in.raise_for_status = Mock()
    monkeypatch.setattr(auth, 'GOOGLE_API_KEY', 'firebase-key')
    monkeypatch.setattr(auth.requests, 'post', Mock(return_value=sign_in))
    monkeypatch.setattr(auth.auth, 'verify_id_token', Mock(return_value={'uid': 'user-1'}))
    monkeypatch.setattr(auth.auth, 'get_user', Mock(return_value=SimpleNamespace(disabled=False)))
    monkeypatch.setattr(auth, 'get_user_by_uid', Mock(return_value={
        'id': 'user-1',
        'email': 'user@example.com',
        'active': True,
        'role': 'reporter',
        'must_change_password': True,
    }))

    response = client.post('/login', data={
        'email': 'user@example.com',
        'password': 'admin-issued-password',
    })

    assert response.status_code == 302
    with client.session_transaction() as sess:
        assert sess['must_change_password'] is True
    assert client.get('/admin/users/new').location.endswith('/auth/account#change-password')


def test_forced_password_change_rejects_reusing_admin_issued_password(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='user-1', must_change_password=True, _csrf_token='test-csrf')
    sign_in = Mock()
    monkeypatch.setattr(oauth.requests, 'post', sign_in)
    monkeypatch.setattr(oauth, 'get_user_by_uid', Mock(return_value={'email': 'user@example.com'}))

    response = client.post('/auth/account/change-password', data={
        '_csrf_token': 'test-csrf',
        'current_password': 'admin-issued-password',
        'new_password': 'admin-issued-password',
        'confirm_password': 'admin-issued-password',
    })

    assert response.status_code == 302
    sign_in.assert_not_called()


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
    monkeypatch.setattr(admin, 'generate_password_action_url', Mock(
        return_value='https://szalas.example/password-reset/confirm?oobCode=setup-code'
    ))
    monkeypatch.setattr(admin.secrets, 'token_urlsafe', Mock(return_value='random-bootstrap-password'))
    monkeypatch.setattr(admin, 'create_user', create_user_record)
    monkeypatch.setattr(admin, 'send_email', send_email)

    response = client.post('/admin/users/new', data={
        '_csrf_token': 'test-csrf',
        'email': 'new@example.com',
        'first_name': 'New',
        'last_name': 'User',
        'role': 'reporter',
    })
    assert response.status_code == 302
    create_user_record.assert_called_once()
    assert create_user_record.call_args.kwargs['must_change_password'] is False
    create_firebase_user.assert_called_once_with(
        email='new@example.com',
        password='random-bootstrap-password',
        disabled=False,
    )
    send_email.assert_called_once()
    assert send_email.call_args.args[0] == ['new@example.com']
    assert 'https://szalas.example/password-reset/confirm?oobCode=setup-code' in send_email.call_args.args[2]


def test_admin_new_user_form_does_not_ask_admin_for_password(client):
    with client.session_transaction() as sess:
        sess.update(user_id='admin-1', user_role='admin')

    response = client.get('/admin/users/new')

    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert 'name="password_method"' in page
    assert 'value="email_link"' in page
    assert 'name="password"' in page
    assert 'id="preset-password-field" hidden' in page
    assert 'jednorazowym linkiem do ustawienia hasła na stronie SzałasApp' in page


def test_admin_can_create_account_with_predefined_password(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='admin-1', user_role='admin', _csrf_token='test-csrf')
    create_firebase_user = Mock(return_value=SimpleNamespace(uid='user-1'))
    create_user_record = Mock()
    generate_link = Mock()
    send_email = Mock()
    monkeypatch.setattr(admin.firebase_auth, 'create_user', create_firebase_user)
    monkeypatch.setattr(admin.firebase_auth, 'set_custom_user_claims', Mock())
    monkeypatch.setattr(admin, 'generate_password_action_url', generate_link)
    monkeypatch.setattr(admin, 'create_user', create_user_record)
    monkeypatch.setattr(admin, 'send_email', send_email)

    response = client.post('/admin/users/new', data={
        '_csrf_token': 'test-csrf',
        'email': 'new@example.com',
        'password_method': 'preset_password',
        'password': 'Blue!River-Glass#27',
        'role': 'reporter',
    })

    assert response.status_code == 302
    create_firebase_user.assert_called_once_with(
        email='new@example.com',
        password='Blue!River-Glass#27',
        disabled=False,
    )
    create_user_record.assert_called_once()
    assert create_user_record.call_args.kwargs['must_change_password'] is True
    generate_link.assert_not_called()
    send_email.assert_called_once()
    assert 'Blue!River-Glass#27' not in send_email.call_args.args[2]
    assert 'hasło osobnym, bezpiecznym kanałem' in send_email.call_args.args[2]


def test_admin_password_reset_marks_password_change_required(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='admin-1', user_role='admin', _csrf_token='test-csrf')
    user = {'id': 'user-1', 'email': 'user@example.com'}
    monkeypatch.setattr(admin, 'get_user_by_uid', Mock(return_value=user))
    update_user = Mock()
    monkeypatch.setattr(admin, 'update_user', update_user)
    update_firebase_user = Mock()
    monkeypatch.setattr(admin.firebase_auth, 'update_user', update_firebase_user)
    monkeypatch.setattr(admin.secrets, 'token_urlsafe', Mock(return_value='random-generated-admin-password'))
    send_reset_email = Mock()
    monkeypatch.setattr(admin, 'send_password_reset_email', send_reset_email)

    response = client.post('/admin/users/user-1/reset-password', data={'_csrf_token': 'test-csrf'})

    assert response.status_code == 302
    update_user.assert_called_once_with('user-1', must_change_password=True)
    update_firebase_user.assert_called_once_with(
        'user-1',
        password='random-generated-admin-password',
    )
    send_reset_email.assert_called_once_with('user@example.com', 'random-generated-admin-password')


def test_admin_cannot_create_account_with_short_predefined_password(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='admin-1', user_role='admin', _csrf_token='test-csrf')
    create_firebase_user = Mock()
    monkeypatch.setattr(admin.firebase_auth, 'create_user', create_firebase_user)

    response = client.post('/admin/users/new', data={
        '_csrf_token': 'test-csrf',
        'email': 'new@example.com',
        'password_method': 'preset_password',
        'password': '12345',
    })

    assert response.status_code == 200
    create_firebase_user.assert_not_called()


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
        admin,
        'generate_password_action_url',
        Mock(return_value='https://szalas.example/password-reset/confirm?oobCode=setup-code'),
    )
    monkeypatch.setattr(admin, 'create_user', create_user_record)
    monkeypatch.setattr(admin, 'send_email', Mock(side_effect=RuntimeError('SMTP unavailable')))

    response = client.post('/admin/users/new', data={
        '_csrf_token': 'test-csrf',
        'email': 'new@example.com',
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
