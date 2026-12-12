from pathlib import Path
from unittest.mock import Mock

import pytest
from flask import Flask, session
from jinja2 import ChoiceLoader, DictLoader

from src import achievements_service, auth, db_firestore, db_users, views


@pytest.fixture
def client(monkeypatch):
    app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
    app.secret_key = 'test-secret'
    app.config['TESTING'] = True
    app.register_blueprint(views.views_bp)
    app.register_blueprint(auth.auth_bp)
    app.jinja_loader = ChoiceLoader([DictLoader({'base.html': '{% block content %}{% endblock %}'}), app.jinja_loader])
    app.jinja_env.globals['csrf_token'] = lambda: 'token'
    app.context_processor(lambda: {'IS_QUARTERMASTER': session.get('user_role') in ('admin', 'quartermaster')})
    monkeypatch.setattr(views, 'get_sprzet_item', lambda item_id: {
        'id': item_id, 'category': 'namiot', 'nazwa': 'Test', 'zdjecia': [], 'ilosc': 3,
    })
    monkeypatch.setattr(views, 'get_loans_for_item', Mock(return_value=[]))
    monkeypatch.setattr(db_users, 'get_all_users', Mock(return_value=[]))
    monkeypatch.setattr(views, 'add_log', Mock())
    monkeypatch.setattr(achievements_service, 'maybe_award_on_loan_created', Mock())
    monkeypatch.setattr(achievements_service, 'maybe_award_on_loan_return', Mock())
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['user_id'] = 'manager'
        sess['user_role'] = 'quartermaster'
    return client


def flashes(client):
    with client.session_transaction() as sess:
        return [message for _, message in sess.get('_flashes', [])]


@pytest.mark.parametrize('borrower', ['Ta sama osoba', 'Inna osoba'])
def test_direct_post_rejects_transaction_conflict_without_side_effects(client, monkeypatch, borrower):
    monkeypatch.setattr(views, 'add_loan', Mock(side_effect=db_firestore.LoanAlreadyActive()))
    response = client.post('/loan/add/ITEM1', data={'przez_kogo': borrower})
    assert response.status_code == 302
    assert any('wypożycz' in message.lower() for message in flashes(client))
    views.add_log.assert_not_called()
    achievements_service.maybe_award_on_loan_created.assert_not_called()


def test_post_reports_database_failure_without_side_effects(client, monkeypatch):
    monkeypatch.setattr(views, 'add_loan', Mock(side_effect=RuntimeError('database unavailable')))
    response = client.post('/loan/add/ITEM1', data={'przez_kogo': 'Osoba'})
    assert response.status_code == 302
    assert any('nie udało' in message.lower() for message in flashes(client))
    views.add_log.assert_not_called()
    achievements_service.maybe_award_on_loan_created.assert_not_called()


def test_successful_post_logs_and_awards_once(client, monkeypatch):
    monkeypatch.setattr(views, 'add_loan', Mock(return_value='loan-id'))
    response = client.post('/loan/add/ITEM1', data={'przez_kogo': 'Osoba', 'kontakt': 'a@example.com'})
    assert response.status_code == 302
    views.add_log.assert_called_once()
    achievements_service.maybe_award_on_loan_created.assert_called_once_with('a@example.com')


def test_direct_get_on_occupied_item_reports_unavailable(client, monkeypatch):
    loans = Mock(return_value=[{'status': 'active', 'przez_kogo': 'Osoba'}])
    monkeypatch.setattr(views, 'get_loans_for_item', loans)
    response = client.get('/loan/add/ITEM1')
    assert response.status_code == 302
    assert any('wypożycz' in message.lower() for message in flashes(client))
    loans.assert_called_once_with('ITEM1', order_by_timestamp=False)


def test_direct_get_on_free_item_shows_form(client):
    response = client.get('/loan/add/ITEM1')
    assert response.status_code == 200
    assert 'Potwierdź Wypożyczenie' in response.get_data(as_text=True)


def test_unavailable_item_or_failed_read_is_reported(client, monkeypatch):
    monkeypatch.setattr(views, 'add_loan', Mock(side_effect=db_firestore.LoanItemUnavailable('Sprzęt niedostępny.')))
    assert client.post('/loan/add/ITEM1').status_code == 302
    assert 'Sprzęt niedostępny.' in flashes(client)
    views.add_log.assert_not_called()
    achievements_service.maybe_award_on_loan_created.assert_not_called()

    monkeypatch.setattr(views, 'get_loans_for_item', Mock(side_effect=RuntimeError('database unavailable')))
    assert client.get('/loan/add/ITEM1').status_code == 302
    assert any('nie udało się sprawdzić' in message.lower() for message in flashes(client))


@pytest.mark.parametrize('role', ['reporter', 'member'])
def test_unauthorized_user_cannot_create_loan(client, monkeypatch, role):
    with client.session_transaction() as sess:
        sess['user_role'] = role
    add_loan = Mock()
    monkeypatch.setattr(views, 'add_loan', add_loan)
    assert client.post('/loan/add/ITEM1', data={'przez_kogo': 'Osoba'}).status_code == 302
    add_loan.assert_not_called()


def test_warehouse_cannot_be_borrowed(client, monkeypatch):
    monkeypatch.setattr(views, 'get_sprzet_item', lambda item_id: {'id': item_id, 'category': 'magazyn'})
    add_loan = Mock()
    monkeypatch.setattr(views, 'add_loan', add_loan)
    assert client.post('/loan/add/ITEM1').status_code == 302
    add_loan.assert_not_called()


@pytest.mark.parametrize('active', [True, False])
def test_equipment_card_shows_availability_even_for_legacy_loans(client, monkeypatch, active):
    loans = [{'status': 'active', 'przez_kogo': 'Osoba'}] if active else []
    loan_query = Mock(return_value=loans)
    monkeypatch.setattr(views, 'get_loans_for_item', loan_query)
    monkeypatch.setattr(views, 'get_all_sprzet', lambda: [])
    monkeypatch.setattr(views, 'get_usterki_for_sprzet', lambda item_id, **kwargs: [])
    monkeypatch.setattr(views, 'refresh_urls', lambda urls: urls)
    monkeypatch.setattr(db_firestore, 'get_logs_by_target', lambda *args, **kwargs: [])
    response = client.get('/sprzet/ITEM1')
    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert ('Ten przedmiot jest obecnie wypożyczony!' in text) is active
    assert ('Wypożycz sprzęt' in text) is not active
    loan_query.assert_called_once_with('ITEM1', order_by_timestamp=False)


def test_pin_card_shows_legacy_defect_and_loan_warning_without_private_details(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.clear()
        sess['is_pin_authenticated'] = True
    monkeypatch.setattr(views, 'get_loans_for_item', lambda *args, **kwargs: [
        {'status': 'active', 'przez_kogo': 'Sekretna osoba', 'kontakt': '555-555'},
    ])
    faults = Mock(return_value=[{'id': 'FAULT', 'opis': 'Stara usterka', 'status': 'oczekuje'}])
    monkeypatch.setattr(views, 'get_usterki_for_sprzet', faults)
    monkeypatch.setattr(views, 'get_all_sprzet', lambda: [])
    monkeypatch.setattr(views, 'refresh_urls', lambda urls: urls)
    monkeypatch.setattr(db_firestore, 'get_logs_by_target', lambda *args, **kwargs: [])
    response = client.get('/sprzet/ITEM1')
    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert 'Ten przedmiot jest obecnie wypożyczony!' in text
    assert 'Stara usterka' in text
    assert 'Sekretna osoba' not in text
    assert '555-555' not in text
    faults.assert_called_once_with('ITEM1', order_by_date=False)


def test_active_loan_list_includes_records_without_timestamp(monkeypatch):
    query = Mock(return_value=[{'id': 'old'}, {'id': 'new', 'timestamp': '2026-01-01'}])
    monkeypatch.setattr(db_firestore, 'get_items_by_filter', query)
    assert [loan['id'] for loan in db_firestore.get_active_loans()] == ['new', 'old']
    query.assert_called_once_with(db_firestore.COLLECTION_WYPOZYCZENIA, 'status', '==', 'active')


def test_history_includes_records_without_timestamp(client, monkeypatch):
    query = Mock(return_value=[
        {'id': 'old', 'item_id': 'ITEM1'},
        {'id': 'new', 'item_id': 'ITEM1', 'timestamp': '2026-01-01'},
    ])
    monkeypatch.setattr(views, 'get_all_items', query)
    monkeypatch.setattr(views, 'render_template', lambda template, **kwargs: ','.join(
        loan['id'] for loan in kwargs['loans']))
    response = client.get('/loans?history=1')
    assert response.get_data(as_text=True) == 'new,old'
    query.assert_called_once_with(db_firestore.COLLECTION_WYPOZYCZENIA)


def test_successful_return_awards_once(client, monkeypatch):
    loan = {'id': 'LOAN', 'status': 'active', 'przez_kogo': 'Inna osoba'}
    monkeypatch.setattr(views, 'get_item', lambda *args: loan)
    monkeypatch.setattr(db_users, 'get_user_by_uid', lambda user_id: {'first_name': 'Jan'})
    monkeypatch.setattr(views, 'mark_loan_returned', Mock(return_value=True))
    assert client.post('/loan/return/LOAN').status_code == 302
    achievements_service.maybe_award_on_loan_return.assert_called_once_with(loan)


def test_repeated_return_does_not_award_achievement(client, monkeypatch):
    monkeypatch.setattr(views, 'get_item', lambda *args: {'id': 'LOAN', 'status': 'active', 'przez_kogo': 'Inna osoba'})
    monkeypatch.setattr(db_users, 'get_user_by_uid', lambda user_id: {'first_name': 'Jan', 'last_name': 'Kowalski'})
    monkeypatch.setattr(views, 'mark_loan_returned', Mock(return_value=False))
    response = client.post('/loan/return/LOAN')
    assert response.status_code == 302
    achievements_service.maybe_award_on_loan_return.assert_not_called()


def test_return_transaction_failure_does_not_award_achievement(client, monkeypatch):
    monkeypatch.setattr(views, 'get_item', lambda *args: {'id': 'LOAN', 'status': 'active', 'przez_kogo': 'Inna osoba'})
    monkeypatch.setattr(db_users, 'get_user_by_uid', lambda user_id: {'first_name': 'Jan'})
    monkeypatch.setattr(views, 'mark_loan_returned', Mock(side_effect=RuntimeError('database unavailable')))
    response = client.post('/loan/return/LOAN')
    assert response.status_code == 302
    achievements_service.maybe_award_on_loan_return.assert_not_called()