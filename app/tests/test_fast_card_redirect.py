from __future__ import annotations

from unittest.mock import patch

import pytest


@pytest.fixture
def app():
    from app import create_app

    a = create_app()
    a.config.update({"TESTING": True})
    return a


def test_sprzet_list_link_goes_to_card_when_no_children(app):
    # Arrange: parent listing contains one namiot with no children
    from flask import render_template

    with app.test_request_context('/sprzety?parent_id=PARENT'):
        html = render_template(
            'sprzet_list.html',
            sprzet_list=[
                {
                    'id': 'NA01',
                    'category': 'namiot',
                    'nazwa': 'Namiot 1',
                    'typ': '',
                    'has_children': False,
                    'fast_card': True,
                    'is_group': False,
                    'magazyn_display': 'N/A',
                }
            ],
            typy=[],
            lokalizacje=[],
            wodoszczelnosci=[],
            kategorie={'NAMIOT': 'namiot'},
            parent_item={'id': 'PARENT', 'category': 'polka_skrzynia', 'zdjecia_lista_url': []},
            selected_filters={'parent_id': 'PARENT'},
            IS_QUARTERMASTER=False,
            is_debug=False,
        )

    assert "/sprzet/NA01" in html  # link to card
    assert "parent_id=NA01" not in html


def test_sprzet_list_link_goes_to_children_when_has_children(app):
    from flask import render_template

    with app.test_request_context('/sprzety?parent_id=PARENT'):
        html = render_template(
            'sprzet_list.html',
            sprzet_list=[
                {
                    'id': 'NA01',
                    'category': 'namiot',
                    'nazwa': 'Namiot 1',
                    'typ': '',
                    'has_children': True,
                    'fast_card': True,
                    'is_group': False,
                    'magazyn_display': 'N/A',
                }
            ],
            typy=[],
            lokalizacje=[],
            wodoszczelnosci=[],
            kategorie={'NAMIOT': 'namiot'},
            parent_item={'id': 'PARENT', 'category': 'polka_skrzynia', 'zdjecia_lista_url': []},
            selected_filters={'parent_id': 'PARENT'},
            IS_QUARTERMASTER=False,
            is_debug=False,
        )

    assert "parent_id=NA01" in html


def test_sprzet_list_shows_kanadyjki_material_and_state(app):
    from flask import render_template

    with app.test_request_context('/sprzety?parent_id=PARENT'):
        html = render_template(
            'sprzet_list.html',
            sprzet_list=[
                {
                    'id': 'KA01',
                    'category': 'kanadyjki',
                    'nazwa': 'Kanadyjka',
                    'material': 'materiałowa z bolcem',
                    'sprawny': 'Tak',
                    'ilosc': 4,
                    'jednostka': '.szt',
                    'oficjalna_ewidencja': 'Tak',
                    'has_children': False,
                    'fast_card': True,
                    'is_group': False,
                    'magazyn_display': 'N/A',
                }
            ],
            typy=[],
            lokalizacje=[],
            wodoszczelnosci=[],
            kategorie={'KANADYJKI': 'kanadyjki'},
            parent_item={'id': 'PARENT', 'category': 'polka_skrzynia', 'zdjecia_lista_url': []},
            selected_filters={'parent_id': 'PARENT'},
            IS_QUARTERMASTER=False,
            is_debug=False,
        )

    assert 'Kanadyjka (materiałowa z bolcem)' in html
    assert 'Sprawna' in html
    assert 'Ilość' in html
    assert 'Jedn.' in html
    assert '>4<' in html
    assert '.szt' in html
    assert 'Ewid.' in html
    assert 'W oficjalnej ewidencji' in html


def test_qr_code_endpoint_returns_png(app):
    from unittest.mock import patch

    client = app.test_client()

    with patch('src.views.get_sprzet_item') as mock_get:
        mock_get.return_value = {'id': 'X1'}
        resp = client.get('/sprzet/X1/qrcode')

    assert resp.status_code == 200
    assert resp.mimetype == 'image/png'


def test_qr_page_endpoint_returns_html(app):
    from unittest.mock import patch

    client = app.test_client()

    with patch('src.views.get_sprzet_item') as mock_get:
        mock_get.return_value = {'id': 'X1', 'nazwa': 'Test'}
        resp = client.get('/sprzet/X1/qr')

    assert resp.status_code == 200
    assert resp.mimetype in ('text/html', 'text/html; charset=utf-8')
    body = resp.data.decode('utf-8')
    assert '/sprzet/X1/qrcode' in body


def test_warehouse_card_uses_wider_gallery_layout(app):
    from flask import render_template

    with app.test_request_context('/sprzet/MAG_OBOZ'):
        html = render_template(
            'sprzet_card.html',
            sprzet={
                'id': 'MAG_OBOZ',
                'nazwa': 'Oboz',
                'category': 'magazyn',
                'gps_lat': 50.0,
                'gps_lng': 20.0,
                'zdjecia_lista_url': [],
            },
            usterki=[],
            logs=[],
            loans=[],
            active_loan=None,
            loan_unavailable=False,
            qr_url_base='https://200wdhigz.github.io',
            qr_assignments=[],
            return_query='',
            IS_QUARTERMASTER=False,
            is_debug=False,
        )

    assert 'warehouse-carousel' in html
    assert 'col-lg-7' in html
    assert 'col-lg-5' in html


def test_log_macro_renders_diff_outside_table(app):
    from flask import render_template

    with app.test_request_context('/logi'):
        html = render_template(
            'logs.html',
            logs=[{
                'id': 'log-1',
                'timestamp': '2026-11-18 01:51',
                'user_id': 'u1',
                'user_name': 'Filip',
                'action': 'qr_assign',
                'target_type': 'sprzet',
                'target_id': 'DD29',
                'before': {'assigned_qr_codes': []},
                'after': {'assigned_qr_codes': ['RURRPMZ9YDZCU3']},
                'details': {'qr_code': 'RURRPMZ9YDZCU3'},
            }],
            IS_QUARTERMASTER=False,
            total_logs=1,
            total_pages=1,
            page=1,
        )

    assert 'log-details-row' in html
    assert 'log-json-grid' in html
    assert 'log-json' in html
    assert 'syncScroll(left, right)' in html
    assert "left.addEventListener('scroll'" in html
    assert "right.addEventListener('scroll'" in html
    assert 'Przypisano QR' in html
    assert 'RURRPMZ9YDZCU3' in html
    assert 'log-removed-line' in html
    assert 'log-added-line' in html
    assert 'Usunięto zmienną' in html or 'usunięto zmienną' in html
    assert 'log-linked-line' in html
    assert "addEventListener('mouseenter'" in html
    assert 'rgba(255, 193, 7, 0.28)' in html
    assert "addEventListener('click'" in html
    assert 'targetContainer.scrollTo' in html
