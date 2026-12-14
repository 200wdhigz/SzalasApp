from pathlib import Path
import re

from flask import Flask
from unittest.mock import Mock

from src import admin, auth, loan_notifications, views


def _app(template_folder=None):
    app = Flask(__name__, template_folder=template_folder)
    app.secret_key = 'test-secret'
    app.register_blueprint(views.views_bp)
    app.register_blueprint(auth.auth_bp)
    app.jinja_env.globals['csrf_token'] = lambda: 'token'
    app.jinja_env.globals['hasattr'] = hasattr
    return app


def test_new_request_recipients_default_to_active_admins(monkeypatch):
    monkeypatch.setattr(loan_notifications, 'get_config', lambda: {})
    monkeypatch.setattr(loan_notifications, 'get_all_users', lambda: [
        {'id': 'admin', 'email': 'admin@example.com', 'role': 'admin', 'active': True},
        {'id': 'qm', 'email': 'qm@example.com', 'role': 'quartermaster', 'active': True},
        {'id': 'inactive', 'email': 'inactive@example.com', 'role': 'admin', 'active': False},
    ])

    assert [user['id'] for user in loan_notifications._reviewer_recipients()] == ['admin']


def test_notification_role_settings_can_enable_quartermasters(monkeypatch):
    monkeypatch.setattr(loan_notifications, 'get_config', lambda: {
        'loan_request_notify_roles': {'admin': False, 'quartermaster': True},
    })
    monkeypatch.setattr(loan_notifications, 'get_all_users', lambda: [
        {'id': 'admin', 'email': 'admin@example.com', 'role': 'admin', 'active': True},
        {'id': 'qm', 'email': 'qm@example.com', 'role': 'quartermaster', 'active': True},
    ])

    assert [user['id'] for user in loan_notifications._reviewer_recipients()] == ['qm']


def test_new_request_email_contains_borrower_and_requested_dates(monkeypatch):
    recipients = [{'id': 'admin', 'email': 'admin@example.com'}]
    send_email = Mock()
    add_notification = Mock()
    monkeypatch.setattr(loan_notifications, '_reviewer_recipients', lambda: recipients)
    monkeypatch.setattr(loan_notifications, '_send_email', send_email)
    monkeypatch.setattr(loan_notifications, 'add_notification', add_notification)
    request_data = {
        'id': 'request-1',
        'item_id': 'ITEM1',
        'requester_name': 'Jan Reporter',
        'requester_email': 'reporter@example.com',
        'przez_kogo': 'Ala Kowalska',
        'od_kiedy': '2026-12-20',
        'do_kiedy': '2026-12-25',
    }

    with _app().test_request_context('/'):
        loan_notifications.notify_new_loan_request(request_data, {
            'id': 'ITEM1',
            'nazwa': 'Namiot',
            'zdjecia': ['https://images.example/namiot.jpg'],
        })

    assert add_notification.call_args.args[0] == 'admin'
    assert 'request_id=request-1' in add_notification.call_args.args[1]['link']
    assert 'tab=requests' in add_notification.call_args.args[1]['link']
    assert 'Ala Kowalska' in send_email.call_args.args[2]
    assert '2026-12-20' in send_email.call_args.args[2]
    assert 'reporter@example.com' in send_email.call_args.args[2]
    assert '<img src="https://images.example/namiot.jpg"' in send_email.call_args.args[3]


def test_decision_email_and_notification_include_verdict_and_rationale(monkeypatch):
    send_email = Mock()
    add_notification = Mock()
    monkeypatch.setattr(loan_notifications, '_send_email', send_email)
    monkeypatch.setattr(loan_notifications, 'add_notification', add_notification)
    monkeypatch.setattr(loan_notifications, 'get_user_by_uid', lambda user_id: {
        'email': 'reporter@example.com',
    })
    request_data = {
        'id': 'request-1',
        'item_id': 'ITEM1',
        'requester_id': 'reporter',
        'status': 'rejected',
        'od_kiedy': '2026-12-20',
        'do_kiedy': '2026-12-25',
        'przez_kogo': 'Ala Kowalska',
        'rationale': 'Sprzęt jest potrzebny na wyjazd.',
    }

    with _app().test_request_context('/'):
        loan_notifications.notify_loan_request_decision(request_data, {
            'id': 'ITEM1',
            'zdjecia': ['https://images.example/namiot.jpg'],
        })

    assert add_notification.call_args.args[0] == 'reporter'
    assert 'odrzucona' in add_notification.call_args.args[1]['message']
    assert '\nInformacja od rozpatrującego: Sprzęt jest potrzebny na wyjazd.' in add_notification.call_args.args[1]['message']
    assert add_notification.call_args.args[1]['link'] == '/sprzet/ITEM1'
    assert 'Sprzęt jest potrzebny na wyjazd.' in send_email.call_args.args[2]
    assert 'Zaloguj się' in send_email.call_args.args[2]
    assert '<img src="https://images.example/namiot.jpg"' in send_email.call_args.args[3]


def test_admin_settings_persist_role_notification_switches(monkeypatch):
    app = Flask(
        __name__,
        template_folder=str(Path(__file__).resolve().parents[1] / 'templates'),
    )
    app.secret_key = 'test-secret'
    app.register_blueprint(views.views_bp)
    app.register_blueprint(auth.auth_bp)
    app.register_blueprint(admin.admin_bp)
    app.jinja_env.globals['hasattr'] = hasattr
    monkeypatch.setattr(admin, 'rotate_pin_if_due', lambda: None)
    monkeypatch.setattr(admin, 'get_config', lambda: {})
    monkeypatch.setattr(admin, 'get_list_setting', lambda key: [])
    update_config = Mock()
    monkeypatch.setattr(admin, 'update_config', update_config)
    monkeypatch.setattr(admin, 'update_list_setting', Mock())
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(user_id='admin', user_role='admin', _csrf_token='token')

    response = client.post('/admin/settings', data={
        '_csrf_token': 'token',
        'loan_request_notify_quartermaster': 'on',
        'max_photo_size_mb': '5',
        'max_photo_width': '1920',
        'pin_rotate_hours': '24',
    })

    assert response.status_code == 302
    update_config.assert_called_once()
    assert update_config.call_args.kwargs['loan_request_notify_roles'] == {
        'admin': False,
        'quartermaster': True,
    }


def test_admin_settings_default_notifications_to_admins(monkeypatch):
    app = _app(str(Path(__file__).resolve().parents[1] / 'templates'))
    app.register_blueprint(admin.admin_bp)
    monkeypatch.setattr(admin, 'rotate_pin_if_due', lambda: None)
    monkeypatch.setattr(admin, 'get_config', lambda: {})
    monkeypatch.setattr(admin, 'get_list_setting', lambda key: [])
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(user_id='admin', user_role='admin')

    response = client.get('/admin/settings')

    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert re.search(r'id="loan_request_notify_admin"[^>]+checked', page)
    assert not re.search(r'id="loan_request_notify_quartermaster"[^>]+checked', page)
