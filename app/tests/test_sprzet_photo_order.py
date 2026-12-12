from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path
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
def equipment_page(monkeypatch, views):
    first_photo = 'https://photos.example/first.jpg'
    second_photo = 'https://photos.example/second.jpg'
    state = {
        'item': {'id': 'ITEM', 'category': 'other', 'zdjecia': [first_photo, second_photo]},
        'uploaded': [],
    }
    update_sprzet = Mock()
    process_uploads = Mock(side_effect=lambda *args: (state['uploaded'], None))
    monkeypatch.setattr(views, 'get_sprzet_item', lambda item_id: state['item'])
    monkeypatch.setattr(views, 'update_sprzet', update_sprzet)
    monkeypatch.setattr(views, 'add_log', Mock())
    monkeypatch.setattr(views, 'process_uploads', process_uploads)
    monkeypatch.setattr(views, '_normalize_owner', lambda owner: owner)
    monkeypatch.setattr(views, '_normalize_qty_fields', lambda data, category: None)
    monkeypatch.setattr(views, 'get_all_sprzet', lambda: [])
    monkeypatch.setattr(views, 'get_list_setting', lambda key: [])
    monkeypatch.setattr(views, '_build_qty_suggestions', lambda category: [])
    monkeypatch.setattr(views, '_build_do_czego_suggestions', lambda: [])
    monkeypatch.setattr(views, '_build_owner_suggestions', lambda: [])
    monkeypatch.setattr(views, '_resolve_owner_default', lambda parent_id: None)
    monkeypatch.setattr(views, 'refresh_urls', lambda urls: urls)

    gcs = importlib.import_module('src.gcs_utils')
    monkeypatch.setattr(gcs, 'GOOGLE_CLOUD_STORAGE_BUCKET_NAME', 'test-bucket')
    monkeypatch.setattr(gcs, 'list_equipment_photos', lambda item_id: [])
    delete_blob = Mock()
    monkeypatch.setattr(gcs, 'delete_blob_from_gcs', delete_blob)

    app = Flask(__name__, template_folder=str(Path(__file__).parent.parent / 'templates'))
    app.secret_key = 'test-secret'
    app.config['TESTING'] = True
    app.register_blueprint(views.views_bp)
    auth = importlib.import_module('src.auth')
    app.register_blueprint(auth.auth_bp)
    client = app.test_client()
    with client.session_transaction() as session:
        session['user_id'] = 'manager'
        session['user_role'] = 'quartermaster'

    return {
        'client': client,
        'views': views,
        'state': state,
        'update_sprzet': update_sprzet,
        'process_uploads': process_uploads,
        'delete_blob': delete_blob,
        'gcs': gcs,
    }


def _saved_photos(page):
    return page['update_sprzet'].call_args.kwargs['zdjecia']


def test_edit_form_renders_photo_order_and_move_controls(equipment_page):
    response = equipment_page['client'].get('/sprzet/edit/ITEM')

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'class="row row-cols-1 row-cols-md-4 g-3 mb-3" id="photoOrderList"' in html
    assert 'name="kolejnosc_zdjec_present"' in html
    assert 'data-photo-move="up"' in html
    assert 'data-photo-move="down"' in html
    assert 'Przeciągnij dowolne miejsce na karcie zdjęcia' in html
    assert html.count('class="badge text-bg-primary position-absolute top-0 end-0 m-2" data-photo-main') == 2
    photo_overlay_pattern = (
        r'<div class="position-relative">\s*'
        r'<img [^>]+>\s*'
        r'<span class="badge rounded-pill text-bg-dark position-absolute top-0 start-0 m-2" data-photo-number '
        r'aria-label="Zdjęcie \d+">\d+</span>\s*'
        r'<span class="badge text-bg-primary position-absolute top-0 end-0 m-2" data-photo-main'
    )
    assert len(re.findall(photo_overlay_pattern, html)) == 2
    assert html.count('alt="Zdjęcie sprzętu" draggable="false"') == 2
    assert 'data-photo-number aria-label="Zdjęcie 1">1</span>' in html
    assert 'data-photo-number aria-label="Zdjęcie 2">2</span>' in html
    assert 'Sortable.create(photoList' in html
    assert "ignore: 'a, img'" in html
    assert "handle: '[data-photo-drag-handle]'" not in html
    assert html.index('data-photo-main') < html.index('data-photo-main hidden')
    assert html.index('name="kolejnosc_zdjec" value="https://photos.example/first.jpg"') < html.index(
        'name="kolejnosc_zdjec" value="https://photos.example/second.jpg"'
    )


def test_post_saves_submitted_photo_order(equipment_page):
    first, second = equipment_page['state']['item']['zdjecia']

    response = equipment_page['client'].post('/sprzet/edit/ITEM', data={
        'nazwa': 'Testowany sprzęt',
        'kolejnosc_zdjec_present': '1',
        'kolejnosc_zdjec': [second, first],
    })

    assert response.status_code == 302
    assert _saved_photos(equipment_page) == [second, first]
    assert 'kolejnosc_zdjec' not in equipment_page['update_sprzet'].call_args.kwargs
    assert 'kolejnosc_zdjec_present' not in equipment_page['update_sprzet'].call_args.kwargs


def test_post_applies_order_then_deletion_and_addition(equipment_page):
    first = 'https://storage.googleapis.com/test-bucket/sprzet/ITEM/first.jpg?token=old'
    second = 'https://storage.googleapis.com/test-bucket/sprzet/ITEM/second.jpg?token=old'
    added = 'https://storage.googleapis.com/test-bucket/sprzet/ITEM/added.jpg?token=new'
    equipment_page['state']['item']['zdjecia'] = [first, second]
    equipment_page['state']['uploaded'] = [added]

    response = equipment_page['client'].post('/sprzet/edit/ITEM', data={
        'kolejnosc_zdjec_present': '1',
        'kolejnosc_zdjec': [second, first],
        'usun_zdjecia': first,
    })

    assert response.status_code == 302
    assert _saved_photos(equipment_page) == [second, added]
    equipment_page['delete_blob'].assert_called_once_with('sprzet/ITEM/first.jpg')


def test_post_uses_gcs_fallback_and_accepts_refreshed_signed_urls(equipment_page, monkeypatch):
    first = 'https://storage.googleapis.com/test-bucket/sprzet/ITEM/first.jpg?token=stored'
    second = 'https://storage.googleapis.com/test-bucket/sprzet/ITEM/second.jpg?token=stored'
    equipment_page['state']['item']['zdjecia'] = None
    monkeypatch.setattr(equipment_page['gcs'], 'list_equipment_photos', lambda item_id: [first, second])
    refreshed_first = first.replace('stored', 'refreshed')
    refreshed_second = second.replace('stored', 'refreshed')

    response = equipment_page['client'].post('/sprzet/edit/ITEM', data={
        'kolejnosc_zdjec_present': '1',
        'kolejnosc_zdjec': [refreshed_second, refreshed_first],
    })

    assert response.status_code == 302
    assert _saved_photos(equipment_page) == [second, first]


def test_stale_gcs_fallback_list_is_rejected_before_side_effects(equipment_page, monkeypatch):
    first = 'https://storage.googleapis.com/test-bucket/sprzet/ITEM/first.jpg?token=old'
    second = 'https://storage.googleapis.com/test-bucket/sprzet/ITEM/second.jpg?token=old'
    replacement = 'https://storage.googleapis.com/test-bucket/sprzet/ITEM/replacement.jpg?token=old'
    equipment_page['state']['item']['zdjecia'] = None
    photo_lists = iter(([first, second], [first, replacement]))
    monkeypatch.setattr(equipment_page['gcs'], 'list_equipment_photos', lambda item_id: next(photo_lists))

    form_response = equipment_page['client'].get('/sprzet/edit/ITEM')
    assert form_response.status_code == 200

    response = equipment_page['client'].post('/sprzet/edit/ITEM', data={
        'kolejnosc_zdjec_present': '1',
        'kolejnosc_zdjec': [first, second],
        'usun_zdjecia': first,
    })

    assert response.status_code == 302
    equipment_page['update_sprzet'].assert_not_called()
    equipment_page['process_uploads'].assert_not_called()
    equipment_page['delete_blob'].assert_not_called()


@pytest.mark.parametrize('submitted_order', [
    ['https://photos.example/first.jpg'],
    ['https://photos.example/first.jpg', 'https://photos.example/changed.jpg'],
])
def test_invalid_or_stale_photo_order_has_no_side_effects(equipment_page, submitted_order):
    response = equipment_page['client'].post('/sprzet/edit/ITEM', data={
        'kolejnosc_zdjec_present': '1',
        'kolejnosc_zdjec': submitted_order,
        'usun_zdjecia': 'https://photos.example/first.jpg',
    })

    assert response.status_code == 302
    equipment_page['update_sprzet'].assert_not_called()
    equipment_page['process_uploads'].assert_not_called()
    equipment_page['delete_blob'].assert_not_called()
    equipment_page['delete_blob'].assert_not_called()


def test_legacy_form_without_order_fields_keeps_existing_photo_order(equipment_page):
    current_order = equipment_page['state']['item']['zdjecia']

    response = equipment_page['client'].post('/sprzet/edit/ITEM', data={'nazwa': 'Zaktualizowany'})

    assert response.status_code == 302
    assert _saved_photos(equipment_page) == current_order


def test_user_without_quartermaster_permission_cannot_change_photo_order(equipment_page):
    with equipment_page['client'].session_transaction() as session:
        session['user_role'] = 'reporter'

    response = equipment_page['client'].post('/sprzet/edit/ITEM', data={
        'kolejnosc_zdjec_present': '1',
        'kolejnosc_zdjec': list(equipment_page['state']['item']['zdjecia']),
    })

    assert response.status_code == 302
    equipment_page['update_sprzet'].assert_not_called()
    equipment_page['process_uploads'].assert_not_called()