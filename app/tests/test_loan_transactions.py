from __future__ import annotations

import importlib
import os
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest

import src


pytestmark = pytest.mark.skipif(
    not os.environ.get('FIRESTORE_EMULATOR_HOST'),
    reason='Wymagany jest emulator Firestore; testy transakcji nie używają atrap.',
)


@pytest.fixture
def firestore_context(monkeypatch):
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import firestore as cloud_firestore

    client = cloud_firestore.Client(
        project=os.environ.get('GOOGLE_CLOUD_PROJECT', 'demo-szalasapp'),
        credentials=AnonymousCredentials(),
    )
    module_name = 'src.db_firestore'
    if module_name in sys.modules:
        db_module = sys.modules[module_name]
    else:
        original_get_firestore_client = src.get_firestore_client
        src.get_firestore_client = lambda: client
        try:
            db_module = importlib.import_module(module_name)
        finally:
            src.get_firestore_client = original_get_firestore_client
        db_module.get_firestore_client = original_get_firestore_client
    monkeypatch.setitem(db_module.__dict__, 'get_firestore_client', lambda: client)
    return db_module, client


@pytest.fixture
def db_firestore(firestore_context):
    return firestore_context[0]


@pytest.fixture
def firestore_client(firestore_context):
    return firestore_context[1]


@pytest.fixture
def equipment(firestore_client, db_firestore):
    item_id = f'loan-transaction-test-{uuid.uuid4().hex}'
    item_ref = firestore_client.collection(db_firestore.COLLECTION_SPRZET).document(item_id)
    item_ref.set({'category': db_firestore.CATEGORIES['PRZEDMIOT'], 'nazwa': 'Test'})
    yield item_id

    for loan in firestore_client.collection(db_firestore.COLLECTION_WYPOZYCZENIA).where(
        filter=db_firestore.firestore.FieldFilter('item_id', '==', item_id)
    ).stream():
        loan.reference.delete()
    for loan_request in firestore_client.collection(db_firestore.COLLECTION_LOAN_REQUESTS).where(
        filter=db_firestore.firestore.FieldFilter('item_id', '==', item_id)
    ).stream():
        for log in firestore_client.collection(db_firestore.COLLECTION_LOGS).where(
            filter=db_firestore.firestore.FieldFilter('target_id', '==', loan_request.id)
        ).stream():
            log.reference.delete()
        loan_request.reference.delete()
    item_ref.delete()


def _loan(item_id, borrower='Test User'):
    return {'item_id': item_id, 'przez_kogo': borrower}


def test_add_loan_allows_free_equipment_then_rejects_another_active_loan(firestore_client, equipment, db_firestore):
    loan_id = db_firestore.add_loan(_loan(equipment, 'First User'))

    assert loan_id
    with pytest.raises(db_firestore.LoanAlreadyActive):
        db_firestore.add_loan(_loan(equipment, 'Second User'))


def test_active_legacy_loan_without_timestamp_blocks_new_loan(firestore_client, equipment, db_firestore):
    firestore_client.collection(db_firestore.COLLECTION_WYPOZYCZENIA).add(
        {'item_id': equipment, 'status': 'active', 'przez_kogo': 'Previous User'}
    )

    with pytest.raises(db_firestore.LoanAlreadyActive):
        db_firestore.add_loan(_loan(equipment))


def test_legacy_duplicates_block_until_every_active_loan_is_returned(firestore_client, equipment, db_firestore):
    loans = firestore_client.collection(db_firestore.COLLECTION_WYPOZYCZENIA)
    first_ref = loans.document()
    second_ref = loans.document()
    first_ref.set({'item_id': equipment, 'status': 'active'})
    second_ref.set({'item_id': equipment, 'status': 'active'})

    with pytest.raises(db_firestore.LoanAlreadyActive):
        db_firestore.add_loan(_loan(equipment))

    assert db_firestore.mark_loan_returned(first_ref.id) is True
    with pytest.raises(db_firestore.LoanAlreadyActive):
        db_firestore.add_loan(_loan(equipment))

    assert db_firestore.mark_loan_returned(second_ref.id) is True
    assert db_firestore.add_loan(_loan(equipment))


def test_returning_missing_equipment_and_repeating_return_are_safe(firestore_client, db_firestore):
    loan_ref = firestore_client.collection(db_firestore.COLLECTION_WYPOZYCZENIA).document()
    loan_ref.set({'item_id': f'deleted-{uuid.uuid4().hex}', 'status': 'active'})

    assert db_firestore.mark_loan_returned(loan_ref.id) is True
    assert db_firestore.mark_loan_returned(loan_ref.id) is False
    assert loan_ref.get().to_dict()['status'] == 'returned'
    loan_ref.delete()


def test_scheduled_loan_can_be_cancelled_once(firestore_client, equipment, db_firestore):
    start = (db_firestore._warsaw_now().date() + timedelta(days=2)).isoformat()
    loan_ref = firestore_client.collection(db_firestore.COLLECTION_WYPOZYCZENIA).document()
    loan_ref.set({
        'item_id': equipment,
        'status': 'active',
        'od_kiedy': start,
        'do_kiedy': start,
        'przez_kogo': 'Scheduled borrower',
    })

    assert db_firestore.cancel_scheduled_loan(loan_ref.id, 'admin-1') is True
    assert db_firestore.cancel_scheduled_loan(loan_ref.id, 'admin-1') is False

    cancelled = loan_ref.get().to_dict()
    assert cancelled['status'] == 'cancelled'
    assert cancelled['cancelled_by'] == 'admin-1'
    assert cancelled['cancelled_at']


def test_concurrent_requests_create_only_one_active_loan(firestore_client, equipment, db_firestore):
    barrier = Barrier(2)

    def borrow(borrower):
        barrier.wait(timeout=10)
        try:
            return 'created', db_firestore.add_loan(_loan(equipment, borrower))
        except db_firestore.LoanAlreadyActive:
            return 'conflict', None

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(borrow, ('First User', 'Second User')))

    assert sorted(result[0] for result in results) == ['conflict', 'created']
    active = firestore_client.collection(db_firestore.COLLECTION_WYPOZYCZENIA).where(
        filter=db_firestore.firestore.FieldFilter('item_id', '==', equipment)
    ).where(filter=db_firestore.firestore.FieldFilter('status', '==', 'active')).get()
    assert len(active) == 1


def test_warehouse_equipment_cannot_be_borrowed(firestore_client, db_firestore):
    item_id = f'loan-transaction-test-{uuid.uuid4().hex}'
    item_ref = firestore_client.collection(db_firestore.COLLECTION_SPRZET).document(item_id)
    item_ref.set({'category': db_firestore.CATEGORIES['MAGAZYN']})

    try:
        with pytest.raises(db_firestore.LoanItemUnavailable):
            db_firestore.add_loan(_loan(item_id))
    finally:
        item_ref.delete()


def test_non_overlapping_loan_periods_are_allowed_but_overlaps_are_rejected(equipment, db_firestore):
    db_firestore.add_loan({
        'item_id': equipment,
        'od_kiedy': '2026-12-01',
        'do_kiedy': '2026-12-05',
        'przez_kogo': 'First User',
    })

    next_loan = db_firestore.add_loan({
        'item_id': equipment,
        'od_kiedy': '2026-12-06',
        'do_kiedy': '2026-12-10',
        'przez_kogo': 'Second User',
    })

    assert next_loan
    with pytest.raises(db_firestore.LoanAlreadyActive):
        db_firestore.add_loan({
        'item_id': equipment,
        'od_kiedy': '2026-12-05',
        'do_kiedy': '2026-12-08',
        'przez_kogo': 'Third User',
        })


def _request(item_id, start, end):
    return {
        'item_id': item_id,
        'requester_id': 'reporter-1',
        'requester_name': 'Jan Reporter',
        'requester_email': 'reporter@example.com',
        'przez_kogo': 'Osoba wypożyczająca',
        'kontakt': 'osoba@example.com',
        'od_kiedy': start,
        'do_kiedy': end,
    }


def test_approval_creates_loan_and_preserves_requested_period(equipment, db_firestore, firestore_client):
    request_id = db_firestore.submit_loan_request(_request(equipment, '2026-12-10', '2026-12-15'))
    request_log = list(firestore_client.collection(db_firestore.COLLECTION_LOGS).where(
        filter=db_firestore.firestore.FieldFilter('target_id', '==', request_id)
    ).stream())
    assert len(request_log) == 1
    assert request_log[0].to_dict()['action'] == 'loan_request'

    reviewed = db_firestore.review_loan_request(request_id, 'approved', 'admin-1')

    assert reviewed['status'] == 'approved'
    assert reviewed['loan_id']
    loan = firestore_client.collection(db_firestore.COLLECTION_WYPOZYCZENIA).document(reviewed['loan_id']).get().to_dict()
    assert loan['od_kiedy'] == '2026-12-10'
    assert loan['do_kiedy'] == '2026-12-15'
    assert loan['przez_kogo'] == 'Osoba wypożyczająca'
    assert loan['kontakt'] == 'osoba@example.com'
    request_logs = list(firestore_client.collection(db_firestore.COLLECTION_LOGS).where(
        filter=db_firestore.firestore.FieldFilter('target_id', '==', request_id)
    ).stream())
    assert {entry.to_dict()['action'] for entry in request_logs} == {
        'loan_request', 'loan_request_approved',
    }


def test_approval_uses_requester_email_when_request_has_no_contact(equipment, db_firestore, firestore_client):
    request_data = _request(equipment, '2026-12-10', '2026-12-15')
    request_data.pop('kontakt')
    request_id = db_firestore.submit_loan_request(request_data)

    reviewed = db_firestore.review_loan_request(request_id, 'approved', 'admin-1')

    loan = firestore_client.collection(db_firestore.COLLECTION_WYPOZYCZENIA).document(reviewed['loan_id']).get().to_dict()
    assert loan['kontakt'] == 'reporter@example.com'


def test_earlier_approved_request_wins_over_overlapping_request(equipment, db_firestore):
    first_id = db_firestore.submit_loan_request(_request(equipment, '2026-12-10', '2026-12-15'))
    second_id = db_firestore.submit_loan_request(_request(equipment, '2026-12-14', '2026-12-20'))
    db_firestore.review_loan_request(first_id, 'approved', 'admin-1')

    with pytest.raises(db_firestore.LoanRequestConflict):
        db_firestore.review_loan_request(second_id, 'approved', 'admin-1')

    assert db_firestore.get_loan_request(second_id)['status'] == 'pending'


def test_current_loan_has_priority_over_overlapping_request(equipment, db_firestore):
    db_firestore.add_loan({
        'item_id': equipment,
        'od_kiedy': '2026-12-10',
        'do_kiedy': '2026-12-15',
        'przez_kogo': 'Existing borrower',
    })
    request_id = db_firestore.submit_loan_request(_request(equipment, '2026-12-14', '2026-12-20'))

    with pytest.raises(db_firestore.LoanRequestConflict):
        db_firestore.review_loan_request(request_id, 'approved', 'admin-1')

    assert db_firestore.get_loan_request(request_id)['status'] == 'pending'


def test_rejected_request_keeps_reason_and_cannot_be_reviewed_twice(equipment, db_firestore):
    request_id = db_firestore.submit_loan_request(_request(equipment, '2026-12-10', '2026-12-15'))

    reviewed = db_firestore.review_loan_request(
        request_id, 'rejected', 'admin-1', 'Sprzęt będzie potrzebny w tym terminie.'
    )

    assert reviewed['rationale'] == 'Sprzęt będzie potrzebny w tym terminie.'
    with pytest.raises(db_firestore.LoanRequestAlreadyReviewed):
        db_firestore.review_loan_request(request_id, 'approved', 'admin-1')


def test_missing_equipment_cannot_be_borrowed(firestore_client, db_firestore):
    with pytest.raises(db_firestore.LoanItemUnavailable):
        db_firestore.add_loan(_loan(f'missing-{uuid.uuid4().hex}'))


def _delete_item_and_loans(firestore_client, db_firestore, item_id):
    loans = firestore_client.collection(db_firestore.COLLECTION_WYPOZYCZENIA).where(
        filter=db_firestore.firestore.FieldFilter('item_id', '==', item_id)
    )
    for loan in loans.stream():
        loan.reference.delete()
    firestore_client.collection(db_firestore.COLLECTION_SPRZET).document(item_id).delete()


def test_rename_moves_active_loans_and_resume_is_idempotent(firestore_client, equipment, db_firestore):
    new_id = f'{equipment}-renamed'
    loan_id = db_firestore.add_loan(_loan(equipment))
    target_ref = firestore_client.collection(db_firestore.COLLECTION_SPRZET).document(new_id)

    try:
        db_firestore.begin_sprzet_id_rename(equipment, new_id)
        target_data = target_ref.get().to_dict()
        assert target_data['_loan_sync']['rename_in_progress'] is True
        assert firestore_client.collection(db_firestore.COLLECTION_SPRZET).document(equipment).get().to_dict()['_loan_sync']['renamed_to'] == new_id
        assert firestore_client.collection(db_firestore.COLLECTION_WYPOZYCZENIA).document(loan_id).get().to_dict()['item_id'] == new_id

        with pytest.raises(db_firestore.LoanItemUnavailable):
            db_firestore.add_loan(_loan(equipment))
        with pytest.raises(db_firestore.LoanItemUnavailable):
            db_firestore.add_loan(_loan(new_id))

        # A retry after reference migration must continue rather than duplicate or reject the operation.
        db_firestore.begin_sprzet_id_rename(equipment, new_id)
        assert firestore_client.collection(db_firestore.COLLECTION_WYPOZYCZENIA).document(loan_id).get().to_dict()['item_id'] == new_id

        db_firestore.complete_sprzet_id_rename(equipment, new_id)
        assert not firestore_client.collection(db_firestore.COLLECTION_SPRZET).document(equipment).get().exists
        assert target_ref.get().to_dict()['_loan_sync']['rename_in_progress'] is False
    finally:
        _delete_item_and_loans(firestore_client, db_firestore, equipment)
        _delete_item_and_loans(firestore_client, db_firestore, new_id)


def test_rename_rejects_an_existing_destination(firestore_client, equipment, db_firestore):
    new_id = f'{equipment}-exists'
    target_ref = firestore_client.collection(db_firestore.COLLECTION_SPRZET).document(new_id)
    target_ref.set({'category': db_firestore.CATEGORIES['PRZEDMIOT']})

    try:
        with pytest.raises(db_firestore.SprzetRenameConflict):
            db_firestore.begin_sprzet_id_rename(equipment, new_id)
        assert firestore_client.collection(db_firestore.COLLECTION_SPRZET).document(equipment).get().to_dict().get('_loan_sync') is None
    finally:
        target_ref.delete()


def test_import_preserves_sync_marker_and_rejects_rename_in_progress(firestore_client, equipment, db_firestore):
    item_ref = firestore_client.collection(db_firestore.COLLECTION_SPRZET).document(equipment)
    item_ref.update({'_loan_sync': {'version': 12}})

    db_firestore.set_sprzet_from_import(equipment, {
        'nazwa': 'Imported',
        '_loan_sync': {'version': 999, 'renamed_to': 'forged'},
    })
    assert item_ref.get().to_dict()['_loan_sync'] == {'version': 12}

    new_id = f'{equipment}-import-target'
    try:
        db_firestore.begin_sprzet_id_rename(equipment, new_id)
        with pytest.raises(db_firestore.SprzetRenameInProgress):
            db_firestore.set_sprzet_from_import(equipment, {'nazwa': 'Unsafe overwrite'})
        with pytest.raises(db_firestore.SprzetRenameInProgress):
            db_firestore.set_sprzet_from_import(new_id, {'nazwa': 'Unsafe overwrite'})
    finally:
        _delete_item_and_loans(firestore_client, db_firestore, equipment)
        _delete_item_and_loans(firestore_client, db_firestore, new_id)


def test_edit_and_restore_cannot_replace_the_sync_marker(firestore_client, equipment, db_firestore, monkeypatch):
    item_ref = firestore_client.collection(db_firestore.COLLECTION_SPRZET).document(equipment)
    item_ref.update({'_loan_sync': {'version': 12}})
    db_firestore.update_sprzet(equipment, nazwa='Edited', **{
        '_loan_sync.version': 99,
        '`_loan_sync`.version': 100,
    })
    assert item_ref.get().to_dict()['_loan_sync'] == {'version': 12}

    monkeypatch.setattr(db_firestore, 'get_log', lambda log_id: {
        'target_type': 'sprzet', 'target_id': equipment, 'action': 'update',
        'before': {'nazwa': 'Restored', '_loan_sync': {'version': 200}},
    })
    monkeypatch.setattr(db_firestore, 'add_log', lambda *args, **kwargs: None)
    restored, _ = db_firestore.restore_item('old-log', 'user')
    assert restored is True
    assert item_ref.get().to_dict()['_loan_sync'] == {'version': 12}
    assert item_ref.get().to_dict()['nazwa'] == 'Restored'


def test_concurrent_import_and_rename_cannot_remove_the_rename_marker(firestore_client, equipment, db_firestore):
    new_id = f'{equipment}-race-target'
    barrier = Barrier(2)

    def rename():
        barrier.wait(timeout=10)
        return db_firestore.begin_sprzet_id_rename(equipment, new_id)

    def import_item():
        barrier.wait(timeout=10)
        try:
            db_firestore.set_sprzet_from_import(equipment, {'nazwa': 'Imported'})
            return 'imported'
        except db_firestore.SprzetRenameInProgress:
            return 'blocked'

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            rename_result = executor.submit(rename)
            import_result = executor.submit(import_item)
            rename_result.result()
            assert import_result.result() in {'imported', 'blocked'}

        target_data = firestore_client.collection(db_firestore.COLLECTION_SPRZET).document(new_id).get().to_dict()
        assert target_data['_loan_sync']['rename_in_progress'] is True
        assert target_data.get('nazwa') in {'Test', 'Imported'}
    finally:
        _delete_item_and_loans(firestore_client, db_firestore, equipment)
        _delete_item_and_loans(firestore_client, db_firestore, new_id)


def test_rename_rejects_active_legacy_loans_on_destination(firestore_client, equipment, db_firestore):
    new_id = f'{equipment}-legacy-target'
    loan_ref = firestore_client.collection(db_firestore.COLLECTION_WYPOZYCZENIA).document()
    loan_ref.set({'item_id': new_id, 'status': 'active'})
    try:
        with pytest.raises(db_firestore.SprzetRenameConflict):
            db_firestore.begin_sprzet_id_rename(equipment, new_id)
        assert not firestore_client.collection(db_firestore.COLLECTION_SPRZET).document(new_id).get().exists
        assert not firestore_client.collection(db_firestore.COLLECTION_SPRZET).document(equipment).get().to_dict().get('_loan_sync')
    finally:
        loan_ref.delete()


def test_rename_rejects_excess_active_loans_atomically(firestore_client, equipment, db_firestore, monkeypatch):
    new_id = f'{equipment}-limit-target'
    loan_id = db_firestore.add_loan(_loan(equipment))
    monkeypatch.setattr(db_firestore, 'MAX_RENAME_ACTIVE_LOANS', 0)
    with pytest.raises(db_firestore.SprzetRenameTooManyActiveLoans):
        db_firestore.begin_sprzet_id_rename(equipment, new_id)
    assert not firestore_client.collection(db_firestore.COLLECTION_SPRZET).document(new_id).get().exists
    assert firestore_client.collection(db_firestore.COLLECTION_WYPOZYCZENIA).document(loan_id).get().to_dict()['item_id'] == equipment


def test_concurrent_borrow_and_rename_do_not_leave_loan_on_old_id(firestore_client, equipment, db_firestore):
    new_id = f'{equipment}-borrow-target'
    barrier = Barrier(2)

    def borrow():
        barrier.wait(timeout=10)
        try:
            return db_firestore.add_loan(_loan(equipment))
        except db_firestore.LoanItemUnavailable:
            return None

    def rename():
        barrier.wait(timeout=10)
        return db_firestore.begin_sprzet_id_rename(equipment, new_id)

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            borrowed = executor.submit(borrow)
            renamed = executor.submit(rename)
            loan_id = borrowed.result()
            renamed.result()
        if loan_id:
            loan = firestore_client.collection(db_firestore.COLLECTION_WYPOZYCZENIA).document(loan_id).get().to_dict()
            assert loan['item_id'] == new_id
            assert loan['status'] == 'active'
        assert not list(firestore_client.collection(db_firestore.COLLECTION_WYPOZYCZENIA).where(
            filter=db_firestore.firestore.FieldFilter('item_id', '==', equipment)).stream())
    finally:
        _delete_item_and_loans(firestore_client, db_firestore, equipment)
        _delete_item_and_loans(firestore_client, db_firestore, new_id)


def test_concurrent_return_and_rename_preserve_return_status(firestore_client, equipment, db_firestore):
    new_id = f'{equipment}-return-target'
    loan_id = db_firestore.add_loan(_loan(equipment))
    barrier = Barrier(2)

    def return_loan():
        barrier.wait(timeout=10)
        return db_firestore.mark_loan_returned(loan_id)

    def rename():
        barrier.wait(timeout=10)
        return db_firestore.begin_sprzet_id_rename(equipment, new_id)

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            returned = executor.submit(return_loan)
            renamed = executor.submit(rename)
            assert returned.result() is True
            renamed.result()
        loan = firestore_client.collection(db_firestore.COLLECTION_WYPOZYCZENIA).document(loan_id).get().to_dict()
        assert loan['status'] == 'returned'
        assert loan['item_id'] in {equipment, new_id}
    finally:
        _delete_item_and_loans(firestore_client, db_firestore, equipment)
        _delete_item_and_loans(firestore_client, db_firestore, new_id)
