from __future__ import annotations

import importlib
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
    state = {
        'item': {
            'id': 'NA01', 'category': 'namiot', 'owner': 'Owner', 'typ': 'Mała dycha',
            'zapalki': '5', 'zdjecia': [],
        },
    }
    set_item = Mock()
    update_sprzet = Mock()
    process_uploads = Mock(return_value=([], None))
    monkeypatch.setattr(views, 'get_sprzet_item', lambda item_id: state['item'] if item_id == 'NA01' else None)
    monkeypatch.setattr(views, 'set_item', set_item)
    monkeypatch.setattr(views, 'update_sprzet', update_sprzet)
    monkeypatch.setattr(views, 'add_log', Mock())
    monkeypatch.setattr(views, 'process_uploads', process_uploads)
    monkeypatch.setattr(views, '_normalize_owner', lambda owner: owner)
    monkeypatch.setattr(views, '_owners_list', lambda: ['Owner'])
    monkeypatch.setattr(views, '_normalize_qty_fields', lambda data, category: None)
    monkeypatch.setattr(views, 'get_all_sprzet', lambda: [])
    monkeypatch.setattr(views, 'get_list_setting', lambda key: [])
    monkeypatch.setattr(views, '_build_qty_suggestions', lambda category: [])
    monkeypatch.setattr(views, '_build_do_czego_suggestions', lambda: [])
    monkeypatch.setattr(views, '_build_owner_suggestions', lambda: ['Owner'])
    monkeypatch.setattr(views, '_resolve_owner_default', lambda parent_id: None)
    monkeypatch.setattr(views, 'refresh_urls', lambda urls: urls)

    gcs = importlib.import_module('src.gcs_utils')
    monkeypatch.setattr(gcs, 'list_equipment_photos', lambda item_id: [])
    monkeypatch.setattr(gcs, 'delete_blob_from_gcs', Mock())

    achievements = importlib.import_module('src.achievements_service')
    monkeypatch.setattr(achievements, 'maybe_award_on_log', Mock())
    monkeypatch.setattr(achievements, 'maybe_award_on_item_created', Mock())
    monkeypatch.setattr(achievements, 'maybe_award_on_item_edited', Mock())

    app = Flask(__name__, template_folder=str(Path(__file__).parent.parent / 'templates'))
    app.secret_key = 'test-secret'
    app.config['TESTING'] = True
    app.register_blueprint(views.views_bp)
    app.register_blueprint(importlib.import_module('src.auth').auth_bp)
    client = app.test_client()
    with client.session_transaction() as session:
        session['user_id'] = 'manager'
        session['user_role'] = 'quartermaster'

    return {
        'client': client,
        'views': views,
        'state': state,
        'set_item': set_item,
        'update_sprzet': update_sprzet,
        'process_uploads': process_uploads,
    }


def _add_data(typ, zapalki=None, category='namiot'):
    data = {'id': 'NEW01', 'category': category, 'owner': 'Owner', 'typ': typ}
    if zapalki is not None:
        data['zapalki'] = zapalki
    return data


@pytest.mark.parametrize(('typ', 'zapalki'), [
    ('Mała dycha', '5'),
    ('Duża dycha', '6'),
    ('NS', '3'),
    ('ns', '4'),
    ('  MAŁA DYCHA  ', '5'),
    ('Turystyczny', None),
    ('Campingowy', 'dowolna wartość'),
    ('Własny typ', None),
])
def test_add_accepts_valid_tent_types_and_values(equipment_page, typ, zapalki):
    response = equipment_page['client'].post('/sprzet/add', data=_add_data(typ, zapalki))

    assert response.status_code == 302
    equipment_page['set_item'].assert_called_once()
    saved_data = equipment_page['set_item'].call_args.args[2]
    assert saved_data['typ'] == typ.strip()
    if zapalki is not None:
        assert saved_data['zapalki'] == zapalki


@pytest.mark.parametrize(('typ', 'zapalki'), [
    ('Mała dycha', None),
    ('Duża dycha', '4'),
    ('NS', None),
    ('NS', '5'),
])
def test_add_rejects_missing_or_invalid_required_tent_values(equipment_page, typ, zapalki):
    response = equipment_page['client'].post('/sprzet/add', data=_add_data(typ, zapalki))

    assert response.status_code == 302
    equipment_page['set_item'].assert_not_called()
    equipment_page['process_uploads'].assert_not_called()


@pytest.mark.parametrize(('typ', 'zapalki'), [
    ('Duża dycha', '5'),
    ('NS', '4'),
    ('Turystyczny', 'wartość wpisana ręcznie'),
    ('Własny typ', None),
])
def test_edit_accepts_valid_tent_values(equipment_page, typ, zapalki):
    data = {'category': 'namiot', 'owner': 'Owner', 'typ': typ}
    if zapalki is not None:
        data['zapalki'] = zapalki
    response = equipment_page['client'].post('/sprzet/edit/NA01', data=data)

    assert response.status_code == 302
    equipment_page['update_sprzet'].assert_called_once()
    assert equipment_page['update_sprzet'].call_args.kwargs['typ'] == typ
    if zapalki is not None:
        assert equipment_page['update_sprzet'].call_args.kwargs['zapalki'] == zapalki
    else:
        assert 'zapalki' not in equipment_page['update_sprzet'].call_args.kwargs


@pytest.mark.parametrize(('typ', 'zapalki'), [
    ('Mała dycha', None),
    ('NS', None),
    ('NS', '5'),
])
def test_edit_rejects_invalid_required_tent_values_before_photo_work(equipment_page, typ, zapalki):
    data = {'category': 'namiot', 'owner': 'Owner', 'typ': typ}
    if zapalki is not None:
        data['zapalki'] = zapalki

    response = equipment_page['client'].post('/sprzet/edit/NA01', data=data)

    assert response.status_code == 302
    equipment_page['update_sprzet'].assert_not_called()
    equipment_page['process_uploads'].assert_not_called()


def test_non_tent_equipment_does_not_require_tent_values(equipment_page):
    equipment_page['state']['item'].update(category='przedmiot')

    response = equipment_page['client'].post('/sprzet/edit/NA01', data={
        'category': 'przedmiot', 'owner': 'Owner', 'nazwa': 'Plecak',
    })

    assert response.status_code == 302
    equipment_page['update_sprzet'].assert_called_once()


def test_tent_form_suggests_known_types_and_switches_value_controls(equipment_page):
    response = equipment_page['client'].get('/sprzet/add')

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    for typ in ('Mała dycha', 'Duża dycha', 'NS', 'Turystyczny', 'Campingowy'):
        assert f'<option value="{typ}">' in html
    assert 'id="zapalki_dycha"' in html
    assert 'id="zapalki_ns"' in html
    assert 'id="zapalki_text"' in html
    assert 'textInput.required = false' in html
    assert "nsSelect.value = '3'" in html


def test_equipment_card_labels_ns_value_as_pole_count(equipment_page, monkeypatch):
    db_firestore = importlib.import_module('src.db_firestore')
    db_users = importlib.import_module('src.db_users')
    monkeypatch.setattr(db_firestore, 'get_logs_by_target', lambda *args, **kwargs: [])
    monkeypatch.setattr(db_users, 'get_all_users', lambda: [])
    monkeypatch.setattr(equipment_page['views'], 'get_loans_for_item', lambda *args, **kwargs: [])
    monkeypatch.setattr(equipment_page['views'], 'get_usterki_for_sprzet', lambda *args, **kwargs: [])
    equipment_page['state']['item'].update(typ='NS', zapalki='3')

    response = equipment_page['client'].get('/sprzet/NA01')

    assert response.status_code == 200
    assert 'Ilość przęseł' in response.get_data(as_text=True)


def test_repeated_value_suggestions_normalize_and_sort(equipment_page):
    views = equipment_page['views']
    items = [
        {'category': 'namiot', 'stan_ogolny': 'Bardzo dobry'},
        {'category': 'namiot', 'stan_ogolny': 'Bardzo dobry'},
        {'category': 'namiot', 'stan_ogolny': 'bardzo dobry'},
        {'category': 'namiot', 'stan_ogolny': '  BARDZO DOBRY  '},
        {'category': 'namiot', 'stan_ogolny': 'Średni'},
        {'category': 'namiot', 'stan_ogolny': ' średni '},
        {'category': 'namiot', 'stan_ogolny': 'Pojedyncza wartość'},
        {'category': 'przedmiot', 'stan_ogolny': 'Inna kategoria'},
        {'category': 'namiot', 'stan_ogolny': 5},
        {'category': 'namiot', 'stan_ogolny': '  '},
    ]

    suggestions = views._build_repeated_value_suggestions(items, 'stan_ogolny', 'namiot')

    assert suggestions == ['Bardzo dobry', 'Średni']


def test_repeated_value_suggestions_are_limited_to_thirty(equipment_page):
    items = [
        {'category': 'namiot', 'stan_ogolny': f'Stan {index}'}
        for index in range(31)
        for _ in range(2)
    ]

    suggestions = equipment_page['views']._build_repeated_value_suggestions(items, 'stan_ogolny', 'namiot')

    assert len(suggestions) == 30
    assert suggestions[0] == 'Stan 0'
    assert suggestions[-1] == 'Stan 29'


@pytest.mark.parametrize('route', ['/sprzet/add', '/sprzet/edit/NA01'])
def test_equipment_form_shows_repeated_field_suggestions(equipment_page, monkeypatch, route):
    items = [
        {'category': 'namiot', 'stan_ogolny': 'Bardzo dobry'},
        {'category': 'namiot', 'stan_ogolny': 'bardzo dobry'},
        {'category': 'namiot', 'przeznaczenie': 'Letni'},
        {'category': 'namiot', 'przeznaczenie': 'Letni'},
        {'category': 'namiot', 'kolor_dachu': 'Zielony'},
        {'category': 'namiot', 'kolor_dachu': 'Zielony'},
        {'category': 'namiot', 'kolor_bokow': 'Szary'},
        {'category': 'namiot', 'kolor_bokow': 'Szary'},
        {'category': 'namiot', 'typ': 'Własny typ namiotu'},
        {'category': 'namiot', 'typ': 'Własny typ namiotu'},
        {'category': 'przedmiot', 'nazwa': 'Plecak'},
        {'category': 'przedmiot', 'nazwa': 'Plecak'},
        {'category': 'polka_skrzynia', 'nazwa': 'Półka'},
        {'category': 'polka_skrzynia', 'nazwa': 'Półka'},
        {'category': 'magazyn', 'nazwa': 'Warszawa'},
        {'category': 'magazyn', 'nazwa': 'Warszawa'},
    ]
    monkeypatch.setattr(equipment_page['views'], 'get_all_sprzet', lambda: items)

    response = equipment_page['client'].get(route)

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'list="stan_ogolny_suggestions"' in html
    assert '<datalist id="stan_ogolny_suggestions">' in html
    assert 'value="Bardzo dobry"' in html
    assert 'list="typ_namiotu"' in html
    assert 'value="Własny typ namiotu"' in html
    assert 'list="przeznaczenie_suggestions"' in html
    assert 'list="kolor_dachu_suggestions"' in html
    assert 'list="kolor_bokow_suggestions"' in html
    assert 'list="nazwa_przedmiot_suggestions"' in html
    assert 'list="nazwa_polka_suggestions"' in html
    assert 'list="magazyny_suggestions"' in html
    assert 'value="Plecak"' in html
    assert 'value="Półka"' in html
    assert 'value="Warszawa"' in html
    assert 'value="Inna kategoria"' not in html


def test_add_accepts_custom_general_state(equipment_page):
    response = equipment_page['client'].post('/sprzet/add', data={
        'id': 'NEW01', 'category': 'namiot', 'owner': 'Owner', 'typ': 'Turystyczny',
        'stan_ogolny': 'Stan wpisany samodzielnie',
    })

    assert response.status_code == 302
    saved_data = equipment_page['set_item'].call_args.args[2]
    assert saved_data['stan_ogolny'] == 'Stan wpisany samodzielnie'


def test_edit_accepts_custom_general_state(equipment_page):
    response = equipment_page['client'].post('/sprzet/edit/NA01', data={
        'category': 'namiot', 'owner': 'Owner', 'typ': 'Turystyczny',
        'stan_ogolny': 'Stan wpisany samodzielnie',
    })

    assert response.status_code == 302
    assert equipment_page['update_sprzet'].call_args.kwargs['stan_ogolny'] == 'Stan wpisany samodzielnie'
