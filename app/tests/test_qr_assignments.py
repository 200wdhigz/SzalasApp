import importlib

import pytest
from flask import Flask


@pytest.fixture
def views():
    return importlib.import_module('src.views')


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


def test_qr_parser_accepts_identifier_and_printed_url(views):
    code = 'R' + 'A1BC2D3EF4GH5'
    assert len(code) == 14
    assert views.parse_qr_sticker_code(code) == code
    assert views.parse_qr_sticker_code(
        'https://200wdhigz.github.io/sprzet/' + code + '?dev'
    ) == code


@pytest.mark.parametrize('value', [
    'rA1BC2D3EF4GH5',
    'Rabc',
    'R' + 'a' * 13,
    'https://example.com/sprzet/' + 'R' + 'A' * 13,
    'https://200wdhigz.github.io/sprzet/' + 'R' + 'A' * 13 + '/extra',
])
def test_qr_parser_rejects_invalid_values(views, value):
    with pytest.raises(ValueError):
        views.parse_qr_sticker_code(value)


def test_sprzet_card_redirects_qr_alias_to_canonical(client, views, monkeypatch):
    monkeypatch.setattr(views, 'get_sprzet_item', lambda item_id: {'id': item_id})
    monkeypatch.setattr(
        views,
        'get_qr_assignment',
        lambda code: 'REAL01' if code == 'R' + 'A' * 13 else None,
    )

    response = client.get('/sprzet/' + 'R' + 'A' * 13)
    assert response.status_code == 302
    assert response.location.endswith('/sprzet/REAL01')


def test_sprzet_card_post_alias_redirects_before_fault_creation(client, views, monkeypatch):
    code = 'R' + 'A' * 13
    monkeypatch.setattr(views, 'get_sprzet_item', lambda item_id: {'id': item_id})
    monkeypatch.setattr(views, 'get_qr_assignment', lambda value: 'REAL01')

    response = client.post('/sprzet/' + code, data={'opis_usterki': 'test'})
    assert response.status_code == 302
    assert response.location.endswith('/sprzet/REAL01')


def test_conflict_redirects_to_assigned_item_and_opens_menu(client, views, monkeypatch):
    code = 'RURRPMZ9YDZCU3'
    monkeypatch.setattr(
        views,
        'assign_qr_code',
        lambda code, item_id: (_ for _ in ()).throw(
            views.QrAssignmentError(f'Kod "{code}" jest już przypisany do sprzętu "DD29".')
        ),
    )
    monkeypatch.setattr(views, 'get_qr_assignment', lambda value: 'DD29')

    with client.session_transaction() as session:
        session['_csrf_token'] = 'test-csrf'
        csrf = session['_csrf_token']

    response = client.post(
        '/sprzet/OTHER/qr/assign',
        data={'_csrf_token': csrf, 'qr_code': code},
    )
    assert response.status_code == 302
    assert response.location.endswith('/sprzet/DD29?open_qr_assign=1')


def test_log_payload_removes_signed_photo_urls():
    db_firestore = importlib.import_module('src.db_firestore')
    payload = db_firestore._sanitize_log_payload({
        'zdjecia': [
            'https://storage.googleapis.com/bucket/sprzet/MD15/photo.jpg'
            '?X-Goog-Credential=secret&X-Goog-Signature=secret',
        ],
        'usun_zdjecia': ['https://storage.googleapis.com/bucket/signed.jpg?secret=1'],
        'typ': 'Mała dycha',
    })

    assert payload['zdjecia'] == ['photo.jpg']
    assert 'usun_zdjecia' not in payload
    assert payload['typ'] == 'Mała dycha'
