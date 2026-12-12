import importlib
import sys
from unittest.mock import Mock

import pytest
from flask import Flask

import src


@pytest.fixture(scope='module')
def views():
    settings_client = Mock()
    settings_client.collection.return_value.document.return_value.get.return_value.exists = False
    original_client = src.get_firestore_client
    db_was_loaded = 'src.db_firestore' in sys.modules
    src.get_firestore_client = lambda: settings_client
    try:
        return importlib.import_module('src.views')
    finally:
        src.get_firestore_client = original_client
        if not db_was_loaded and 'src.db_firestore' in sys.modules:
            sys.modules['src.db_firestore'].get_firestore_client = original_client


@pytest.fixture
def client(views):
    app = Flask(__name__)
    app.secret_key = 'test-secret'
    app.config['TESTING'] = True
    app.register_blueprint(views.views_bp)
    client = app.test_client()
    with client.session_transaction() as session:
        session['user_id'] = 'manager'
        session['user_role'] = 'quartermaster'
    return client


def test_rename_can_resume_after_partial_failure(client, views, monkeypatch):
    begin = Mock(return_value=1)
    complete = Mock()
    update_child = Mock(side_effect=[RuntimeError('temporary failure'), None])
    update_fault = Mock()
    monkeypatch.setattr(views, 'get_sprzet_item', lambda item_id: {'id': item_id, 'zdjecia': []})
    monkeypatch.setattr(views, 'begin_sprzet_id_rename', begin)
    monkeypatch.setattr(views, 'complete_sprzet_id_rename', complete)
    monkeypatch.setattr(views, 'get_items_by_parent', lambda old_id: [{'id': 'CHILD'}])
    monkeypatch.setattr(views, 'update_sprzet', update_child)
    fault_fetch = Mock(side_effect=[[{'id': 'FAULT'}], []])
    monkeypatch.setattr(views, 'get_usterki_for_sprzet', fault_fetch)
    monkeypatch.setattr(views, 'update_usterka', update_fault)
    monkeypatch.setattr(views, 'get_loans_for_item', lambda *args, **kwargs: [])
    monkeypatch.setattr(views, 'add_log', Mock())

    first = client.post('/sprzet/rename_id/OLD', data={'new_id': 'NEW'})
    assert first.location.endswith('/sprzet/OLD')
    complete.assert_not_called()
    update_fault.assert_called_once_with('FAULT', sprzet_id='NEW')

    second = client.post('/sprzet/rename_id/OLD', data={'new_id': 'NEW'})
    assert second.location.endswith('/sprzet/NEW')
    assert begin.call_count == 2
    complete.assert_called_once_with('OLD', 'NEW')
    assert fault_fetch.call_args_list[0].kwargs == {'order_by_date': False}


def test_rename_does_not_finish_after_reference_read_error(client, views, monkeypatch):
    complete = Mock()
    monkeypatch.setattr(views, 'get_sprzet_item', lambda item_id: {'id': item_id, 'zdjecia': []})
    monkeypatch.setattr(views, 'begin_sprzet_id_rename', Mock(return_value=0))
    monkeypatch.setattr(views, 'complete_sprzet_id_rename', complete)
    monkeypatch.setattr(views, 'get_items_by_parent', Mock(side_effect=RuntimeError('database unavailable')))
    monkeypatch.setattr(views, 'get_usterki_for_sprzet', Mock(return_value=[]))
    monkeypatch.setattr(views, 'get_loans_for_item', Mock(return_value=[]))

    response = client.post('/sprzet/rename_id/OLD', data={'new_id': 'NEW'})
    assert response.location.endswith('/sprzet/OLD')
    complete.assert_not_called()