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
    monkeypatch.setattr(views, 'get_sprzet_qr_assignments', lambda item_id: [])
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


def test_direct_get_on_occupied_item_allows_requesting_a_non_overlapping_future_period(client):
    response = client.get('/loan/add/ITEM1')
    assert response.status_code == 200
    assert 'Potwierdź Wypożyczenie' in response.get_data(as_text=True)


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

    loans = Mock(side_effect=RuntimeError('database unavailable'))
    monkeypatch.setattr(views, 'get_loans_for_item', loans)
    assert client.get('/loan/add/ITEM1').status_code == 200
    loans.assert_not_called()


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
    monkeypatch.setattr(views, 'get_loan_requests', lambda status=None: [])
    monkeypatch.setattr(views, 'render_template', lambda template, **kwargs: ','.join(
        loan['id'] for loan in kwargs['loans']))
    response = client.get('/loans?history=1')
    assert response.get_data(as_text=True) == 'new,old'
    query.assert_called_once_with(db_firestore.COLLECTION_WYPOZYCZENIA)


def test_loan_management_page_includes_requests_in_separate_tab(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='admin', user_role='admin')
    monkeypatch.setattr(views, 'get_active_loans', lambda: [{
        'id': 'loan-1', 'item_id': 'ITEM1', 'status': 'active',
        'przez_kogo': 'Jan Reporter', 'kontakt': 'jan@example.com',
    }])
    monkeypatch.setattr(views, 'get_loan_requests', lambda status=None: [{
        'id': 'request-1', 'item_id': 'ITEM1', 'status': 'pending',
    }])

    response = client.get('/loans?tab=requests')

    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert 'Wypożyczenia' in page
    assert 'Prośby o wypożyczenie' in page
    assert 'request-1' in page
    assert 'id="loan-loan-1"' in page
    assert 'jan@example.com' in page
    assert 'loan-requests-pane' in page


def test_loan_request_card_shows_equipment_thumbnail(client, monkeypatch):
    pending_request = {
        'id': 'request-1', 'item_id': 'ITEM1', 'status': 'pending',
        'od_kiedy': '2026-12-20', 'do_kiedy': '2026-12-25',
    }
    item = {
        'id': 'ITEM1',
        'nazwa': 'Namiot',
        'zdjecia': ['https://images.example/namiot.jpg'],
    }
    monkeypatch.setattr(views, 'get_active_loans', lambda: [])
    monkeypatch.setattr(views, 'get_loan_requests', lambda status=None: (
        [pending_request] if status == 'pending' else []
    ))
    monkeypatch.setattr(views, 'get_sprzet_item', lambda item_id: item)
    monkeypatch.setattr(views, 'refresh_urls', lambda photos: photos)

    response = client.get('/loans?tab=requests')

    page = response.get_data(as_text=True)
    assert response.status_code == 200
    assert '<img src="https://images.example/namiot.jpg" alt="Namiot" loading="lazy">' in page
    assert 'aria-label="Otwórz sprzęt Namiot"' in page


def test_loan_management_page_immediately_shows_overlapping_loan(client, monkeypatch):
    active_loan = {
        'id': 'loan-2', 'item_id': 'ITEM1', 'status': 'active',
        'od_kiedy': '2026-12-22', 'do_kiedy': '2026-12-24',
        'przez_kogo': 'Ala',
    }
    unrelated_loan = {
        'id': 'loan-other', 'item_id': 'ITEM2', 'status': 'active',
        'od_kiedy': '2026-12-19', 'do_kiedy': '2026-12-26',
        'przez_kogo': 'Olek',
    }
    pending_request = {
        'id': 'request-1', 'item_id': 'ITEM1', 'status': 'pending',
        'od_kiedy': '2026-12-20', 'do_kiedy': '2026-12-25',
        'przez_kogo': 'Jan',
    }
    monkeypatch.setattr(views, 'get_active_loans', lambda: [active_loan, unrelated_loan])
    monkeypatch.setattr(views, 'get_loan_requests', lambda status=None: (
        [pending_request] if status == 'pending' else []
    ))

    response = client.get('/loans?tab=requests')

    page = response.get_data(as_text=True)
    assert response.status_code == 200
    assert 'Uwaga: termin tego wniosku koliduje z wypożyczeniem.' in page
    assert 'Ala' in page
    assert '2026-12-22' in page
    assert 'href="/loans#loan-loan-2"' in page


def test_notification_request_link_opens_resolved_request_in_history_tab(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='admin', user_role='admin')
    resolved_request = {'id': 'request-1', 'item_id': 'ITEM1', 'status': 'approved'}
    monkeypatch.setattr(views, 'get_active_loans', lambda: [])
    monkeypatch.setattr(views, 'get_loan_request', lambda request_id: resolved_request)
    monkeypatch.setattr(views, 'get_loan_requests', lambda status=None: [resolved_request])

    response = client.get('/loans?tab=requests&request_id=request-1')

    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert 'Historia próśb o wypożyczenie' in page
    assert 'request-1' in page
    assert 'Akceptuj' not in page
    assert 'class="card shadow-sm mb-3 loan-request-highlight" id="request-request-1"' in page
    assert "searchParams.delete('request_id')" in page
    assert "card.classList.remove('loan-request-highlight')" in page


def test_legacy_loan_requests_url_redirects_to_requests_tab(client):
    response = client.get('/loan-requests')

    assert response.status_code == 302
    assert response.headers['Location'].endswith('/loans?tab=requests')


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


def test_reporter_can_submit_a_loan_request(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.clear()
        sess.update(user_id='reporter', user_role='reporter', _csrf_token='token')
    monkeypatch.setattr(db_users, 'get_user_by_uid', lambda user_id: {
        'email': 'reporter@example.com', 'first_name': 'Jan', 'last_name': 'Nowak',
    })
    submit = Mock(return_value='request-1')
    monkeypatch.setattr(views, 'submit_loan_request', submit)
    monkeypatch.setattr(views, 'add_log', Mock())
    from src import loan_notifications
    monkeypatch.setattr(loan_notifications, 'notify_new_loan_request', Mock())

    response = client.post('/loan/request/ITEM1', data={
        '_csrf_token': 'token',
        'przez_kogo': 'Osoba wypożyczająca',
        'kontakt': 'someone-else@example.com',
        'od_kiedy': '2026-12-20',
        'do_kiedy': '2026-12-25',
        'uwagi': 'Wyjazd',
    })

    assert response.status_code == 302
    payload = submit.call_args.args[0]
    assert payload['requester_id'] == 'reporter'
    assert payload['requester_name'] == 'Jan Nowak'
    assert payload['przez_kogo'] == 'Jan Nowak'
    assert payload['requester_email'] == 'reporter@example.com'
    assert payload['kontakt'] == 'reporter@example.com'
    assert payload['od_kiedy'] == '2026-12-20'
    assert payload['do_kiedy'] == '2026-12-25'
    loan_notifications.notify_new_loan_request.assert_called_once()


def test_reporter_can_open_request_form(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='reporter', user_role='reporter')
    monkeypatch.setattr(db_users, 'get_user_by_uid', lambda user_id: {
        'email': 'reporter@example.com', 'first_name': 'Jan', 'last_name': 'Nowak',
    })

    response = client.get('/loan/request/ITEM1')

    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert 'Prośba o wypożyczenie' in page
    assert 'name="od_kiedy"' in page
    assert 'name="do_kiedy"' in page
    assert 'value="Jan Nowak" readonly' in page
    assert 'type="email"' in page
    assert 'value="reporter@example.com" readonly required' in page
    assert 'Data początku wypożyczenia nie może być późniejsza niż data końca.' not in page


def test_reporter_without_account_email_cannot_submit_request(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='reporter', user_role='reporter', _csrf_token='token')
    monkeypatch.setattr(db_users, 'get_user_by_uid', lambda user_id: {'first_name': 'Jan'})
    submit = Mock()
    monkeypatch.setattr(views, 'submit_loan_request', submit)

    response = client.post('/loan/request/ITEM1', data={
        '_csrf_token': 'token',
        'kontakt': 'tampered@example.com',
        'od_kiedy': '2026-12-20',
        'do_kiedy': '2026-12-25',
    })

    assert response.status_code == 302
    assert any('brakuje adresu e-mail' in message.lower() for message in flashes(client))
    submit.assert_not_called()


def test_invalid_loan_request_dates_preserve_form_data_and_show_inline_message(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='reporter', user_role='reporter', _csrf_token='token')
    monkeypatch.setattr(db_users, 'get_user_by_uid', lambda user_id: {
        'email': 'reporter@example.com', 'first_name': 'Jan', 'last_name': 'Nowak',
    })
    submit = Mock()
    monkeypatch.setattr(views, 'submit_loan_request', submit)

    response = client.post('/loan/request/ITEM1', data={
        '_csrf_token': 'token',
        'od_kiedy': '2026-12-25',
        'do_kiedy': '2026-12-20',
        'uwagi': 'Ważne uwagi do wypożyczenia',
    })

    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert 'value="2026-12-25"' in page
    assert 'value="2026-12-20"' in page
    assert 'Ważne uwagi do wypożyczenia' in page
    assert 'Data początku wypożyczenia nie może być późniejsza niż data końca.' in page
    assert 'is-invalid' in page
    submit.assert_not_called()


def test_pin_guest_cannot_submit_loan_request(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.clear()
        sess['is_pin_authenticated'] = True
    submit = Mock()
    monkeypatch.setattr(views, 'submit_loan_request', submit)

    response = client.post('/loan/request/ITEM1', data={'_csrf_token': 'token'})

    assert response.status_code == 302
    assert response.headers['Location'] == '/'
    submit.assert_not_called()


def test_non_reporter_cannot_submit_loan_request(client, monkeypatch):
    with client.session_transaction() as sess:
        sess['user_role'] = 'quartermaster'
    submit = Mock()
    monkeypatch.setattr(views, 'submit_loan_request', submit)

    assert client.post('/loan/request/ITEM1').status_code == 302
    submit.assert_not_called()


def test_approver_records_decision_and_rationale(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='admin', user_role='admin', _csrf_token='token')
    loan_request = {
        'id': 'request-1', 'item_id': 'ITEM1', 'status': 'rejected',
        'requester_id': 'reporter', 'od_kiedy': '2026-12-20', 'do_kiedy': '2026-12-25',
        'przez_kogo': 'Osoba',
    }
    review = Mock(return_value=loan_request)
    monkeypatch.setattr(views, 'review_loan_request', review)
    mark_request_notifications_read = Mock()
    monkeypatch.setattr(views, 'mark_loan_request_notifications_read', mark_request_notifications_read)
    monkeypatch.setattr(views, 'add_log', Mock())
    from src import loan_notifications
    monkeypatch.setattr(loan_notifications, 'notify_loan_request_decision', Mock())

    response = client.post('/loan-requests/request-1/review', data={
        '_csrf_token': 'token',
        'decision': 'rejected',
        'rationale': 'Sprzęt jest potrzebny na wyjazd.',
    })

    assert response.status_code == 302
    assert response.headers['Location'].endswith('/loans?tab=requests')
    assert 'request_history=1' not in response.headers['Location']
    review.assert_called_once_with(
        'request-1', 'rejected', 'admin', 'Sprzęt jest potrzebny na wyjazd.'
    )
    mark_request_notifications_read.assert_called_once_with('request-1')
    loan_notifications.notify_loan_request_decision.assert_called_once()


@pytest.mark.parametrize(
    ('conflict_type', 'conflict_id', 'conflict_record', 'expected_link', 'expected_type'),
    [
        (
            'loan',
            'loan-2',
            {
                'id': 'loan-2', 'item_id': 'ITEM2', 'od_kiedy': '2026-12-22',
                'do_kiedy': '2026-12-24', 'przez_kogo': 'Ala', 'status': 'active',
            },
            '/loans#loan-loan-2',
            'wypożyczeniem',
        ),
        (
            'request',
            'request-2',
            {
                'id': 'request-2', 'item_id': 'ITEM2', 'od_kiedy': '2026-12-22',
                'do_kiedy': '2026-12-24', 'przez_kogo': 'Ala', 'status': 'approved',
            },
            '/loans?tab=requests&amp;request_id=request-2#request-request-2',
            'zaakceptowaną prośbą',
        ),
    ],
)
def test_loans_list_shows_conflicting_record_details_and_link(
    client, monkeypatch, conflict_type, conflict_id, conflict_record, expected_link, expected_type
):
    target_request = {
        'id': 'request-1', 'item_id': 'ITEM1', 'status': 'pending',
        'od_kiedy': '2026-12-20', 'do_kiedy': '2026-12-25',
        'przez_kogo': 'Jan', 'requester_name': 'Jan',
    }
    monkeypatch.setattr(views, 'get_loan_request', lambda request_id: (
        target_request if request_id == 'request-1' else conflict_record
    ))
    monkeypatch.setattr(views, 'get_loan_requests', lambda status=None: [target_request])
    monkeypatch.setattr(views, 'get_active_loans', lambda: [])
    monkeypatch.setattr(views, 'get_item', lambda *args: conflict_record)

    response = client.get(
        '/loans?tab=requests&request_id=request-1'
        f'&request_conflict_type={conflict_type}&request_conflict_id={conflict_id}'
    )

    page = response.get_data(as_text=True)
    assert response.status_code == 200
    assert expected_type in page
    assert 'Ala' in page
    assert '2026-12-22' in page
    assert expected_link in page


def test_loan_request_rejection_without_rationale_displays_confirmation(client, monkeypatch):
    pending_request = {
        'id': 'request-1', 'item_id': 'ITEM1', 'status': 'pending',
        'requester_name': 'Jan', 'requester_email': 'jan@example.com',
        'przez_kogo': 'Jan', 'od_kiedy': '2026-12-20', 'do_kiedy': '2026-12-25',
    }
    monkeypatch.setattr(views, 'get_loan_requests', lambda status=None: [pending_request])
    monkeypatch.setattr(views, 'get_active_loans', lambda: [])

    response = client.get('/loans?tab=requests')

    page = response.get_data(as_text=True)
    assert response.status_code == 200
    assert 'Nie podano informacji dla wnioskującego.' in page
    assert 'Wróć do wniosku' in page
    assert 'Na pewno odrzuć' in page


def test_conflicting_loan_request_redirects_back_with_conflict_reference(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='admin', user_role='admin', _csrf_token='token')
    monkeypatch.setattr(
        views,
        'review_loan_request',
        Mock(side_effect=db_firestore.LoanRequestConflict(
            'Termin koliduje z istniejącym wypożyczeniem.',
            {'id': 'loan-2', 'record_type': 'loan'},
        )),
    )

    response = client.post('/loan-requests/request-1/review', data={
        '_csrf_token': 'token',
        'decision': 'approved',
    })

    assert response.status_code == 302
    assert 'request_id=request-1' in response.headers['Location']
    assert 'request_conflict_type=loan' in response.headers['Location']
    assert 'request_conflict_id=loan-2' in response.headers['Location']


def test_already_reviewed_request_marks_current_reviewers_notification_read(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='admin', user_role='admin', _csrf_token='token')
    monkeypatch.setattr(
        views,
        'review_loan_request',
        Mock(side_effect=views.LoanRequestAlreadyReviewed('To żądanie zostało już rozpatrzone.')),
    )
    mark_request_notifications_read = Mock()
    monkeypatch.setattr(views, 'mark_loan_request_notifications_read', mark_request_notifications_read)

    response = client.post('/loan-requests/request-1/review', data={
        '_csrf_token': 'token',
        'decision': 'approved',
    })

    assert response.status_code == 302
    assert response.headers['Location'].endswith('/loans?tab=requests')
    assert 'request_history=1' not in response.headers['Location']
    mark_request_notifications_read.assert_called_once_with('request-1', 'admin')


def test_reporter_cannot_review_loan_request(client, monkeypatch):
    with client.session_transaction() as sess:
        sess['user_role'] = 'reporter'
    review = Mock()
    monkeypatch.setattr(views, 'review_loan_request', review)

    assert client.post('/loan-requests/request-1/review').status_code == 302
    review.assert_not_called()


def test_scheduled_loan_cannot_be_returned_before_start(client, monkeypatch):
    monkeypatch.setattr(views, 'get_item', lambda *args: {
        'id': 'LOAN', 'status': 'active', 'od_kiedy': '2099-01-01',
    })
    monkeypatch.setattr(views, 'is_loan_scheduled', lambda loan: True)
    mark_returned = Mock()
    monkeypatch.setattr(views, 'mark_loan_returned', mark_returned)

    assert client.post('/loan/return/LOAN').status_code == 302
    mark_returned.assert_not_called()


def test_scheduled_loan_can_be_cancelled_and_logged(client, monkeypatch):
    loan = {'id': 'LOAN', 'status': 'active', 'od_kiedy': '2099-01-01', 'przez_kogo': 'Osoba'}
    monkeypatch.setattr(views, 'get_item', lambda *args: loan)
    monkeypatch.setattr(views, 'is_loan_scheduled', lambda record: True)
    cancel = Mock(return_value=True)
    monkeypatch.setattr(views, 'cancel_scheduled_loan', cancel)

    response = client.post('/loan/cancel/LOAN')

    assert response.status_code == 302
    cancel.assert_called_once_with('LOAN', 'manager')
    views.add_log.assert_called_once()
    args, kwargs = views.add_log.call_args
    assert args[:4] == ('manager', 'loan_cancelled', 'wypozyczenie', 'LOAN')
    assert kwargs['before'] == loan
    assert kwargs['after']['status'] == 'cancelled'
    assert kwargs['after']['cancelled_by'] == 'manager'
    assert any('zostało anulowane' in message.lower() for message in flashes(client))


def test_started_loan_cannot_be_cancelled(client, monkeypatch):
    monkeypatch.setattr(views, 'get_item', lambda *args: {'id': 'LOAN', 'status': 'active'})
    monkeypatch.setattr(views, 'is_loan_scheduled', lambda loan: False)
    cancel = Mock()
    monkeypatch.setattr(views, 'cancel_scheduled_loan', cancel)

    assert client.post('/loan/cancel/LOAN').status_code == 302
    cancel.assert_not_called()


def test_reporter_cannot_cancel_scheduled_loan(client, monkeypatch):
    with client.session_transaction() as sess:
        sess['user_role'] = 'reporter'
    cancel = Mock()
    monkeypatch.setattr(views, 'cancel_scheduled_loan', cancel)

    assert client.post('/loan/cancel/LOAN').status_code == 302
    cancel.assert_not_called()


def test_cancelled_loan_is_labelled_in_history(client, monkeypatch):
    monkeypatch.setattr(views, 'get_all_items', lambda collection: [{
        'id': 'LOAN', 'item_id': 'ITEM1', 'status': 'cancelled',
        'przez_kogo': 'Osoba', 'cancelled_by': 'manager',
    }])
    monkeypatch.setattr(views, 'get_loan_requests', lambda status=None: [])

    response = client.get('/loans?history=1')

    assert response.status_code == 200
    assert 'Anulowane' in response.get_data(as_text=True)
    assert 'Anulował:</strong> manager' in response.get_data(as_text=True)


def test_notification_poll_and_read_are_scoped_to_logged_in_user(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='reporter', user_role='reporter', _csrf_token='token')
    notification = {
        'id': 'notification-1',
        'title': 'Decyzja o prośbie',
        'message': 'Zaakceptowana',
        'link': '/notifications',
    }
    get_notifications = Mock(return_value=[notification])
    mark_read = Mock(return_value=True)
    monkeypatch.setattr(views, 'get_notifications', get_notifications)
    monkeypatch.setattr(views, 'mark_notification_read', mark_read)

    response = client.get('/notifications/poll')
    assert response.status_code == 200
    assert response.get_json()['notifications'][0]['id'] == 'notification-1'
    get_notifications.assert_called_once_with('reporter', unread_only=True, limit=20)

    response = client.post('/notifications/notification-1/read', data={'_csrf_token': 'token'})
    assert response.status_code == 200
    mark_read.assert_called_once_with('notification-1', 'reporter')


def test_notification_targets_are_repaired_for_existing_notifications(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='admin', user_role='admin')
    monkeypatch.setattr(views, 'get_notifications', lambda *args, **kwargs: [
        {
            'id': 'request-notification',
            'type': 'loan_request',
            'request_id': 'request-1',
            'link': '/loan-requests',
        },
        {
            'id': 'decision-notification',
            'type': 'loan_request_decision',
            'request_id': 'request-1',
            'link': '/notifications',
        },
    ])
    monkeypatch.setattr(views, 'get_loan_request', lambda request_id: {'item_id': 'ITEM1'})

    response = client.get('/notifications/poll')

    assert response.status_code == 200
    targets = {entry['id']: entry['link'] for entry in response.get_json()['notifications']}
    assert targets['request-notification'] == (
        '/loans?tab=requests&request_id=request-1#request-request-1'
    )
    assert targets['decision-notification'] == '/sprzet/ITEM1'


def test_recent_notifications_endpoint_returns_read_and_unread_for_panel(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='reporter', user_role='reporter')
    monkeypatch.setattr(views, 'get_notifications', lambda *args, **kwargs: [
        {'id': 'unread', 'title': 'Nowe', 'message': 'Treść', 'read': False, 'link': '/one'},
        {'id': 'read', 'title': 'Stare', 'message': 'Treść', 'read': True, 'link': '/two'},
    ])

    response = client.get('/notifications/recent')

    assert response.status_code == 200
    notifications = response.get_json()['notifications']
    assert [notification['read'] for notification in notifications] == [False, True]


def test_read_all_notifications_endpoint_uses_logged_in_user_and_csrf(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='reporter', user_role='reporter', _csrf_token='token')
    mark_all = Mock(return_value=3)
    monkeypatch.setattr(views, 'mark_all_notifications_read', mark_all)

    response = client.post('/notifications/read-all', data={'_csrf_token': 'token'})

    assert response.status_code == 200
    assert response.get_json() == {'ok': True, 'updated': 3}
    mark_all.assert_called_once_with('reporter')


def test_notification_history_keeps_rationale_on_new_line_and_read_does_not_navigate(client, monkeypatch):
    with client.session_transaction() as sess:
        sess.update(user_id='reporter', user_role='reporter')
    monkeypatch.setattr(views, 'get_notifications', lambda *args, **kwargs: [{
        'id': 'notification-1',
        'title': 'Prośba odrzucona',
        'message': 'Prośba została odrzucona.\nInformacja od rozpatrującego: Brak dostępności.',
        'read': False,
    }])

    response = client.get('/notifications')

    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert 'white-space: pre-line' in page
    assert 'notification-read-form' in page
    assert 'notification-unread-badge badge text-bg-primary">Nowe</span>' in page
    assert 'event.preventDefault()' in page
    assert 'fetch(form.action' in page


def test_marking_reviewed_request_reads_only_its_unread_reviewer_notifications(monkeypatch):
    reviewer_alert = Mock(reference='reviewer-alert')
    reviewer_alert.to_dict.return_value = {
        'type': 'loan_request', 'request_id': 'request-1', 'recipient_id': 'admin',
        'read': False,
    }
    reporter_alert = Mock(reference='reporter-alert')
    reporter_alert.to_dict.return_value = {
        'type': 'loan_request_decision', 'request_id': 'request-1', 'recipient_id': 'reporter',
        'read': False,
    }
    snapshots = [reviewer_alert, reporter_alert]
    query = Mock()
    query.stream.return_value = snapshots
    collection = Mock()
    collection.where.return_value = query
    batch = Mock()
    firestore_client = Mock()
    firestore_client.collection.return_value = collection
    firestore_client.batch.return_value = batch
    monkeypatch.setattr(db_firestore, 'get_firestore_client', lambda: firestore_client)

    updated = db_firestore.mark_loan_request_notifications_read('request-1')

    assert updated == 1
    batch.update.assert_called_once()
    assert batch.update.call_args.args[0] == 'reviewer-alert'
    assert batch.update.call_args.args[1]['read'] is True
    batch.commit.assert_called_once()


def test_mark_all_notifications_read_updates_unread_notifications(monkeypatch):
    unread_one = Mock(reference='unread-one')
    unread_one.to_dict.return_value = {'read': False}
    already_read = Mock(reference='already-read')
    already_read.to_dict.return_value = {'read': True}
    unread_two = Mock(reference='unread-two')
    unread_two.to_dict.return_value = {'read': False}
    query = Mock()
    query.stream.return_value = [unread_one, already_read, unread_two]
    collection = Mock()
    collection.where.return_value = query
    batch = Mock()
    firestore_client = Mock()
    firestore_client.collection.return_value = collection
    firestore_client.batch.return_value = batch
    monkeypatch.setattr(db_firestore, 'get_firestore_client', lambda: firestore_client)

    updated = db_firestore.mark_all_notifications_read('reporter')

    assert updated == 2
    assert [call.args[0] for call in batch.update.call_args_list] == ['unread-one', 'unread-two']
    batch.commit.assert_called_once()


@pytest.mark.parametrize(('start', 'end'), [
    ('2026-12-25', '2026-12-20'),
    ('not-a-date', '2026-12-25'),
    ('2026-12-20', ''),
])
def test_loan_request_rejects_invalid_date_range(start, end):
    with pytest.raises(db_firestore.LoanItemUnavailable):
        db_firestore._validate_loan_range(start, end, end_required=True)


def test_loan_period_overlap_is_inclusive_and_uses_legacy_timestamp():
    request_start, request_end = db_firestore._validate_loan_range('2026-12-10', '2026-12-15')
    assert db_firestore._loan_ranges_overlap(
        request_start, request_end,
        {'status': 'active', 'timestamp': '2026-12-15T12:00:00', 'do_kiedy': '2026-12-20'},
    )
    assert not db_firestore._loan_ranges_overlap(
        request_start, request_end,
        {'status': 'active', 'od_kiedy': '2026-12-16', 'do_kiedy': '2026-12-20'},
    )