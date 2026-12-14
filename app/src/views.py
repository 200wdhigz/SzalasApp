import re

from flask import Blueprint, render_template, request, redirect, url_for, flash, send_file, session, current_app, jsonify
import os
import uuid
import json
import pandas as pd
from werkzeug.utils import secure_filename
from google.cloud import firestore
import qrcode
from io import BytesIO
import html
from PIL import Image
from urllib.parse import urlparse

from . import get_firestore_client
from .auth import login_required, admin_required, quartermaster_required, full_login_required, pin_restricted_required
from .gcs_utils import list_equipment_photos, upload_blob_to_gcs, refresh_urls
from .db_firestore import (
    get_sprzet_item, get_usterki_for_sprzet, get_usterka_item,
    update_usterka, update_sprzet, get_all_sprzet, get_all_usterki, get_items_by_filters,
    COLLECTION_SPRZET, COLLECTION_USTERKI, COLLECTION_WYPOZYCZENIA, add_item, set_item,
    add_log, get_all_logs, update_item, delete_item, CATEGORIES, MAGAZYNY_NAMES,
    add_loan, get_active_loans, get_loans_for_item, mark_loan_returned,
    cancel_scheduled_loan, _warsaw_now,
    LoanAlreadyActive, LoanItemUnavailable,
    begin_sprzet_id_rename, complete_sprzet_id_rename, SprzetRenameError,
    SprzetRenameInProgress, SprzetRenameTooManyActiveLoans,
    get_all_items, get_item, get_items_by_parent, get_list_setting,
    get_list, get_lists_for_user, create_list, update_list, delete_list,
    add_items_to_list, remove_items_from_list, add_members_to_list, remove_members_from_list,
    get_config, COLLECTION_QR_ASSIGNMENTS, is_predefined_qr_code,
    assign_qr_code, unassign_qr_code, get_qr_assignment, is_loan_current, is_loan_scheduled,
    submit_loan_request, get_loan_request, get_loan_requests, review_loan_request,
    find_loan_request_conflict,
    LoanRequestConflict, LoanRequestAlreadyReviewed, LoanRequestNotFound,
    get_notifications, mark_notification_read, mark_loan_request_notifications_read,
    mark_all_notifications_read,
    _validate_loan_range,
    get_sprzet_qr_assignments, resolve_qr_code, QrAssignmentError
)
from .exports import export_to_csv, export_to_xlsx, export_to_docx, export_to_pdf, export_qr_codes_pdf
from .id_utils import generate_unique_magazyn_id

views_bp = Blueprint('views', __name__, url_prefix='/')


@views_bp.before_app_request
def ensure_login_started_at():
    if session.get('user_id') and not session.get('login_started_at'):
        session['login_started_at'] = _warsaw_now().timestamp()


def parse_qr_sticker_code(raw):
    value = str(raw or '').strip()
    if not value:
        raise ValueError('Nie podano kodu naklejki.')

    code = None
    if value.startswith('http://') or value.startswith('https://'):
        parsed = urlparse(value)
        if parsed.scheme != 'https':
            raise ValueError('Kod naklejki musi używać adresu https.')
        if parsed.hostname and parsed.hostname.lower() != '200wdhigz.github.io':
            raise ValueError('Kod pochodzi z niedozwolonej domeny.')
        if parsed.fragment:
            raise ValueError('Adres naklejki nie może zawierać fragmentu.')
        if parsed.query not in ('', 'dev'):
            raise ValueError('Adres naklejki zawiera niedozwolone parametry.')
        match = re.fullmatch(r'/sprzet/(R[A-Z0-9]{13})', parsed.path)
        if not match:
            raise ValueError('Niepoprawna ścieżka naklejki QR.')
        code = match.group(1)
    elif value.startswith('/') or value.startswith('sprzet/'):
        relative = '/' + value.lstrip('/')
        if relative.startswith('/sprzet/'):
            candidate = relative[len('/sprzet/'):]
            if '?' in candidate:
                candidate, query = candidate.split('?', 1)
                if query != 'dev':
                    raise ValueError('Adres naklejki zawiera niedozwolone parametry.')
            code = candidate
    else:
        code = value

    if not re.fullmatch(r'R[A-Z0-9]{13}', code or ''):
        raise ValueError('Kod naklejki musi mieć format R i dokładnie 13 znaków A-Z lub 0-9.')
    return code

# Maksymalna liczba błędów pokazywanych użytkownikowi w bulk edit
MAX_DISPLAYED_ERRORS = 5

# Cache agregacji sprzętu: typy, lokalizacje, ewidencje (5 minut TTL)
_sprzet_aggregates_cache = {
    'typy': None,
    'lokalizacje': None,
    'wodoszczelnosci': None,
    'ewidencje': None,
    'cached_at': 0,
    'ttl_seconds': 300  # 5 minut
}


def _get_cached_sprzet_aggregates():
    """Zwraca cached agregacje sprzętu jeśli są świeże, inaczej None."""
    from time import time
    now = time()
    if _sprzet_aggregates_cache['cached_at'] and (now - _sprzet_aggregates_cache['cached_at']) < _sprzet_aggregates_cache['ttl_seconds']:
        return {k: v for k, v in _sprzet_aggregates_cache.items() if k not in ['cached_at', 'ttl_seconds']}
    return None


def _cache_sprzet_aggregates(typy, lokalizacje, wodoszczelnosci, ewidencje):
    """Cache'uje agregacje sprzętu z timestamp."""
    from time import time
    _sprzet_aggregates_cache['typy'] = typy
    _sprzet_aggregates_cache['lokalizacje'] = lokalizacje
    _sprzet_aggregates_cache['wodoszczelnosci'] = wodoszczelnosci
    _sprzet_aggregates_cache['ewidencje'] = ewidencje
    _sprzet_aggregates_cache['cached_at'] = time()


def _owners_list() -> list[str]:
    # preferuj konfigurację z Firestore; fallback jest w db_firestore.DEFAULT_APP_LISTS
    return get_list_setting('owners')


def _normalize_owner(val: str | None) -> str | None:
    if val is None:
        return None
    v = str(val).strip()
    if not v:
        return None
    # Dopuszczamy wpis ręczny, ale jeśli pasuje do znanej listy (case-insensitive), normalizujemy do kanonicznej.
    for o in _owners_list():
        if v.casefold() == o.casefold():
            return o
    return v


def _resolve_owner_default(parent_id: str | None) -> str | None:
    """Wylicza domyślnego właściciela na podstawie elementu nadrzędnego (magazyn/półka/szrkzynia).

    Reguła:
    - jeśli parent ma ustawione `owner_default` -> zwróć
    - w przeciwnym razie, jeśli parent ma `owner` -> zwróć
    - w przeciwnym razie None

    Cel: szybkie tworzenie elementów w konkretnym magazynie bez ręcznego przepisywania właściciela.
    """
    if not parent_id:
        return None
    try:
        parent = get_sprzet_item(parent_id)
    except Exception:
        parent = None
    if not parent:
        return None
    return _normalize_owner(parent.get('owner_default') or parent.get('owner'))


def process_uploads(files, folder, id_prefix=None):
    """Waliduje i wgrywa pliki do GCS."""
    ALLOWED_MIMES = {'image/jpeg', 'image/png', 'image/gif', 'image/webp'}
    config = get_config()
    max_size_mb = config.get('max_photo_size_mb', 5)
    max_width = config.get('max_photo_width', 1920)
    MAX_SIZE = max_size_mb * 1024 * 1024
    
    valid_files = [f for f in files if f and f.filename]
    if not valid_files:
        return [], None
        
    saved_urls = []
    for i, f in enumerate(valid_files):
        if f.mimetype not in ALLOWED_MIMES:
            return [], f'Nieobsługiwany typ pliku: {f.filename}'

        f.stream.seek(0, os.SEEK_END)
        size = f.stream.tell()
        f.stream.seek(0)
        if size > MAX_SIZE:
            return [], f'Plik za duży (>{max_size_mb}MB): {f.filename}'

        # Resize if needed
        if max_width:
            try:
                img = Image.open(f.stream)
                if img.width > max_width:
                    w_percent = (max_width / float(img.width))
                    h_size = int((float(img.height) * float(w_percent)))
                    img = img.resize((max_width, h_size), Image.Resampling.LANCZOS)

                    # Save resized image back to a stream
                    output_stream = BytesIO()
                    img.save(output_stream, format='PNG')
                    output_stream.seek(0)
                    f.stream = output_stream
                    f.mimetype = 'image/png'
                else:
                    f.stream.seek(0)
            except Exception as e:
                return [], f'Błąd przetwarzania zdjęcia {f.filename}: {e}'

        if id_prefix:
            import time
            # Dodajemy timestamp, aby uniknąć nadpisywania starych zdjęć o tych samych nazwach
            timestamp = int(time.time())
            blob_name = f"{folder}/{id_prefix}/{id_prefix}_foto{i:02d}_{timestamp}.png"
        else:
            filename = secure_filename(f.filename)
            base, ext = os.path.splitext(filename)
            blob_name = f"{folder}/{base}_{uuid.uuid4().hex[:8]}{ext}"

        url = upload_blob_to_gcs(blob_name, f.stream, f.mimetype)
        saved_urls.append(url)
    return saved_urls, None


def build_user_map(users):
    """
    Tworzy mapowanie user_id -> wyświetlana nazwa użytkownika.
    
    Args:
        users: Lista użytkowników z polami 'id', 'first_name', 'last_name', 'email'
    
    Returns:
        Dict mapujący user_id na wyświetlaną nazwę (imię nazwisko, imię, nazwisko lub email)
    """
    user_map = {}
    for user in users:
        first_name = user.get('first_name', '')
        last_name = user.get('last_name', '')
        if first_name and last_name:
            user_map[user['id']] = f"{first_name} {last_name}"
        elif first_name:
            user_map[user['id']] = first_name
        elif last_name:
            user_map[user['id']] = last_name
        else:
            user_map[user['id']] = user.get('email', user['id'])
    return user_map


def _build_repeated_value_suggestions(items, field: str, category: str, limit: int = 30) -> list[str]:
    groups = {}
    for index, item in enumerate(items):
        if not isinstance(item, dict) or item.get('category') != category:
            continue
        value = item.get(field)
        if not isinstance(value, str):
            continue
        display_value = value.strip()
        if not display_value:
            continue

        normalized_value = display_value.casefold()
        group = groups.setdefault(normalized_value, {
            'count': 0,
            'first_seen': index,
            'variants': {},
        })
        group['count'] += 1
        variant = group['variants'].setdefault(display_value, {
            'count': 0,
            'first_seen': index,
        })
        variant['count'] += 1

    repeated_groups = [group for group in groups.values() if group['count'] > 1]
    repeated_groups.sort(key=lambda group: (-group['count'], group['first_seen']))
    suggestions = []
    for group in repeated_groups[:max(0, limit)]:
        variant = min(group['variants'].items(), key=lambda entry: (-entry[1]['count'], entry[1]['first_seen']))
        suggestions.append(variant[0])
    return suggestions


def _build_equipment_form_suggestions(items) -> dict[str, list[str]]:
    fields = {
        'nazwa_magazyn': ('nazwa', CATEGORIES['MAGAZYN']),
        'nazwa_polka': ('nazwa', CATEGORIES['POLKA']),
        'nazwa_przedmiot': ('nazwa', CATEGORIES['PRZEDMIOT']),
        'typ_namiot': ('typ', CATEGORIES['NAMIOT']),
        'stan_ogolny': ('stan_ogolny', CATEGORIES['NAMIOT']),
        'przeznaczenie': ('przeznaczenie', CATEGORIES['NAMIOT']),
        'kolor_dachu': ('kolor_dachu', CATEGORIES['NAMIOT']),
        'kolor_bokow': ('kolor_bokow', CATEGORIES['NAMIOT']),
        'znak_szczegolny': ('znak_szczegolny', CATEGORIES['NAMIOT']),
        'do_czego_zelastwo': ('do_czego', CATEGORIES['ZELASTWO']),
        'typ_materaca': ('typ_materaca', CATEGORIES['MATERACE']),
    }
    return {
        suggestion_key: _build_repeated_value_suggestions(items, field, category)
        for suggestion_key, (field, category) in fields.items()
    }


def _build_qty_suggestions(category_value: str, limit: int = 12) -> list[str]:
    """Buduje krótką listę podpowiedzi ilości na podstawie istniejących elementów."""
    seen: set[str] = set()
    out: list[str] = []
    for s in get_all_sprzet():
        if s.get('category') != category_value:
            continue
        val = s.get('ilosc')
        if val is None:
            continue
        v = str(val).strip()
        if not v:
            continue
        if v in seen:
            continue
        seen.add(v)
        out.append(v)
        if len(out) >= limit:
            break
    return out


def _build_do_czego_suggestions() -> list[str]:
    """Buduje listę podpowiedzi dla pola 'do_czego' (typ namiotu/kanadyjki)."""
    seen: set[str] = set()
    for s in get_all_sprzet():
        cat = s.get('category')
        if cat == CATEGORIES['NAMIOT']:
            val = s.get('typ')
            if val:
                seen.add(str(val).strip())
        elif cat == CATEGORIES['KANADYJKI']:
            val = s.get('material')
            if val:
                seen.add(str(val).strip())
    return sorted(list(seen))


def _build_owner_suggestions(limit: int = 40) -> list[str]:
    """Podpowiedzi właściciela: najpierw stała lista, potem unikalne wartości z bazy."""
    seen: set[str] = set()
    out: list[str] = []

    for o in _owners_list():
        if o not in seen:
            out.append(o)
            seen.add(o)

    # Dodaj to co już jest w sprzęcie (jeśli ktoś wpisał niestandardowe)
    for s in get_all_sprzet():
        v = s.get('owner')
        if not v:
            continue
        vv = str(v).strip()
        if not vv or vv in seen:
            continue
        out.append(vv)
        seen.add(vv)
        if len(out) >= limit:
            break

    return out


def _normalize_qty_fields(data: dict, category_value: str) -> None:
    """Czyści/normalizuje pola ilości/jednostka w zależności od kategorii."""
    ilosc = (data.get('ilosc') or '').strip() if isinstance(data.get('ilosc'), str) else data.get('ilosc')
    jednostka = (data.get('jednostka') or '').strip() if isinstance(data.get('jednostka'), str) else data.get('jednostka')

    # Usuń puste
    if ilosc in (None, ''):
        data.pop('ilosc', None)
    if jednostka in (None, ''):
        data.pop('jednostka', None)

    # Normalizacja jednostek: wszędzie zapisujemy sztuki jako '.szt'
    if 'jednostka' in data and isinstance(data.get('jednostka'), str):
        j = data['jednostka'].strip().lower()
        if j in {'szt', 'szt.', 'sztuki', '.szt', '.szt.', 'pcs', 'piece', 'pieces'}:
            data['jednostka'] = '.szt'

    # Walidacja jednostki dla żelastwo/kanadyjki/materace
    if category_value == CATEGORIES['ZELASTWO']:
        allowed = {'zest.', '.szt'}
        # domyślnie zest.
        if 'jednostka' not in data:
            data['jednostka'] = 'zest.'
        elif data.get('jednostka') not in allowed:
            data.pop('jednostka', None)
            data['jednostka'] = 'zest.'
    if category_value in {CATEGORIES['KANADYJKI'], CATEGORIES['MATERACE']}:
        # Kanadyjki i materace tylko szt.
        data['jednostka'] = '.szt'

    # Spróbuj zamienić ilość na int gdy wygląda na liczbę
    if 'ilosc' in data:
        try:
            iv = int(str(data['ilosc']).strip())
            if iv < 0:
                data.pop('ilosc', None)
            else:
                data['ilosc'] = iv
        except Exception:
            # zostaw jako string jeśli ktoś wpisze nietypową wartość
            pass

# =======================================================================
#               WIDOKI BAZOWE (Logowanie/Wylogowanie)
# =======================================================================

@views_bp.route('/')
def home():
    """Strona startowa - dostępna bez logowania."""
    return render_template('home.html')

@views_bp.route('/sprzety')
@pin_restricted_required
def sprzet_list():
    from time import perf_counter
    start = perf_counter()
    
    parent_id = request.args.get('parent_id')
    search_query = request.args.get('search')
    category = request.args.get('category')
    owner = request.args.get('owner')

    # Podstawowe filtry
    typ = request.args.get('typ')
    wodoszczelnosc = request.args.get('wodoszczelnosc')
    lokalizacja = request.args.get('lokalizacja')
    oficjalna_ewidencja = request.args.get('oficjalna_ewidencja')

    filters = []
    if category:
        filters.append(('category', '==', category))
    if owner:
        filters.append(('owner', '==', owner))
    if typ:
        filters.append(('typ', '==', typ))
    if wodoszczelnosc:
        filters.append(('wodoszczelnosc', '==', wodoszczelnosc))
    if lokalizacja:
        filters.append(('lokalizacja', '==', lokalizacja))
    if oficjalna_ewidencja:
        filters.append(('oficjalna_ewidencja', '==', oficjalna_ewidencja))

    if parent_id:
        filters.append(('parent_id', '==', parent_id))

    start_firestore = perf_counter()
    if filters:
        items = get_items_by_filters(COLLECTION_SPRZET, filters, order_by='__name__', direction=firestore.Query.ASCENDING)
    else:
        # Jeśli nie ma filtrów ani parent_id, a nie jest to wyszukiwanie, pokaż tylko Magazyny
        items = get_all_sprzet(category=CATEGORIES['MAGAZYN']) if not search_query else get_all_sprzet()
    after_firestore = perf_counter()

    # Wyszukiwanie lokalne (Firestore nie wspiera łatwo full-text search bez zewnętrznych usług)
    if search_query:
        s = search_query.lower().strip()

        # Lista pól, po których chcemy szukać (dużo danych jest opcjonalnych, więc wszystko przez str()).
        # Celowo obejmujemy pola ogólne + specyficzne dla kategorii.
        searchable_fields = [
            'id', 'nazwa', 'typ',
            'przeznaczenie',
            'lokalizacja', 'magazyn_display',
            'informacje', 'uwagi',
            'stan_ogolny',
            'wodoszczelnosc',
            'ilosc', 'jednostka',
            'oficjalna_ewidencja',
            'owner',
            # namioty
            'zapalki', 'kolor_dachu', 'kolor_bokow',
            # żelastwo
            'typ_zelastwa', 'do_czego',
            # kanadyjki
            'material',
            # kompatybilność wsteczna/importy
            'historia',
        ]

        def _matches(item: dict) -> bool:
            for key in searchable_fields:
                try:
                    if s in str(item.get(key, '')).lower():
                        return True
                except Exception:
                    # W razie nietypowych typów danych w polach – pomiń.
                    continue
            return False

        items = [i for i in items if _matches(i)]

    # Pobieramy unikalne wartości do filtrów - z cache jeśli dostępne
    start_agg = perf_counter()
    cached_agg = _get_cached_sprzet_aggregates()
    
    if cached_agg:
        typy = cached_agg['typy']
        lokalizacje = cached_agg['lokalizacje']
        wodoszczelnosci = cached_agg['wodoszczelnosci']
        ewidencje = cached_agg['ewidencje']
        agg_source = 'cache'
    else:
        all_items = get_all_sprzet()
        typy = sorted(list(set(i.get('typ') for i in all_items if i.get('typ'))))
        lokalizacje = sorted(list(set(i.get('lokalizacja') for i in all_items if i.get('lokalizacja'))))
        wodoszczelnosci = sorted(list(set(i.get('wodoszczelnosc') for i in all_items if i.get('wodoszczelnosc'))))
        ewidencje = sorted(list(set(i.get('oficjalna_ewidencja') for i in all_items if i.get('oficjalna_ewidencja'))))
        _cache_sprzet_aggregates(typy, lokalizacje, wodoszczelnosci, ewidencje)
        agg_source = 'firestore'
        # Użyj all_items dla sprzet_map (zamiast drugiego get_all_sprzet())
    
    after_agg = perf_counter()
    
    # Pobieramy mapę ID -> obiekt dla wszystkich sprzętów (jeśli z cache, musimy pobrać raz więcej dla mapy)
    if cached_agg:
        all_items = get_all_sprzet()  # Musimy pobrać dla mapy hierarchii
    
    sprzet_map = {s['id']: s for s in all_items if 'id' in s}

    # Dodajemy informację o nazwie magazynu nadrzędnego
    for item in items:
        # Poczyszczenie po ewentualnych brakach w logice filtrów/importów
        if not item.get('magazyn_display'):
            # Szukamy nadrzędnego magazynu w hierarchii
            curr = item
            visited = set()
            while curr.get('parent_id') and curr['parent_id'] not in visited:
                visited.add(curr['id'])
                parent = sprzet_map.get(curr['parent_id'])
                if not parent:
                    break
                if parent.get('category') == CATEGORIES['MAGAZYN']:
                    item['magazyn_display'] = parent.get('nazwa') or parent.get('id')
                    item['magazyn_id'] = parent.get('id')
                    break
                curr = parent

        if not item.get('magazyn_display'):
            if item.get('lokalizacja'):
                item['magazyn_display'] = item['lokalizacja']
            else:
                item['magazyn_display'] = 'N/A'

        # Ochrona danych osobowych dla Zgłaszającego
        if session.get('user_role') not in ['quartermaster', 'admin']:
            # Sprawdzamy czy jest jakieś aktywne wypożyczenie
            # (mapa będzie zbudowana raz, poza pętlą)
            item['is_loaned'] = False  # default, będzie ustawione poniżej
    
    # Jeśli nie admin/quartermaster, dodaj flagi wypożyczeń raz (N+1 fix)
    if items and session.get('user_role') not in ['quartermaster', 'admin']:
        active_loans = get_active_loans()
        loan_items = set(l.get('item_id') for l in active_loans)
        for item in items:
            item['is_loaned'] = item.get('id') in loan_items

    # Grupowanie Żelastwa i Kanadyjek (tylko jeśli nie jest to wyszukiwanie globalne i jesteśmy wewnątrz jakiegoś rodzica)
    grouped_items = []
    if parent_id and not search_query:
        # Grupowanie Żelastwa
        zelastwo = [i for i in items if i.get('category') == CATEGORIES['ZELASTWO']]
        other_items = [i for i in items if i.get('category') not in {CATEGORIES['ZELASTWO'], CATEGORIES['KANADYJKI']}]
        kanadyjki = [i for i in items if i.get('category') == CATEGORIES['KANADYJKI']]

        # Grupowanie Żelastwa: (do_czego, typ_zelastwa, sprawny)
        zel_groups = {}
        for z in zelastwo:
            key = (z.get('do_czego', 'Inne'), z.get('typ_zelastwa', 'Brak typu'), z.get('sprawny', 'Tak'))
            if key not in zel_groups:
                zel_groups[key] = []
            zel_groups[key].append(z)

        for key, group in zel_groups.items():
            if len(group) > 1:
                # Tworzymy wirtualny obiekt grupy
                rep = group[0]
                grouped_items.append({
                    'id': f"GROUP_ZEL_{rep.get('id')}",
                    'category': CATEGORIES['ZELASTWO'],
                    'nazwa': f"{len(group)}x {rep.get('typ_zelastwa')} ({rep.get('do_czego')}) - {'Sprawne' if key[2] == 'Tak' else 'Niesprawne'}",
                    'is_group': True,
                    'group_ids': [g['id'] for g in group],
                    'magazyn_display': rep.get('magazyn_display'),
                    'oficjalna_ewidencja': rep.get('oficjalna_ewidencja', 'Nie')
                })
            else:
                grouped_items.extend(group)

        # Grupowanie Kanadyjek: (material, sprawny)
        kan_groups = {}
        for k in kanadyjki:
            key = (k.get('material', 'materiałowe'), k.get('sprawny', 'Tak'))
            if key not in kan_groups:
                kan_groups[key] = []
            kan_groups[key].append(k)

        for key, group in kan_groups.items():
            if len(group) > 1:
                rep = group[0]
                grouped_items.append({
                    'id': f"GROUP_KAN_{rep.get('id')}",
                    'category': CATEGORIES['KANADYJKI'],
                    'nazwa': f"{len(group)}x Kanadyjka {key[0]} - {'Sprawna' if key[1] == 'Tak' else 'Niesprawna'}",
                    'is_group': True,
                    'group_ids': [g['id'] for g in group],
                    'magazyn_display': rep.get('magazyn_display'),
                    'oficjalna_ewidencja': rep.get('oficjalna_ewidencja', 'Nie')
                })
            else:
                grouped_items.extend(group)

        grouped_items.extend(other_items)
        items = grouped_items

    # Fast-card: jeśli jesteśmy w folderze (parent_id) -> policz które elementy mają dzieci.
    # Dotyczy: namiot/przedmiot/żelastwo/kanadyjki/materace.
    if parent_id and items:
        children = get_items_by_parent(parent_id)
        parent_ids_with_children = {c.get('parent_id') for c in children if c.get('parent_id')}
        fast_card_cats = {CATEGORIES['NAMIOT'], CATEGORIES['PRZEDMIOT'], CATEGORIES['ZELASTWO'], CATEGORIES['KANADYJKI'], CATEGORIES['MATERACE']}
        for it in items:
            it['has_children'] = (it.get('id') in parent_ids_with_children)
            it['fast_card'] = (it.get('category') in fast_card_cats)

    # Fast-card: ustaw flagi dla namiot/przedmiot/żelastwo/kanadyjki/materace, żeby UI mógł
    # przekierować klik w nazwę prosto na kartę, jeśli element nie ma dzieci.
    if items:
        fast_card_cats = {CATEGORIES['NAMIOT'], CATEGORIES['PRZEDMIOT'], CATEGORIES['ZELASTWO'], CATEGORIES['KANADYJKI'], CATEGORIES['MATERACE']}
        # Minimalnie: sprawdzamy dzieci tylko dla elementów, które mogą używać fast-card.
        candidate_parent_ids = [it.get('id') for it in items if it.get('id') and it.get('category') in fast_card_cats]
        parent_ids_with_children: set[str] = set()
        for pid in candidate_parent_ids:
            try:
                children = get_items_by_parent(pid)
            except Exception:
                children = []
            if children:
                parent_ids_with_children.add(pid)

        for it in items:
            it['fast_card'] = (it.get('category') in fast_card_cats)
            # default False; tylko dla kandydatów liczymy realnie
            it['has_children'] = (it.get('id') in parent_ids_with_children)

    parent_item = get_sprzet_item(parent_id) if parent_id else None
    if parent_item:
        from .gcs_utils import list_equipment_photos, refresh_urls
        zdjecia_z_bazy = parent_item.get('zdjecia')
        if zdjecia_z_bazy is not None:
            parent_item['zdjecia_lista_url'] = refresh_urls(zdjecia_z_bazy)
        else:
            parent_item['zdjecia_lista_url'] = list_equipment_photos(parent_id)

    end = perf_counter()
    
    if os.getenv("ENABLE_TIMING_LOGS") == "1":
        current_app.logger.debug(
            "sprzet_list timings: firestore=%.3fs aggregates=%.3fs(source=%s) total=%.3fs count=%s search=%s parent=%s filters=%s",
            after_firestore - start_firestore,
            after_agg - start_agg,
            agg_source,
            end - start,
            len(items),
            bool(search_query),
            bool(parent_id),
            len(filters),
        )

    return render_template('sprzet_list.html',
                            sprzet_list=items,
                            typy=typy,
                            lokalizacje=lokalizacje,
                            wodoszczelnosci=wodoszczelnosci,
                            ewidencje=ewidencje,
                            kategorie=CATEGORIES,
                            parent_item=parent_item,
                            selected_filters=request.args,
                            qr_url=os.getenv('QR_URL'))


# =======================================================================
#                       WIDOKI SPRZĘTU I ZDJĘĆ
# =======================================================================

def _validate_tent_values(data):
    if (data.get('category') or '').strip() != CATEGORIES['NAMIOT']:
        return None

    tent_type = (data.get('typ') or '').strip()
    data['typ'] = tent_type
    stakes = (data.get('zapalki') or '').strip()
    normalized_type = tent_type.casefold()

    if normalized_type in {'mała dycha', 'duża dycha'} and stakes not in {'5', '6'}:
        return 'Dla namiotu Mała/Duża dycha wybierz liczbę zapałek: 5 lub 6.'
    if normalized_type == 'ns' and stakes not in {'3', '4'}:
        return 'Dla namiotu NS podaj liczbę przęseł: 3 lub 4.'

    if stakes:
        data['zapalki'] = stakes
    else:
        data.pop('zapalki', None)
    return None

@views_bp.route('/sprzet/add', methods=['GET', 'POST'])
@quartermaster_required
def sprzet_add():
    # Zapamiętujemy skąd użytkownik przyszedł (pełny querystring listy), żeby po flash/redirect wrócić do kontekstu.
    return_query = (request.args.get('return') or request.form.get('return') or '').strip()

    if request.method == 'POST':
        category = request.form.get('category')

        # Automatyczne generowanie ID dla wybranych kategorii
        if category in [CATEGORIES['ZELASTWO'], CATEGORIES['KANADYJKI'], CATEGORIES['MATERACE'], CATEGORIES['PRZEDMIOT']]:
            db = get_firestore_client()
            for _ in range(20):
                candidate = db.collection(COLLECTION_SPRZET).document().id.upper()
                if not is_predefined_qr_code(candidate) and not get_sprzet_item(candidate):
                    sprzet_id = candidate
                    break
            else:
                sprzet_id = ''
        elif category == CATEGORIES['MAGAZYN']:
            # Human-readable ID based on warehouse name, e.g. MAG_WARSZAWA / MAG_WARSZAWA_2
            magazyn_name = (request.form.get('nazwa') or request.form.get('lokalizacja') or '').strip()
            existing_ids = {s.get('id') for s in get_all_sprzet() if s.get('id')}
            sprzet_id = generate_unique_magazyn_id(magazyn_name, existing_ids)
        else:
            dozwolone_znaki = {' ':'_','Ą':'A','Ę':'E','Ć':'C','Ź':'Z','Ż':'Z'}
            sprzet_id = request.form.get('id', '').strip().upper().translate(str.maketrans(dozwolone_znaki))
            sprzet_id = re.sub(r'[^0-9A-Z_]','',sprzet_id)

        if not sprzet_id:
            flash('Błąd: Nie wygenerowano lub nie podano ID.', 'danger')
            return redirect(url_for('views.sprzet_add') + (f'?return={return_query}' if return_query else ''))

        if is_predefined_qr_code(sprzet_id):
            flash(f'ID {sprzet_id} jest zarezerwowane dla formatu naklejki QR.', 'danger')
            return redirect(url_for('views.sprzet_add') + (f'?return={return_query}' if return_query else ''))

        if get_sprzet_item(sprzet_id):
            flash(f'Sprzęt o ID {sprzet_id} już istnieje!', 'danger')
        else:
            data = {k: v for k, v in request.form.items() if k != 'id'}
            if 'oficjalna_ewidencja' not in data:
                data['oficjalna_ewidencja'] = 'Nie'

            tent_error = _validate_tent_values(data)
            if tent_error:
                flash(tent_error, 'danger')
                return redirect(url_for('views.sprzet_add') + (f'?return={return_query}' if return_query else ''))

            # Właściciel: wymagany dla określonych kategorii
            owner_required_cats = {CATEGORIES['NAMIOT'], CATEGORIES['PRZEDMIOT'], CATEGORIES['ZELASTWO'], CATEGORIES['KANADYJKI'], CATEGORIES['MATERACE']}
            owner = _normalize_owner(data.get('owner'))
            if data.get('category') in owner_required_cats:
                if not owner:
                    flash('Wybierz właściciela (pole wymagane).', 'danger')
                    return redirect(url_for('views.sprzet_add') + (f'?return={return_query}' if return_query else ''))
                if owner not in _owners_list():
                    flash('Nieprawidłowy właściciel. Wybierz jedną z dostępnych opcji.', 'danger')
                    return redirect(url_for('views.sprzet_add') + (f'?return={return_query}' if return_query else ''))
                data['owner'] = owner
            else:
                # dla magazyn/półka owner nie jest wymagany
                if owner:
                    # opcjonalnie normalizuj, ale jeśli to nie znana wartość, zostaw jak wpisano
                    data['owner'] = owner
                else:
                    data.pop('owner', None)

            # Domyślny właściciel tylko na magazyn/półka
            if data.get('category') in {CATEGORIES['MAGAZYN'], CATEGORIES['POLKA']}:
                od = _normalize_owner(data.get('owner_default'))
                if od:
                    data['owner_default'] = od
                else:
                    data.pop('owner_default', None)
            else:
                data.pop('owner_default', None)

            _normalize_qty_fields(data, category)

            # Obsługa zdjęć także przy dodawaniu
            urls, err = process_uploads(request.files.getlist('nowe_zdjecia'), 'sprzet', sprzet_id)
            if err:
                flash(err, 'warning')
            if urls:
                data['zdjecia'] = urls

            try:
                set_item(COLLECTION_SPRZET, sprzet_id, data)
            except SprzetRenameInProgress as e:
                flash(str(e), 'danger')
                return redirect(url_for('views.sprzet_add') + (f'?return={return_query}' if return_query else ''))
            add_log(session.get('user_id'), 'add', 'sprzet', sprzet_id, after=data)
            # Ogólny warunek: liczba logów (log_count)
            try:
                from .achievements_service import maybe_award_on_log
                maybe_award_on_log(session.get('user_id'), 'add', 'sprzet', (data or {}).get('category'))
            except Exception as _ach_err:
                current_app.logger.warning(f"Achievements check (log:add sprzet) failed: {_ach_err}")
            # Automatyczne osiągnięcia – dodanie elementu (z opcjonalnym filtrem kategorii)
            try:
                from .achievements_service import maybe_award_on_item_created
                maybe_award_on_item_created(session.get('user_id'), data.get('category'))
            except Exception as _ach_err:
                current_app.logger.warning(f"Achievements check (item_created) failed: {_ach_err}")
            flash(f'Sprzęt {sprzet_id} został dodany.', 'success')
            # Po dodaniu wróć do kontekstu listy, jeśli był podany
            if return_query:
                return redirect(url_for('views.sprzet_list') + f'?{return_query}')
            return redirect(url_for('views.sprzet_list'))

    # Filtrujemy potencjalnych rodziców: tylko Magazyny i Półki/Skrzynie
    all_sprzet = get_all_sprzet()
    potential_parents = [s for s in all_sprzet if s.get('category') in [CATEGORIES['MAGAZYN'], CATEGORIES['POLKA']]]
    value_suggestions = _build_equipment_form_suggestions(all_sprzet)

    # Prefill parent_id z querystring (ułatwia dodawanie elementów w konkretnym magazynie/półce)
    prefill_parent_id = (request.args.get('parent_id') or '').strip().upper() or None

    # Opcjonalny prefill na podstawie istniejącego elementu (wzoru)
    prefill = {}
    copy_from = (request.args.get('copy_from') or '').strip().upper() or None
    if copy_from:
        src = get_sprzet_item(copy_from)
        if not src:
            flash(f'Nie znaleziono elementu źródłowego: {html.escape(copy_from)}', 'warning')
        else:
            # Zbiór dozwolonych pól do skopiowania (bez identyfikatorów i pól systemowych)
            allowed_keys = {
                'category', 'parent_id', 'nazwa', 'typ', 'informacje', 'uwagi', 'historia', 'przeznaczenie',
                'wodoszczelnosc', 'stan_ogolny', 'zapalki', 'kolor_dachu', 'kolor_bokow', 'znak_szczegolny',
                'gps_lat', 'gps_lng', 'lokalizacja', 'oficjalna_ewidencja', 'sprawny', 'czyWraca', 'owner',
                'ilosc', 'jednostka', 'do_czego', 'typ_zelastwa', 'material', 'typ_materaca', 'zakup', 'przejecie'
            }
            prefill = {k: v for k, v in src.items() if k in allowed_keys}
            # Jeśli w URL podano parent_id, nadpisz z URL (ważniejsze dla kontekstu magazynu)
            if prefill_parent_id:
                prefill['parent_id'] = prefill_parent_id

    # Podpowiedź owner domyślnie z parent (dla UI)
    default_owner = _resolve_owner_default(prefill.get('parent_id') or prefill_parent_id)

    return render_template('sprzet_edit.html',
                           sprzet=None,
                           categories=CATEGORIES,
                           magazyny_names=get_list_setting('magazyny_names'),
                           all_items=potential_parents,
                           value_suggestions=value_suggestions,
                           qty_suggestions_zelastwo=_build_qty_suggestions(CATEGORIES['ZELASTWO']),
                           qty_suggestions_kanadyjki=_build_qty_suggestions(CATEGORIES['KANADYJKI']),
                           qty_suggestions_materace=_build_qty_suggestions(CATEGORIES['MATERACE']),
                           do_czego_suggestions=_build_do_czego_suggestions(),
                           owner_suggestions=_build_owner_suggestions(),
                           default_owner=default_owner,
                           prefill_parent_id=prefill.get('parent_id') or prefill_parent_id,
                           prefill=prefill,
                           return_query=return_query)

@views_bp.route('/sprzet/import', methods=['GET', 'POST'])
@quartermaster_required
def sprzet_import():
    diff_data = []
    if request.method == 'POST' and 'file' in request.files:
        f = request.files['file']
        if f.filename:
            ext = os.path.splitext(f.filename)[1].lower()
            try:
                if ext == '.csv':
                    df = pd.read_csv(f, on_bad_lines='skip').fillna('')
                elif ext == '.xlsx':
                    df = pd.read_excel(f).fillna('')
                else:
                    flash('Nieobsługiwany format pliku.', 'danger')
                    return redirect(url_for('views.sprzet_import'))

                # Normalizacja nagłówków: obsługujemy zarówno stare pliki z nagłówkami PL
                # jak i exporty z tej aplikacji (snake_case).
                # Mapujemy nagłówek -> wewnętrzny klucz w Firestore.
                header_aliases = {
                    # podstawowe
                    'ID': 'id',
                    'id': 'id',
                    'Typ': 'typ',
                    'typ': 'typ',
                    'Nazwa': 'nazwa',
                    'nazwa': 'nazwa',
                    'Category': 'category',
                    'category': 'category',
                    'parent_id': 'parent_id',
                    'Parent ID': 'parent_id',

                    # pola tekstowe
                    'Informacje': 'informacje',
                    'informacje': 'informacje',
                    'Uwagi konserwacyjne': 'uwagi',
                    'Uwagi': 'uwagi',
                    'uwagi': 'uwagi',
                    'Historia': 'historia',
                    'historia': 'historia',
                    'Przeznaczenie': 'przeznaczenie',
                    'przeznaczenie': 'przeznaczenie',

                    # magazyn/lokalizacja
                    'Magazyn': 'lokalizacja',
                    'Lokalizacja': 'lokalizacja',
                    'lokalizacja': 'lokalizacja',

                    # ewidencja
                    'oficjalna_ewidencja': 'oficjalna_ewidencja',
                    'Oficjalna ewidencja': 'oficjalna_ewidencja',

                    # ilości
                    'ilosc': 'ilosc',
                    'Ilość': 'ilosc',
                    'jednostka': 'jednostka',
                    'Jednostka': 'jednostka',

                    # właściciel
                    'owner': 'owner',
                    'Właściciel': 'owner',

                    # sprawność
                    'sprawny': 'sprawny',
                    'Sprawny': 'sprawny',

                    # namioty
                    'Wodoszczelność': 'wodoszczelnosc',
                    'wodoszczelnosc': 'wodoszczelnosc',
                    'Stan ogólny': 'stan_ogolny',
                    'stan_ogolny': 'stan_ogolny',
                    'Zapałki': 'zapalki',
                    'zapalki': 'zapalki',
                    'Kolor dachu': 'kolor_dachu',
                    'kolor_dachu': 'kolor_dachu',
                    'Kolor boków': 'kolor_bokow',
                    'kolor_bokow': 'kolor_bokow',

                    # importy historyczne
                    'ZMIANA STANU (WRACA DO WARSZAWY)': 'czyWraca',
                    'czyWraca': 'czyWraca',
                    'return': 'return',
                    'zdjecia': 'zdjecia',
                    'Zdjęcia': 'zdjecia',
                }

                df = df.rename(columns=lambda c: header_aliases.get(str(c).strip(), str(c).strip()))

                # Standaryzacja ID
                if 'id' not in df.columns:
                    flash('Brak kolumny ID w pliku.', 'danger')
                    return redirect(url_for('views.sprzet_import'))

                all_sprzet = {s['id']: s for s in get_all_sprzet()}

                for _, row in df.iterrows():
                    sid = str(row['id']).upper().strip()
                    if not sid or sid == 'NAN': continue

                    # Budujemy new_data z tych kolumn, które odpowiadają znanym polom (po rename).
                    # Uwaga: pozwalamy też na czyszczenie pól (pusta wartość) – wtedy różnica ma być wykryta.
                    allowed_fields = {
                        'typ', 'zakup', 'przejecie', 'znak_szczegolny',
                        'zapalki', 'kolor_dachu', 'kolor_bokow',
                        'czyWraca', 'wodoszczelnosc', 'stan_ogolny',
                        'uwagi', 'lokalizacja', 'przeznaczenie', 'historia',
                        'oficjalna_ewidencja', 'informacje',
                        'category', 'parent_id', 'nazwa', 'zdjecia',
                        'ilosc', 'jednostka', 'sprawny', 'owner',
                        'return'
                    }

                    allowed_fields_category = {
                        "MAGAZYN": {"owner_default", "nazwa", "gps_lat", "gps_lon", "uwagi", "informacje", "historia"},
                        "POLKA": {'parent_id', "owner_default", "nazwa", "uwagi", "informacje", "historia"},
                        "NAMIOT": {"owner", "typ", "wodoszczelnosc", "stan_ogolny", "przeznaczenie", "zakup", "przejecie", "kolor_dachu", "kolor_bokow", "znak_szczegolny","zapalki", "czyWraca", "oficjalna_ewidencja", "uwagi", "historia", "sprawny"},
                        "PRZEDMIOT": {"parent_id", "owner", "nazwa", "ilosc", "sprawny", "czyWraca", "oficjalna_ewidencja", "uwagi", "historia"},
                        "ZELASTWO": {"do_czego", "typ_zelastwa", "sprawny", "oficjalna_ewidencja", "czyWraca", "uwagi", "historia", "jednostka", "ilosc", "owner", "parent_id"},
                        "KANADYJKI": {"parent_id","owner","material","ilosc","sprawny","czyWraca","oficjalna_ewidencja","uwagi","historia","jednostka"},
                        "MATERACE": {"parent_id","owner","material","ilosc","sprawny","czyWraca","oficjalna_ewidencja","uwagi","historia"}
                    }
                    row_dict = row.to_dict()
                    new_data = {}
                    for k, v in row_dict.items():
                        if k == 'id':
                            continue
                        if k not in allowed_fields:
                            continue
                        # Pandas czasem trzyma liczby jako float; standaryzujemy do stringa jak wcześniej.
                        new_data[k] = str(v).strip()

                    if sid in all_sprzet:
                        old_data = {k: v for k, v in all_sprzet[sid].items() if k not in ['id', 'zdjecia_lista_url']}
                        diffs = {}
                        for k, v in new_data.items():
                            old_val = str(old_data.get(k, '')).strip()
                            # wykrywaj zmiany również gdy nowa wartość jest pusta (czyli czyszczenie pola)
                            if v != old_val:
                                 diffs[k] = {'old': old_val, 'new': v}

                        if diffs:
                            diff_data.append({'id': sid, 'diffs': diffs, 'new_data': new_data, 'before_data': old_data})
                    else:
                        diff_data.append({'id': sid, 'diffs': {}, 'new_data': new_data})

                if not diff_data:
                    flash('Brak różnic lub nowych danych do zaimportowania.', 'info')

            except Exception as e:
                flash(f'Błąd przetwarzania pliku: {e}', 'danger')

    return render_template('sprzet_import.html', diff_data=diff_data)

@views_bp.route('/sprzet/import/confirm', methods=['POST'])
@quartermaster_required
def sprzet_import_confirm():
    import_ids = request.form.getlist('import_ids')
    count = 0
    for sid in import_ids:
        data_json = request.form.get(f'data_{sid}')
        if data_json:
            data = json.loads(data_json)
            before_json = request.form.get(f'before_{sid}')
            before_data = json.loads(before_json) if before_json else None
            
            set_item(COLLECTION_SPRZET, sid, data)
            add_log(session.get('user_id'), 'import', 'sprzet', sid, before=before_data, after=data)
            count += 1
    
    flash(f'Pomyślnie zaimportowano/zaktualizowano {count} pozycji.', 'success')
    return redirect(url_for('views.sprzet_list'))

@views_bp.route('/sprzet/edit/<sprzet_id>', methods=['GET', 'POST'])
@quartermaster_required
def sprzet_edit(sprzet_id):
    sprzet = get_sprzet_item(sprzet_id)
    if not sprzet:
        flash('Nie znaleziono sprzętu.', 'danger')
        return redirect(url_for('views.sprzet_list'))

    # Zachowaj kontekst listy (przekazywany jako ?return=...)
    return_query = (request.args.get('return') or request.form.get('return') or '').strip()

    if request.method == 'POST':
        technical_fields = {'id', 'kolejnosc_zdjec', 'kolejnosc_zdjec_present', 'usun_zdjecia'}
        data = {k: v for k, v in request.form.items() if k not in technical_fields}

        tent_error = _validate_tent_values(data)
        if tent_error:
            flash(tent_error, 'danger')
            return redirect(url_for('views.sprzet_edit', sprzet_id=sprzet_id) + (f'?return={return_query}' if return_query else ''))

        # Właściciel: wymagany dla określonych kategorii (bez dziedziczenia)
        owner_required_cats = {CATEGORIES['NAMIOT'], CATEGORIES['PRZEDMIOT'], CATEGORIES['ZELASTWO'], CATEGORIES['KANADYJKI'], CATEGORIES['MATERACE']}
        owner = _normalize_owner(data.get('owner'))
        if data.get('category') in owner_required_cats:
            if not owner:
                flash('Wybierz właściciela (pole wymagane).', 'danger')
                return redirect(url_for('views.sprzet_edit', sprzet_id=sprzet_id) + (f'?return={return_query}' if return_query else ''))
            if owner not in _owners_list():
                flash('Nieprawidłowy właściciel. Wybierz jedną z dostępnych opcji.', 'danger')
                return redirect(url_for('views.sprzet_edit', sprzet_id=sprzet_id) + (f'?return={return_query}' if return_query else ''))
            data['owner'] = owner
        else:
            if owner:
                data['owner'] = owner
            else:
                data.pop('owner', None)

        # Domyślny właściciel tylko na magazyn/półka
        if data.get('category') in {CATEGORIES['MAGAZYN'], CATEGORIES['POLKA']}:
            od = _normalize_owner(data.get('owner_default'))
            if od:
                data['owner_default'] = od
            else:
                data.pop('owner_default', None)
        else:
            data.pop('owner_default', None)

        _normalize_qty_fields(data, sprzet.get('category'))

        from .gcs_utils import extract_blob_name, list_equipment_photos, delete_blob_from_gcs
        from collections import Counter, defaultdict, deque

        aktualne_zdjecia = sprzet.get('zdjecia')
        if aktualne_zdjecia is None:
            aktualne_zdjecia = list_equipment_photos(sprzet_id)
        aktualne_zdjecia = [url for url in (aktualne_zdjecia or []) if url]

        def photo_identity(photo_url):
            blob_name = extract_blob_name(photo_url)
            return ('gcs', blob_name) if blob_name else ('url', photo_url)

        aktualne_identyfikatory = [photo_identity(url) for url in aktualne_zdjecia]
        if 'kolejnosc_zdjec_present' in request.form:
            przeslane_zdjecia = request.form.getlist('kolejnosc_zdjec')
            przeslane_identyfikatory = [photo_identity(url) for url in przeslane_zdjecia]
            if Counter(przeslane_identyfikatory) != Counter(aktualne_identyfikatory):
                flash('Lista zdjęć zmieniła się. Odśwież formularz i spróbuj ponownie.', 'warning')
                return redirect(url_for('views.sprzet_edit', sprzet_id=sprzet_id) + (f'?return={return_query}' if return_query else ''))

            zdjecia_po_kolejnosci = defaultdict(deque)
            for photo_url, identity in zip(aktualne_zdjecia, aktualne_identyfikatory):
                zdjecia_po_kolejnosci[identity].append(photo_url)
            zdjecia_w_kolejnosci = [
                zdjecia_po_kolejnosci[identity].popleft()
                for identity in przeslane_identyfikatory
            ]
        else:
            # Starsze formularze nie przesyłały kolejności; zachowaj dotychczasowe ustawienie.
            zdjecia_w_kolejnosci = aktualne_zdjecia

        usun_zdjecia = request.form.getlist('usun_zdjecia')
        usun_identyfikatory = [photo_identity(url) for url in usun_zdjecia]
        if Counter(usun_identyfikatory) - Counter(aktualne_identyfikatory):
            flash('Lista zdjęć zmieniła się. Odśwież formularz i spróbuj ponownie.', 'warning')
            return redirect(url_for('views.sprzet_edit', sprzet_id=sprzet_id) + (f'?return={return_query}' if return_query else ''))

        usun_zestaw = set(usun_identyfikatory)
        blob_names_do_usuniecia = list(dict.fromkeys(
            identity[1] for identity in usun_identyfikatory if identity[0] == 'gcs'
        ))

        # Obsługa nowych zdjęć dopiero po zweryfikowaniu aktualnej listy.
        urls, err = process_uploads(request.files.getlist('nowe_zdjecia'), 'sprzet', sprzet_id)
        if err:
            flash(err, 'warning')

        for blob_name in blob_names_do_usuniecia:
            # Fizycznie usuwamy plik, aby uniknąć fallbacku i osieroconych obiektów.
            delete_blob_from_gcs(blob_name)

        nowa_lista_zdjec = [
            photo_url for photo_url in zdjecia_w_kolejnosci
            if photo_identity(photo_url) not in usun_zestaw
        ]
        if urls:
            nowa_lista_zdjec.extend(urls)

        data['zdjecia'] = nowa_lista_zdjec

        # Przygotuj dane przed zapisem do loga
        before_data = {k: v for k, v in sprzet.items() if k not in ['id', 'zdjecia_lista_url']}

        try:
            update_sprzet(sprzet_id, **data)
        except SprzetRenameInProgress as e:
            flash(str(e), 'danger')
            return redirect(url_for('views.sprzet_card', sprzet_id=sprzet_id) + (f'?return={return_query}' if return_query else ''))
        add_log(session.get('user_id'), 'edit', 'sprzet', sprzet_id, before=before_data, after=data)
        # Automatyczne osiągnięcia – edycja elementu (z opcjonalnym filtrem kategorii)
        try:
            from .achievements_service import maybe_award_on_item_edited
            _cat = data.get('category') or sprzet.get('category')
            maybe_award_on_item_edited(session.get('user_id'), _cat)
        except Exception as _ach_err:
            current_app.logger.warning(f"Achievements check (item_edited) failed: {_ach_err}")
        flash(f'Sprzęt {sprzet_id} został zaktualizowany.', 'success')
        # Przekaż return dalej na kartę, żeby 'Powrót do katalogu' wracał do właściwego miejsca.
        if return_query:
            return redirect(url_for('views.sprzet_card', sprzet_id=sprzet_id) + f'?return={return_query}')
        return redirect(url_for('views.sprzet_card', sprzet_id=sprzet_id))

    # Priorytet dla zdjęć zapisanych w bazie danych (odświeżamy linki), fallback do listowania GCS
    from .gcs_utils import list_equipment_photos
    zdjecia_z_bazy = sprzet.get('zdjecia')
    if zdjecia_z_bazy is not None:
        sprzet['zdjecia_lista_url'] = refresh_urls(zdjecia_z_bazy)
    else:
        sprzet['zdjecia_lista_url'] = list_equipment_photos(sprzet_id)

    # Filtrujemy potencjalnych rodziców: tylko Magazyny i Półki/Skrzynie
    all_sprzet = get_all_sprzet()
    potential_parents = [s for s in all_sprzet if s.get('category') in [CATEGORIES['MAGAZYN'], CATEGORIES['POLKA']]]
    value_suggestions = _build_equipment_form_suggestions(all_sprzet)

    return render_template('sprzet_edit.html',
                           sprzet=sprzet,
                           categories=CATEGORIES,
                           magazyny_names=get_list_setting('magazyny_names'),
                           all_items=potential_parents,
                           value_suggestions=value_suggestions,
                           qty_suggestions_zelastwo=_build_qty_suggestions(CATEGORIES['ZELASTWO']),
                           qty_suggestions_kanadyjki=_build_qty_suggestions(CATEGORIES['KANADYJKI']),
                           qty_suggestions_materace=_build_qty_suggestions(CATEGORIES['MATERACE']),
                           do_czego_suggestions=_build_do_czego_suggestions(),
                           owner_suggestions=_build_owner_suggestions(),
                           default_owner=_resolve_owner_default(sprzet.get('parent_id')),
                           return_query=return_query)


@views_bp.route('/sprzet/delete/<sprzet_id>', methods=['POST'])
@quartermaster_required
def sprzet_delete(sprzet_id):
    try:
        delete_item(COLLECTION_SPRZET, sprzet_id)
    except SprzetRenameInProgress as e:
        flash(str(e), 'danger')
        return redirect(url_for('views.sprzet_card', sprzet_id=sprzet_id))
    add_log(session.get('user_id'), 'delete', 'sprzet', sprzet_id)
    flash(f'Sprzęt {sprzet_id} został usunięty.', 'success')

    return_query = (request.form.get('return_query') or '').strip()
    if return_query:
        return redirect(url_for('views.sprzet_list') + f'?{return_query}')
    return redirect(url_for('views.sprzet_list'))

@views_bp.route('/sprzet/<sprzet_id>/qr/assign', methods=['POST'])
@quartermaster_required
def sprzet_qr_assign(sprzet_id):
    token = request.form.get('_csrf_token')
    if not token or token != session.get('_csrf_token'):
        flash('Błąd weryfikacji CSRF.', 'danger')
        return redirect(url_for('views.sprzet_card', sprzet_id=sprzet_id))
    try:
        code = parse_qr_sticker_code(request.form.get('qr_code'))
        before_qr_codes = get_sprzet_qr_assignments(sprzet_id)
        assign_qr_code(code, sprzet_id)
        after_qr_codes = get_sprzet_qr_assignments(sprzet_id)
        add_log(session.get('user_id'), 'qr_assign', 'sprzet', sprzet_id,
                details={'qr_code': code},
                before={'assigned_qr_codes': before_qr_codes},
                after={'assigned_qr_codes': after_qr_codes})
        flash(f'Przypisano naklejkę {code} do sprzętu {sprzet_id}.', 'success')
    except (QrAssignmentError, ValueError) as e:
        flash(str(e), 'danger')
        try:
            code = parse_qr_sticker_code(request.form.get('qr_code'))
        except ValueError:
            code = None
        assigned_to = get_qr_assignment(code) if code else None
        if assigned_to:
            return redirect(url_for('views.sprzet_card', sprzet_id=assigned_to) + '?open_qr_assign=1')
    return redirect(url_for('views.sprzet_card', sprzet_id=sprzet_id))


@views_bp.route('/sprzet/<sprzet_id>/qr/unassign', methods=['POST'])
@quartermaster_required
def sprzet_qr_unassign(sprzet_id):
    token = request.form.get('_csrf_token')
    if not token or token != session.get('_csrf_token'):
        flash('Błąd weryfikacji CSRF.', 'danger')
        return redirect(url_for('views.sprzet_card', sprzet_id=sprzet_id))
    code = str(request.form.get('qr_code') or '').strip()
    try:
        before_qr_codes = get_sprzet_qr_assignments(sprzet_id)
        unassign_qr_code(code, sprzet_id)
        after_qr_codes = get_sprzet_qr_assignments(sprzet_id)
        add_log(session.get('user_id'), 'qr_unassign', 'sprzet', sprzet_id,
                details={'qr_code': code},
                before={'assigned_qr_codes': before_qr_codes},
                after={'assigned_qr_codes': after_qr_codes})
        flash(f'Odpięto naklejkę {code} od sprzętu {sprzet_id}.', 'success')
    except QrAssignmentError as e:
        flash(str(e), 'danger')
    return redirect(url_for('views.sprzet_card', sprzet_id=sprzet_id))


@views_bp.route('/sprzet/rename_id/<old_id>', methods=['POST'])
@quartermaster_required
def sprzet_rename_id(old_id: str):
    """Backward-compatible endpoint for callers that still use equipment ID rename."""
    return_query = (request.form.get('return_query') or '').strip()
    raw_new_id = (request.form.get('new_id') or '').strip()
    dozwolone_znaki = {
        'ą': 'A', 'ć': 'C', 'ę': 'E', 'ł': 'L', 'ń': 'N', 'ó': 'O', 'ś': 'S', 'ź': 'Z', 'ż': 'Z',
        'Ą': 'A', 'Ć': 'C', 'Ę': 'E', 'Ł': 'L', 'Ń': 'N', 'Ó': 'O', 'Ś': 'S', 'Ź': 'Z', 'Ż': 'Z',
        ' ': '_', '-': '_'
    }
    new_id = raw_new_id.upper().translate(str.maketrans(dozwolone_znaki))
    new_id = re.sub(r'[^0-9A-Z_]', '', new_id)

    if not new_id:
        flash('Nowe ID nie może być puste.', 'danger')
        return redirect(url_for('views.sprzet_card', sprzet_id=old_id) + (f'?return={return_query}' if return_query else ''))
    if new_id == old_id:
        flash('Nowe ID jest identyczne ze starym – brak zmian.', 'info')
        return redirect(url_for('views.sprzet_card', sprzet_id=old_id) + (f'?return={return_query}' if return_query else ''))

    old_doc = get_sprzet_item(old_id)
    if not old_doc:
        flash(f'Nie znaleziono sprzętu {old_id}.', 'danger')
        return redirect(url_for('views.sprzet_list'))

    rename_overrides = {}
    try:
        if old_doc.get('zdjecia') is None:
            from .gcs_utils import list_equipment_photos
            rename_overrides['zdjecia'] = list_equipment_photos(old_id)
    except Exception:
        pass

    try:
        active_loans_moved = begin_sprzet_id_rename(old_id, new_id, overrides=rename_overrides)
    except SprzetRenameError as e:
        flash(str(e), 'danger')
        return redirect(url_for('views.sprzet_card', sprzet_id=old_id) + (f'?return={return_query}' if return_query else ''))

    update_errors = []
    updated_children = 0
    try:
        for child in get_items_by_parent(old_id) or []:
            try:
                update_sprzet(child['id'], parent_id=new_id)
                updated_children += 1
            except Exception:
                update_errors.append(f"child:{child.get('id')}")
    except Exception:
        update_errors.append('children_fetch')

    updated_usterki = 0
    try:
        for usterka in get_usterki_for_sprzet(old_id, order_by_date=False) or []:
            try:
                update_usterka(usterka['id'], sprzet_id=new_id)
                updated_usterki += 1
            except Exception:
                update_errors.append(f"usterka:{usterka.get('id')}")
    except Exception:
        update_errors.append('usterki_fetch')

    updated_loans = active_loans_moved
    try:
        for loan in get_loans_for_item(old_id, order_by_timestamp=False) or []:
            try:
                update_item(COLLECTION_WYPOZYCZENIA, loan['id'], item_id=new_id)
                updated_loans += 1
            except Exception:
                update_errors.append(f"loan:{loan.get('id')}")
    except Exception:
        update_errors.append('loans_fetch')

    if update_errors:
        flash(
            f'Nie udało się zaktualizować wszystkich powiązań ({len(update_errors)} błędów). '
            f'Stary rekord {old_id} pozostaje zablokowany; ponów zmianę ID, aby dokończyć.',
            'warning'
        )
        return redirect(url_for('views.sprzet_card', sprzet_id=old_id) + (f'?return={return_query}' if return_query else ''))

    try:
        complete_sprzet_id_rename(old_id, new_id)
    except Exception as e:
        flash(f'Nie udało się zakończyć zmiany ID ({e}). Stary rekord {old_id} pozostaje zablokowany.', 'warning')
        return redirect(url_for('views.sprzet_card', sprzet_id=old_id) + (f'?return={return_query}' if return_query else ''))

    new_doc = get_sprzet_item(new_id) or {'id': new_id}
    old_doc.pop('_loan_sync', None)
    new_doc.pop('_loan_sync', None)
    add_log(session.get('user_id'), 'rename_id', 'sprzet', new_id,
            details={'from': old_id, 'to': new_id, 'children_updated': updated_children,
                      'usterki_updated': updated_usterki, 'loans_updated': updated_loans},
            before=old_doc, after=new_doc)
    flash(f'Zmieniono ID sprzętu: {old_id} → {new_id}.', 'success')
    if return_query:
        return redirect(url_for('views.sprzet_card', sprzet_id=new_id) + f'?return={return_query}')
    return redirect(url_for('views.sprzet_card', sprzet_id=new_id))


@views_bp.route('/sprzet/<sprzet_id>', methods=['GET', 'POST'])
@login_required
def sprzet_card(sprzet_id):
    return_query = (request.args.get('return') or request.form.get('return') or '').strip()
    qr_target = get_qr_assignment(sprzet_id) if is_predefined_qr_code(sprzet_id) else None
    if qr_target and qr_target != sprzet_id:
        target_url = url_for('views.sprzet_card', sprzet_id=qr_target)
        if return_query:
            target_url += f'?return={return_query}'
        return redirect(target_url)

    if is_predefined_qr_code(sprzet_id):
        legacy_item = get_sprzet_item(sprzet_id)
        if legacy_item:
            sync = legacy_item.get('_loan_sync') if isinstance(legacy_item, dict) else None
            if isinstance(sync, dict) and sync.get('renamed_to'):
                target_url = url_for('views.sprzet_card', sprzet_id=str(sync['renamed_to']))
                if return_query:
                    target_url += f'?return={return_query}'
                return redirect(target_url)

    sprzet_item = get_sprzet_item(sprzet_id)
    if not sprzet_item:
        flash(f'Sprzęt "{sprzet_id}" nie został znaleziony.', 'danger')
        # PIN nie ma dostępu do /sprzety, więc w takim przypadku wróć na home.
        if session.get('is_pin_authenticated') and not session.get('user_id'):
            return redirect(url_for('views.home'))
        return redirect(url_for('views.sprzet_list'))

    # Kontekst powrotu do listy (magazyn/półka/filtry) – querystring z /sprzety
    return_query = (request.args.get('return') or request.form.get('return') or '').strip()

    if request.method == 'POST':
        if not session.get('user_id'):
            flash('Musisz być zalogowany, aby dodać usterkę.', 'warning')
            return redirect(url_for('auth.login'))

        opis = request.form.get('opis_usterki')

        if not opis:
            flash('Opis usterki nie może być pusty!', 'warning')
        else:
            try:
                db = get_firestore_client()
                doc_ref = db.collection('usterki').document()
                urls, err = process_uploads(request.files.getlist('zdjecia_usterki'), 'usterki', doc_ref.id)
                if err:
                    flash(err, 'warning')
                else:
                    data = {
                        'sprzet_id': sprzet_id,
                        'opis': opis,
                        'zgloszono_przez': session.get('user_name', 'Anonim'),
                        'user_id': session.get('user_id'),
                        'data_zgloszenia': _warsaw_now(),
                        'status': 'oczekuje',
                        'zdjecia': urls
                    }
                    doc_ref.set(data)
                    add_log(session.get('user_id'), 'add', 'usterka', doc_ref.id, data)
                    # Automatyczne osiągnięcia – pierwszy raport / 5 raportów
                    try:
                        from .achievements_service import maybe_award_on_report_created
                        maybe_award_on_report_created(session.get('user_id'))
                    except Exception as _ach_err:
                        current_app.logger.warning(f"Achievements check (report_created) failed: {_ach_err}")
                    flash(f'Usterka dla {sprzet_id} została zgłoszona!', 'success')
            except Exception as e:
                flash(f'Błąd: {e}', 'danger')
            return redirect(url_for('views.sprzet_card', sprzet_id=sprzet_id) + (f'?return={return_query}' if return_query else ''))

    # Priorytet dla zdjęć zapisanych w bazie danych, fallback do listowania GCS
    zdjecia_z_bazy = sprzet_item.get('zdjecia')
    # Używamy jawnego sprawdzenia is not None, aby [] (pusta lista) nie wyzwalało fallbacku
    if zdjecia_z_bazy is not None:
        sprzet_item['zdjecia_lista_url'] = refresh_urls(zdjecia_z_bazy)
    else:
        # Fallback tylko jeśli pole 'zdjecia' w ogóle nie istnieje w dokumencie
        sprzet_item['zdjecia_lista_url'] = list_equipment_photos(sprzet_id)

    # Pobieranie logów aktywności dla tego sprzętu
    from .db_firestore import get_logs_by_target
    from .db_users import get_all_users

    # Pobieramy tylko ostatnie 15 logów dla wydajności karty
    logs = get_logs_by_target(sprzet_id, limit=15)
    users = get_all_users()
    user_map = build_user_map(users)

    for log in logs:
        log['user_name'] = user_map.get(log.get('user_id'), log.get('user_id', 'Nieznany'))

    # Dodaj mapę sprzętów do sprzet_card, aby wyciągnąć magazyn_id i magazyn_display
    all_items = get_all_sprzet()
    sprzet_map = {s['id']: s for s in all_items if 'id' in s}
    if not sprzet_item.get('magazyn_display'):
        curr = sprzet_item
        visited = set()
        while curr.get('parent_id') and curr['parent_id'] not in visited:
            visited.add(curr['id'])
            parent = sprzet_map.get(curr['parent_id'])
            if not parent:
                break
            if parent.get('category') == CATEGORIES['MAGAZYN']:
                sprzet_item['magazyn_display'] = parent.get('nazwa') or parent.get('id')
                sprzet_item['magazyn_id'] = parent.get('id')
                break
            curr = parent
        if not sprzet_item.get('magazyn_display') and sprzet_item.get('lokalizacja'):
            sprzet_item['magazyn_display'] = sprzet_item['lokalizacja']

    # Aktywne wypożyczenie
    loans = get_loans_for_item(sprzet_id, order_by_timestamp=False)
    loans.sort(key=lambda loan: str(loan.get('timestamp') or ''))
    active_loan = next((l for l in loans if l.get('status') == 'active' and is_loan_current(l)), None)
    sync_data = sprzet_item.get('_loan_sync') or {}
    loan_unavailable = active_loan or (isinstance(sync_data, dict) and
                                       (sync_data.get('renamed_to') or sync_data.get('rename_in_progress')))
    usterki = get_usterki_for_sprzet(sprzet_id, order_by_date=False)
    usterki.sort(key=lambda usterka: str(usterka.get('data_zgloszenia') or ''))

    qr_env = (os.getenv('QR_URL') or '').strip()
    qr_url_base = (qr_env.rstrip('/') if qr_env else request.host_url.rstrip('/'))

    return render_template('sprzet_card.html', sprzet=sprzet_item,
                           usterki=usterki,
                           logs=logs,
                           loans=loans,
                           active_loan=active_loan,
                           loan_unavailable=loan_unavailable,
                           today=_warsaw_now().date().isoformat(),
                           qr_url_base=qr_url_base,
                           qr_assignments=get_sprzet_qr_assignments(sprzet_item['id']),
                           return_query=return_query)


@views_bp.route('/sprzet/<sprzet_id>/quick_photo', methods=['POST'])
@quartermaster_required
def quick_photo(sprzet_id):
    """Szybkie dodawanie zdjęcia aparatem z poziomu karty sprzętu."""
    sprzet = get_sprzet_item(sprzet_id)
    if not sprzet:
        flash("Nie znaleziono sprzętu", "danger")
        return redirect(url_for('views.sprzet_list'))

    return_query = (request.form.get('return') or request.args.get('return') or '').strip()

    if 'foto' in request.files:
        urls, err = process_uploads([request.files['foto']], 'sprzet', sprzet_id)
        if err:
            flash(err, 'warning')
        if urls:
            aktualne_zdjecia = sprzet.get('zdjecia', [])
            aktualne_zdjecia.extend(urls)
            update_sprzet(sprzet_id, zdjecia=aktualne_zdjecia)
            add_log(session.get('user_id'), 'edit', 'sprzet', sprzet_id, details={'action': 'quick_photo_add'})
            flash('Zdjęcie zostało dodane.', 'success')

    return redirect(url_for('views.sprzet_card', sprzet_id=sprzet_id) + (f'?return={return_query}' if return_query else ''))

@views_bp.route('/sprzet/<sprzet_id>/qrcode')
def generate_qr_code(sprzet_id):
    """Generuje kod QR dla danego sprzętu i zwraca go jako obraz PNG."""
    # Sprawdź czy sprzęt istnieje
    sprzet_item = get_sprzet_item(sprzet_id)
    if not sprzet_item:
        # Zamiast redirect (który psuje tag <img>), zwracamy 404 lub puste
        return "Sprzęt nie istnieje", 404

    # Preferuj QR_URL z .env; jeśli brak, fallback na aktualny host.
    qr_url = (os.getenv('QR_URL') or '').strip()
    if qr_url:
        base = qr_url.rstrip('/')
    else:
        # request.host_url ma trailing slash
        base = request.host_url.rstrip('/')

    # Preferuj QR_URL z .env; jeśli brak, fallback na aktualny host.
    qr_url = (os.getenv('QR_URL') or '').strip()
    if qr_url:
        base = qr_url.rstrip('/')
    else:
        # request.host_url ma trailing slash
        base = request.host_url.rstrip('/')

    # Generuj URL do strony sprzętu
    target_url = f"{base}/sprzet/{sprzet_id}"

    # Sprawdź czy jest tryb debug
    is_debug = os.getenv('FLASK_ENV') == 'development' or os.getenv('DEBUG') == 'True'
    if is_debug:
        target_url += '?dev'

    # Generuj kod QR
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=10,
        border=4,
    )
    qr.add_data(target_url)
    qr.make(fit=True)

    # Twórz obraz
    img = qr.make_image(fill_color="black", back_color="white")

    # Zapisz do BytesIO
    img_io = BytesIO()
    img.save(img_io, 'PNG')
    img_io.seek(0)

    # Zwróć plik
    return send_file(
        img_io,
        mimetype='image/png',
        as_attachment=request.args.get('download') == '1',
        download_name=f'QR_{sprzet_id}.png'
    )

@views_bp.route('/sprzet/<sprzet_id>/qr')
def sprzet_qr_page(sprzet_id):
    """Prosta strona HTML z QR dla danego sprzętu.

    To jest alternatywa dla modala na liście. Otwieramy w nowej karcie –
    dzięki temu omijamy problemy z bootstrap modal/focus/cache i łatwo diagnozować błędy.
    """
    sprzet_item = get_sprzet_item(sprzet_id)
    if not sprzet_item:
        return "Sprzęt nie istnieje", 404

    target_url = url_for('views.sprzet_card', sprzet_id=sprzet_id, _external=True)

    # Używamy istniejącego endpointu PNG (można też pobrać bezpośrednio)
    qr_png_url = url_for('views.generate_qr_code', sprzet_id=sprzet_id)

    name = sprzet_item.get('nazwa') or sprzet_item.get('typ') or sprzet_id

    # Escape values before embedding into HTML to prevent XSS
    sprzet_id_escaped = html.escape(str(sprzet_id), quote=True)
    name_escaped = html.escape(str(name), quote=True)
    qr_png_url_escaped = html.escape(qr_png_url, quote=True)
    target_url_escaped = html.escape(target_url, quote=True)

    # Minimalny HTML inline – bez dodatkowych template'ów.
    return (
        "<!doctype html>\n"
        "<html lang=\"pl\">\n"
        "<head>\n"
        "  <meta charset=\"utf-8\">\n"
        "  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        f"  <title>QR: {sprzet_id_escaped}</title>\n"
        "  <style>body{font-family:system-ui,Segoe UI,Arial,sans-serif;margin:24px;}"
        ".box{max-width:520px;margin:0 auto;text-align:center;}"
        "img{max-width:420px;width:100%;height:auto;border:1px solid #ddd;border-radius:8px;padding:12px;background:#fff;}"
        "a{display:inline-block;margin:10px 6px;}"
        ".id{font-family:ui-monospace,Consolas,monospace;}"
        "</style>\n"
        "</head>\n"
        "<body>\n"
        "  <div class=\"box\">\n"
        f"    <h2>QR: <span class=\"id\">{sprzet_id_escaped}</span></h2>\n"
        f"    <div style=\"margin-bottom:6px;color:#555\">{name_escaped}</div>\n"
        f"    <img src=\"{qr_png_url_escaped}\" alt=\"QR {sprzet_id_escaped}\">\n"
        "    <div>\n"
        f"      <a href=\"{target_url_escaped}\" target=\"_blank\" rel=\"noopener\">Otwórz kartę sprzętu</a>\n"
        f"      <a href=\"{qr_png_url_escaped}?download=1\">Pobierz PNG</a>\n"
        "    </div>\n"
        "  </div>\n"
        "</body>\n"
        "</html>\n"
    )


# =======================================================================
#                       WIDOKI USTERK
# =======================================================================

@views_bp.route('/usterki')
@pin_restricted_required
def usterki_list():
    """Panel administratora - lista wszystkich usterek."""
    from time import perf_counter
    start = perf_counter()
    
    status = request.args.get('status')
    magazyn = request.args.get('magazyn')
    sprzet_id = request.args.get('sprzet_id')
    oficjalna_ewidencja = request.args.get('oficjalna_ewidencja')
    
    # Paginacja: 50 usterek na stronę, ale tylko gdy nie ma aktywnych filtrów
    # (filtry w pamięci na obciętym zbiorze dają niekompletne wyniki)
    any_filter_active = any([status, magazyn, sprzet_id, oficjalna_ewidencja])
    page = request.args.get('page', 1, type=int)
    page = max(page, 1)
    limit_per_page = 50

    start_usterki = perf_counter()
    if any_filter_active:
        # Pobierz wszystkie usterki, aby filtry działały na pełnym zbiorze
        usterki = get_all_usterki()
        has_next = False
        page = 1
    else:
        offset = (page - 1) * limit_per_page
        usterki = get_all_usterki(limit=limit_per_page + 1, offset=offset)  # +1 aby wiedzieć czy jest następna strona
        has_next = len(usterki) > limit_per_page
        if has_next:
            usterki = usterki[:limit_per_page]  # Obetnij do limit
    after_usterki = perf_counter()
    
    start_sprzet = perf_counter()
    sprzet_items = get_all_sprzet()
    after_sprzet = perf_counter()
    
    sprzet_map = {s['id']: s for s in sprzet_items}

    start_filter = perf_counter()
    filtered_usterki = []
    for u in usterki:
        s = sprzet_map.get(u.get('sprzet_id'))
        u['nazwa_sprzetu'] = s.get('nazwa', 'N/A') if s else 'USUNIĘTY'
        u['magazyn'] = s.get('lokalizacja', 'N/A') if s else 'N/A' # Używamy lokalizacja jako magazyn
        u['oficjalna_ewidencja'] = s.get('oficjalna_ewidencja', 'Nie') if s else 'Nie'

        # Filtrowanie w pamięci (minimalnie, bo już paginujemy)
        match = True
        if status and u.get('status') != status:
            match = False
        if magazyn and u.get('magazyn') != magazyn:
            match = False
        if sprzet_id and u.get('sprzet_id') != sprzet_id:
            match = False
        if oficjalna_ewidencja and u.get('oficjalna_ewidencja') != oficjalna_ewidencja:
            match = False

        if match:
            filtered_usterki.append(u)
    after_filter = perf_counter()

    # Agregacje dla dropdownów budowane z pełnych zbiorów danych (niezależnie od paginacji).
    # Gdy filtry są aktywne, usterki już zawiera pełny zbiór – reuse bez dodatkowego zapytania.
    # Gdy paginacja aktywna (brak filtrów), potrzebujemy pełnego zbioru dla dropdownów.
    all_usterki = usterki if any_filter_active else get_all_usterki()
    # sprzet_items jest zawsze pobierany w całości – reuse zamiast ponownego zapytania.
    all_sprzet_items = sprzet_items

    statuses = sorted(list(set(u.get('status') for u in all_usterki if u.get('status'))))
    magazyny = sorted(list(set(s.get('lokalizacja') for s in all_sprzet_items if s.get('lokalizacja'))))
    ids_sprzetu = sorted(list(set(u.get('sprzet_id') for u in all_usterki if u.get('sprzet_id'))))
    ewidencje = sorted(list(set(u.get('oficjalna_ewidencja') for u in all_usterki if u.get('oficjalna_ewidencja'))))
    
    after_aggregates = perf_counter()
    
    current_app.logger.info(
        "usterki_list timings: firestore_usterki=%.3fs firestore_sprzet=%.3fs "
        "filter_map=%.3fs aggregates=%.3fs total=%.3fs count_usterki=%s count_sprzet=%s result=%s page=%s has_next=%s",
        after_usterki - start_usterki,
        after_sprzet - start_sprzet,
        after_filter - start_filter,
        after_aggregates - after_filter,
        after_aggregates - start,
        len(usterki),
        len(sprzet_items),
        len(filtered_usterki),
        page,
        has_next,
    )

    return render_template('usterki_list.html',
                           usterki=filtered_usterki,
                           statuses=statuses,
                           magazyny=magazyny,
                           ids_sprzetu=ids_sprzetu,
                           ewidencje=ewidencje,
                           selected_filters=request.args,
                           current_page=page,
                           has_next_page=has_next,
                           has_prev_page=page > 1)

@views_bp.route('/usterka/<usterka_id>')
@login_required
def usterka_card(usterka_id):
    """Widok karty usterki (publiczny dostęp do szczegółów)."""
    usterka = get_usterka_item(usterka_id)
    if not usterka:
        flash('Nie znaleziono usterki.', 'danger')
        return redirect(url_for('views.usterki_list'))

    # Używamy pola 'zdjecia' zapisanego w dokumencie (odświeżamy linki).
    # Jeśli usterka została zgłoszona starą metodą, może być konieczne listowanie z GCS
    # (choć usterki zawsze miały URL-e w dokumencie, warto mieć fallback)
    photos = refresh_urls(usterka.get('zdjecia') or [])

    # Jeśli lista zdjęć jest pusta, spróbujmy poszukać ich w GCS (fallback)
    if not photos:
        from .gcs_utils import list_files
        photos = list_files(f"usterki/{usterka_id}/")

    usterka['zdjecia_lista_url'] = photos

    # Pobieranie logów aktywności dla tej usterki
    from .db_firestore import get_logs_by_target
    from .db_users import get_all_users
    
    # Pobieramy tylko ostatnie 15 logów dla wydajności profilu
    logs = get_logs_by_target(usterka_id, limit=15)
    users = get_all_users()
    user_map = build_user_map(users)
    
    for log in logs:
        log['user_name'] = user_map.get(log.get('user_id'), log.get('user_id', 'Nieznany'))

    return render_template('usterka_card.html', usterka=usterka, logs=logs)

@views_bp.route('/usterka/edit/<usterka_id>', methods=['GET', 'POST'])
@login_required
def usterka_edit(usterka_id):
    """Widok edycji usterki."""
    usterka = get_usterka_item(usterka_id)
    if not usterka:
        flash('Nie znaleziono usterki.', 'danger')
        return redirect(url_for('views.usterki_list'))

    # Uprawnienia: Kwatermistrz może wszystko, Reporter tylko swoje
    is_quartermaster = session.get('user_role') in ['quartermaster', 'admin']
    is_owner = usterka.get('user_id') == session.get('user_id')
    
    if not is_quartermaster and not is_owner:
        flash('Nie masz uprawnień do edycji tej usterki.', 'danger')
        return redirect(url_for('views.usterka_card', usterka_id=usterka_id))

    if request.method == 'POST':
        # Obsługa nowych zdjęć
        urls, err = process_uploads(request.files.getlist('nowe_zdjecia'), 'usterki', usterka_id)
        if err:
            flash(err, 'warning')

        # Obsługa usuwania zdjęć - porównujemy blob_name zamiast pełnych URL
        from .gcs_utils import extract_blob_name, list_equipment_photos, delete_blob_from_gcs
        zdjecia_do_usuniecia = request.form.getlist('usun_zdjecia')
        blob_names_do_usuniecia = []
        for url in zdjecia_do_usuniecia:
            bn = extract_blob_name(url)
            if bn:
                blob_names_do_usuniecia.append(bn)
                delete_blob_from_gcs(bn)

        aktualne_zdjecia = usterka.get('zdjecia', [])
        nowa_lista_zdjec = [
            z for z in aktualne_zdjecia
            if extract_blob_name(z) not in blob_names_do_usuniecia
        ]
        if urls:
            nowa_lista_zdjec.extend(urls)

        data = {
            'opis': request.form.get('opis'),
            'zdjecia': nowa_lista_zdjec
        }
        
        # Tylko kwatermistrz może zmieniać status i dodawać uwagi admina
        if is_quartermaster:
            status = request.form.get('status')
            if status in ['oczekuje', 'w trakcie', 'naprawiona', 'odrzucona']:
                data['status'] = status
            data['uwagi_admina'] = request.form.get('uwagi_admina')

        # Przygotuj dane przed zapisem do loga
        before_data = {k: v for k, v in usterka.items() if k not in ['id', 'zdjecia_lista_url']}

        update_usterka(usterka_id, **data)
        add_log(session.get('user_id'), 'edit', 'usterka', usterka_id, before=before_data, after=data)

        # Automatyczne osiągnięcia – pomoc w rozwiązaniu cudzej usterki
        try:
            if is_quartermaster:
                new_status = data.get('status')
                old_status = before_data.get('status')
                actor_uid = session.get('user_id')
                owner_uid = usterka.get('user_id')
                if new_status == 'naprawiona' and old_status != 'naprawiona' and owner_uid and owner_uid != actor_uid:
                    from .achievements_service import maybe_award_on_help_resolve
                    maybe_award_on_help_resolve(actor_uid, usterka)
        except Exception as _ach_err:
            current_app.logger.warning(f"Achievements check (help_resolve) failed: {_ach_err}")
        flash(f'Usterka {usterka_id} zaktualizowana.', 'success')
        return redirect(url_for('views.usterka_card', usterka_id=usterka_id))

    usterka['zdjecia_lista_url'] = refresh_urls(usterka.get('zdjecia', []))
    return render_template('usterka_edit.html', usterka=usterka)

@views_bp.route('/usterka/delete/<usterka_id>', methods=['POST'])
@admin_required
def usterka_delete(usterka_id):
    """Usuwanie usterki (tylko dla admina)."""
    delete_item(COLLECTION_USTERKI, usterka_id)
    add_log(session.get('user_id'), 'delete', 'usterka', usterka_id)
    flash(f'Usterka {usterka_id} została usunięta.', 'success')
    return redirect(url_for('views.usterki_list'))


@views_bp.route('/usterki/bulk-edit', methods=['POST'])
@quartermaster_required
def usterki_bulk_edit():
    """Masowa edycja statusów usterek."""
    token = request.form.get('_csrf_token')
    if not token or token != session.get('_csrf_token'):
        flash('Błąd weryfikacji CSRF.', 'danger')
        return redirect(url_for('views.usterki_list'))

    usterka_ids = request.form.getlist('usterka_ids')
    new_status = request.form.get('status')

    if not usterka_ids:
        flash('Nie wybrano żadnych usterek.', 'warning')
        return redirect(url_for('views.usterki_list'))
    
    if not new_status or new_status not in ['oczekuje', 'w trakcie', 'naprawiona', 'odrzucona']:
        flash('Nieprawidłowy status.', 'warning')
        return redirect(url_for('views.usterki_list'))

    count = 0
    for uid in usterka_ids:
        usterka = get_usterka_item(uid)
        if usterka:
            before_data = {k: v for k, v in usterka.items() if k not in ['id', 'zdjecia_lista_url']}
            update_usterka(uid, status=new_status)
            after_data = dict(before_data)
            after_data['status'] = new_status
            add_log(session.get('user_id'), 'bulk_edit', 'usterka', uid, before=before_data, after=after_data)
            count += 1
    
    flash(f'Pomyślnie zaktualizowano {count} usterek.', 'success')
    return redirect(url_for('views.usterki_list'))


@views_bp.route('/sprzet/bulk-delete', methods=['POST'])
@quartermaster_required
def sprzet_bulk_delete():
    """Masowe usuwanie sprzętu (QUARTERMASTER/ADMIN)."""
    token = request.form.get('_csrf_token')
    if not token or token != session.get('_csrf_token'):
        flash('Błąd weryfikacji CSRF.', 'danger')
        return redirect(url_for('views.sprzet_list'))

    sprzet_ids = request.form.getlist('sprzet_ids')
    if not sprzet_ids:
        flash('Nie wybrano żadnych elementów.', 'warning')
        return redirect(url_for('views.sprzet_list'))

    count = 0
    errors = 0
    error_details = []

    for sid in sprzet_ids:
        try:
            delete_item(COLLECTION_SPRZET, sid)
            add_log(session.get('user_id'), 'delete', 'sprzet', sid)
            count += 1
        except Exception as e:
            errors += 1
            error_msg = f"{sid}: {str(e)}"
            error_details.append(error_msg)
            current_app.logger.error(f"Bulk delete error: {error_msg}", exc_info=True)

    if count:
        flash(f'Pomyślnie usunięto {count} elementów.', 'success')
    
    if errors:
        if errors <= MAX_DISPLAYED_ERRORS:
            flash(f'Wystąpiły błędy przy usuwaniu {errors} pozycji:', 'danger')
        else:
            flash(f'Wystąpiły błędy przy usuwaniu {errors} pozycji. Pierwsze {MAX_DISPLAYED_ERRORS} błędów:', 'danger')
        
        for error_detail in error_details[:MAX_DISPLAYED_ERRORS]:
            flash(error_detail, 'danger')

    return_query = (request.form.get('return_query') or '').strip()
    return redirect(url_for('views.sprzet_list') + (f'?{return_query}' if return_query else ''))

# =======================================================================
#                       WIDOKI WYPOŻYCZEŃ
# =======================================================================

@views_bp.route('/loans')
@quartermaster_required
def loans_list():
    show_history = request.args.get('history', '0') == '1'
    show_request_history = request.args.get('request_history') == '1'
    active_tab = 'requests' if request.args.get('tab') == 'requests' else 'loans'
    request_id = request.args.get('request_id')
    if request_id:
        active_tab = 'requests'
        target_request = get_loan_request(request_id)
        if target_request and target_request.get('status') != 'pending':
            show_request_history = True
    loan_conflict = None
    conflict_type = request.args.get('request_conflict_type')
    conflict_id = request.args.get('request_conflict_id')
    if conflict_type == 'loan' and conflict_id:
        loan_conflict = get_item(COLLECTION_WYPOZYCZENIA, conflict_id)
    elif conflict_type == 'request' and conflict_id:
        loan_conflict = get_loan_request(conflict_id)
    if show_history:
        loans = get_all_items(COLLECTION_WYPOZYCZENIA)
        loans.sort(key=lambda loan: str(loan.get('timestamp') or ''), reverse=True)
    else:
        loans = get_active_loans()

    # Dodajemy informacje o sprzęcie do każdego wypożyczenia
    for loan in loans:
        loan['item'] = get_sprzet_item(loan.get('item_id'))
    loan_requests = get_loan_requests(None if show_request_history else 'pending')
    if (
        loan_conflict
        and loan_conflict.get('record_type') == 'request'
        and all(record.get('id') != loan_conflict.get('id') for record in loan_requests)
    ):
        loan_requests.append(loan_conflict)

    def prepare_conflict(conflict):
        conflict = dict(conflict)
        conflict['id'] = conflict.get('id') or conflict_id
        conflict['record_type'] = conflict.get('record_type') or conflict_type
        conflict_item = get_sprzet_item(conflict.get('item_id')) or {}
        conflict['item_label'] = (
            conflict_item.get('nazwa') or conflict_item.get('typ') or conflict.get('item_id')
        )
        if conflict['record_type'] == 'loan':
            conflict['record_url'] = url_for(
                'views.loans_list',
                _anchor=f"loan-{conflict['id']}",
            )
        else:
            conflict['record_url'] = url_for(
                'views.loans_list',
                tab='requests',
                request_id=conflict['id'],
                _anchor=f"request-{conflict['id']}",
            )
        return conflict

    if loan_conflict:
        loan_conflict = prepare_conflict(loan_conflict)
    if loan_requests:
        active_loans = [loan for loan in loans if loan.get('status') == 'active']
        approved_requests = get_loan_requests('approved')
        for loan_request in loan_requests:
            if loan_request.get('status') != 'pending':
                continue
            conflict = find_loan_request_conflict(
                loan_request,
                active_loans,
                approved_requests,
            )
            if loan_conflict and loan_request.get('id') == request_id:
                conflict = loan_conflict
            if conflict:
                loan_request['conflict'] = prepare_conflict(conflict)
    for loan_request in loan_requests:
        item = get_sprzet_item(loan_request.get('item_id'))
        if item:
            photos = item.get('zdjecia')
            item['zdjecia_lista_url'] = (
                refresh_urls(photos) if photos is not None else list_equipment_photos(loan_request.get('item_id'))
            )
        loan_request['item'] = item
    return render_template(
        'loans_list.html',
        loans=loans,
        show_history=show_history,
        loan_requests=loan_requests,
        show_request_history=show_request_history,
        active_tab=active_tab,
        highlighted_request_id=request_id,
        loan_conflict=loan_conflict,
        today=_warsaw_now().date().isoformat(),
    )

@views_bp.route('/loan/add/<item_id>', methods=['GET', 'POST'])
@quartermaster_required
def loan_add(item_id):
    try:
        item = get_sprzet_item(item_id)
    except Exception:
        current_app.logger.exception('Nie udało się odczytać sprzętu przed wypożyczeniem.')
        flash('Nie udało się sprawdzić dostępności sprzętu. Spróbuj ponownie.', 'danger')
        return redirect(url_for('views.sprzet_list'))
    if not item:
        flash('Nie znaleziono przedmiotu.', 'danger')
        return redirect(url_for('views.sprzet_list'))
    
    if item.get('category') == 'magazyn':
        flash('Nie można wypożyczyć magazynu.', 'danger')
        return redirect(url_for('views.sprzet_card', sprzet_id=item_id))
    
    if request.method == 'POST':
        data = {
            'item_id': item_id,
            'od_kiedy': request.form.get('od_kiedy'),
            'do_kiedy': request.form.get('do_kiedy'),
            'przez_kogo': request.form.get('przez_kogo'),
            'kontakt': request.form.get('kontakt'),
            'uwagi': request.form.get('uwagi'),
            'added_by': session.get('user_id')
        }
        try:
            add_loan(data)
        except LoanAlreadyActive:
            flash('Ten sprzęt jest już wypożyczony.', 'warning')
            return redirect(url_for('views.sprzet_card', sprzet_id=item_id))
        except LoanItemUnavailable as e:
            flash(str(e), 'warning')
            return redirect(url_for('views.sprzet_card', sprzet_id=item_id))
        except Exception:
            current_app.logger.exception('Nie udało się zapisać wypożyczenia.')
            flash('Nie udało się zapisać wypożyczenia. Spróbuj ponownie.', 'danger')
            return redirect(url_for('views.sprzet_card', sprzet_id=item_id))
        try:
            add_log(session.get('user_id'), 'loan', 'sprzet', item_id, after=data)
        except Exception:
            current_app.logger.exception('Nie udało się zapisać logu wypożyczenia.')
            flash('Wypożyczenie zapisano, ale nie udało się zapisać logu.', 'warning')
        # Automatyczne osiągnięcia – przypisz po e‑mailu w polu 'kontakt'
        try:
            from .achievements_service import maybe_award_on_loan_created
            maybe_award_on_loan_created(data.get('kontakt'))
        except Exception as _ach_err:
            current_app.logger.warning(f"Achievements check (loan_created) failed: {_ach_err}")
        flash(f'Wypożyczono {item_id}.', 'success')
        return redirect(url_for('views.loans_list'))
    
    sync_data = item.get('_loan_sync') or {}
    if isinstance(sync_data, dict) and (sync_data.get('renamed_to') or sync_data.get('rename_in_progress')):
        flash('Identyfikator sprzętu jest zmieniany; wypożyczenie jest niedostępne.', 'warning')
        return redirect(url_for('views.sprzet_card', sprzet_id=item_id))
    from .db_users import get_all_users
    users = get_all_users()
    user_names = sorted(list(set(build_user_map(users).values())))
    
    # Budujemy mapę użytkowników do auto-uzupełniania kontaktu
    user_contact_map = {}
    for user in users:
        display_name = (f"{user.get('first_name', '')} {user.get('last_name', '')}").strip() or user.get('email', user['id'])
        user_contact_map[display_name] = user.get('email', '')
    
    return render_template('loan_edit.html', 
                           item=item, 
                           user_names=user_names, 
                           user_contact_map=user_contact_map,
                           default_loan_start=_warsaw_now().date().isoformat())


@views_bp.route('/loan/request/<item_id>', methods=['GET', 'POST'])
@full_login_required
def loan_request_add(item_id):
    if session.get('user_role') != 'reporter':
        flash('Prośby o wypożyczenie mogą składać reporterzy.', 'warning')
        return redirect(url_for('views.sprzet_card', sprzet_id=item_id))

    item = get_sprzet_item(item_id)
    if not item:
        flash('Nie znaleziono przedmiotu.', 'danger')
        return redirect(url_for('views.sprzet_list'))
    if item.get('category') == CATEGORIES['MAGAZYN']:
        flash('Nie można wypożyczyć magazynu.', 'danger')
        return redirect(url_for('views.sprzet_card', sprzet_id=item_id))

    from .db_users import get_user_by_uid
    user = get_user_by_uid(session['user_id']) or {}
    requester_name = (f"{user.get('first_name', '')} {user.get('last_name', '')}").strip()
    requester_name = requester_name or user.get('email') or session.get('user_name', 'Reporter')
    requester_email = str(user.get('email') or '').strip()

    if request.method == 'POST':
        token = request.form.get('_csrf_token')
        if not token or token != session.get('_csrf_token'):
            flash('Błąd weryfikacji CSRF. Odśwież stronę i spróbuj ponownie.', 'danger')
            return redirect(url_for('views.loan_request_add', item_id=item_id))
        if not requester_email:
            flash('Na twoim koncie brakuje adresu e-mail. Uzupełnij dane konta przed wysłaniem prośby.', 'danger')
            return redirect(url_for('views.loan_request_add', item_id=item_id))

        form_data = {
            'od_kiedy': (request.form.get('od_kiedy') or '').strip(),
            'do_kiedy': (request.form.get('do_kiedy') or '').strip(),
            'uwagi': (request.form.get('uwagi') or '').strip(),
        }
        try:
            _validate_loan_range(
                form_data['od_kiedy'],
                form_data['do_kiedy'],
                end_required=True,
            )
        except LoanItemUnavailable as exc:
            return render_template(
                'loan_request_edit.html',
                item=item,
                requester_name=requester_name,
                requester_email=requester_email,
                form_data=form_data,
                date_error=str(exc),
            )

        payload = {
            'item_id': item_id,
            'requester_id': session['user_id'],
            'requester_name': requester_name,
            'requester_email': requester_email,
            'przez_kogo': requester_name,
            'kontakt': requester_email,
            **form_data,
        }
        try:
            request_id = submit_loan_request(payload)
        except LoanItemUnavailable as exc:
            flash(str(exc), 'warning')
            return redirect(url_for('views.loan_request_add', item_id=item_id))
        except Exception:
            current_app.logger.exception('Nie udało się zapisać prośby o wypożyczenie.')
            flash('Nie udało się wysłać prośby. Spróbuj ponownie.', 'danger')
            return redirect(url_for('views.loan_request_add', item_id=item_id))

        payload['id'] = request_id
        try:
            from .loan_notifications import notify_new_loan_request
            notify_new_loan_request(payload, item)
        except Exception:
            current_app.logger.exception('Nie udało się wysłać powiadomienia o nowej prośbie.')
            flash('Prośba została zapisana, ale nie udało się wysłać powiadomienia e-mail.', 'warning')
        else:
            flash('Prośba o wypożyczenie została wysłana do rozpatrzenia.', 'success')
        return redirect(url_for('views.sprzet_card', sprzet_id=item_id))

    return render_template(
        'loan_request_edit.html',
        item=item,
        requester_name=requester_name,
        requester_email=requester_email,
        form_data={},
        date_error=None,
    )


@views_bp.route('/loan-requests')
@quartermaster_required
def loan_requests_list():
    return redirect(url_for(
        'views.loans_list',
        tab='requests',
        request_history='1' if request.args.get('history') == '1' else None,
    ))


@views_bp.route('/loan-requests/<request_id>/review', methods=['POST'])
@quartermaster_required
def loan_request_review(request_id):
    token = request.form.get('_csrf_token')
    if not token or token != session.get('_csrf_token'):
        flash('Błąd weryfikacji CSRF.', 'danger')
        return redirect(url_for('views.loans_list', tab='requests'))

    decision = (request.form.get('decision') or '').strip()
    rationale = (request.form.get('rationale') or '').strip()
    try:
        loan_request = review_loan_request(
            request_id,
            decision,
            session.get('user_id'),
            rationale,
        )
    except LoanRequestConflict as exc:
        conflict = exc.conflicting_record
        if conflict.get('record_type') and conflict.get('id'):
            return redirect(url_for(
                'views.loans_list',
                tab='requests',
                request_id=request_id,
                request_conflict_type=conflict['record_type'],
                request_conflict_id=conflict['id'],
                _anchor=f'request-{request_id}',
            ))
        flash(f'Nie można zaakceptować prośby: {exc}', 'warning')
        return redirect(url_for('views.loans_list', tab='requests', _anchor=f'request-{request_id}'))
    except LoanItemUnavailable as exc:
        flash(f'Nie można zaakceptować prośby: {exc}', 'warning')
        return redirect(url_for('views.loans_list', tab='requests', _anchor=f'request-{request_id}'))
    except LoanRequestAlreadyReviewed as exc:
        try:
            mark_loan_request_notifications_read(request_id, session.get('user_id'))
        except Exception:
            current_app.logger.exception('Nie udało się oznaczyć powiadomienia o już rozpatrzonej prośbie jako przeczytanego.')
            flash('Prośba jest już rozpatrzona, ale nie udało się zaktualizować powiadomienia.', 'warning')
        flash(str(exc), 'warning')
        return redirect(url_for('views.loans_list', tab='requests'))
    except LoanRequestNotFound as exc:
        flash(str(exc), 'warning')
        return redirect(url_for('views.loans_list', tab='requests'))
    except Exception:
        current_app.logger.exception('Nie udało się rozpatrzyć prośby o wypożyczenie.')
        flash('Nie udało się zapisać decyzji. Spróbuj ponownie.', 'danger')
        return redirect(url_for('views.loans_list', tab='requests', _anchor=f'request-{request_id}'))

    try:
        mark_loan_request_notifications_read(request_id)
    except Exception:
        current_app.logger.exception('Nie udało się oznaczyć powiadomień o rozpatrzonej prośbie jako przeczytanych.')
        flash('Prośbę rozpatrzono, ale nie udało się zaktualizować powiązanych powiadomień.', 'warning')

    item = get_sprzet_item(loan_request.get('item_id')) or {'id': loan_request.get('item_id')}
    try:
        from .loan_notifications import notify_loan_request_decision
        notify_loan_request_decision(loan_request, item)
    except Exception:
        current_app.logger.exception('Nie udało się wysłać powiadomienia o werdykcie.')
        flash('Decyzję zapisano, ale nie udało się wysłać powiadomienia e-mail.', 'warning')
    else:
        flash('Zapisano decyzję o prośbie.', 'success')
    return redirect(url_for('views.loans_list', tab='requests'))


@views_bp.route('/notifications')
@full_login_required
def notifications_list():
    notifications = get_notifications(session.get('user_id'), limit=100)
    for notification in notifications:
        notification['link'] = _notification_target(notification)
    return render_template(
        'notifications.html',
        notifications=notifications,
        has_unread_notifications=any(not notification.get('read') for notification in notifications),
    )


def _notification_target(notification):
    notification_type = notification.get('type')
    request_id = notification.get('request_id')
    if notification_type == 'loan_request' and request_id:
        return url_for(
            'views.loans_list',
            tab='requests',
            request_id=request_id,
            _anchor=f'request-{request_id}',
        )
    if notification_type == 'loan_request_decision' and request_id:
        item_id = notification.get('item_id')
        if not item_id:
            loan_request = get_loan_request(request_id)
            item_id = (loan_request or {}).get('item_id')
        if item_id:
            return url_for('views.sprzet_card', sprzet_id=item_id)
    return notification.get('link') or url_for('views.notifications_list')


@views_bp.route('/notifications/recent')
@full_login_required
def notifications_recent():
    notifications = get_notifications(session.get('user_id'), limit=20)
    return jsonify({
        'notifications': [{
            'id': notification.get('id'),
            'title': notification.get('title', 'Powiadomienie'),
            'message': notification.get('message', ''),
            'link': _notification_target(notification),
            'created_at': str(notification.get('created_at') or ''),
            'read': bool(notification.get('read')),
        } for notification in notifications],
    })


@views_bp.route('/notifications/read-all', methods=['POST'])
@full_login_required
def notifications_mark_all_read():
    token = request.form.get('_csrf_token')
    if not token or token != session.get('_csrf_token'):
        return jsonify({'ok': False, 'error': 'csrf'}), 400
    updated = mark_all_notifications_read(session.get('user_id'))
    return jsonify({'ok': True, 'updated': updated})


@views_bp.route('/notifications/poll')
@full_login_required
def notifications_poll():
    notifications = get_notifications(session.get('user_id'), unread_only=True, limit=20)
    return jsonify({
        'notifications': [{
            'id': notification.get('id'),
            'title': notification.get('title', 'Powiadomienie'),
            'message': notification.get('message', ''),
            'link': _notification_target(notification),
            'created_at': str(notification.get('created_at') or ''),
        } for notification in notifications],
    })


@views_bp.route('/notifications/<notification_id>/read', methods=['POST'])
@full_login_required
def notification_mark_read(notification_id):
    token = request.form.get('_csrf_token')
    if not token or token != session.get('_csrf_token'):
        return jsonify({'ok': False, 'error': 'csrf'}), 400
    if not mark_notification_read(notification_id, session.get('user_id')):
        return jsonify({'ok': False, 'error': 'not_found'}), 404
    return jsonify({'ok': True})


@views_bp.route('/loan/return/<loan_id>', methods=['POST'])
@quartermaster_required
def loan_return(loan_id):
    loan = get_item(COLLECTION_WYPOZYCZENIA, loan_id)
    if not loan:
        flash('Nie znaleziono wypożyczenia.', 'danger')
        return redirect(url_for('views.loans_list'))
    if loan.get('status') == 'active' and is_loan_scheduled(loan):
        flash('Nie można zwrócić wypożyczenia przed datą jego rozpoczęcia.', 'warning')
        return redirect(url_for('views.loans_list'))

    # Sprawdzamy czy użytkownik nie zwraca własnego wypożyczenia
    current_user_id = session.get('user_id')
    from .db_users import get_user_by_uid
    current_user = get_user_by_uid(current_user_id)
    
    if current_user:
        # Budujemy nazwę aktualnego użytkownika do porównania
        first_name = current_user.get('first_name', '')
        last_name = current_user.get('last_name', '')
        email = current_user.get('email', '')
        full_name = (f"{first_name} {last_name}").strip() or email

        przez_kogo = loan.get('przez_kogo', '')
        
        if (full_name and przez_kogo == full_name) or (email and przez_kogo == email):
            flash('Osoba która wypożyczała nie może sama sobie zwrócić wypożyczenia.', 'danger')
            return redirect(url_for('views.loans_list'))

    try:
        returned = mark_loan_returned(loan_id)
    except Exception:
        current_app.logger.exception('Nie udało się zapisać zwrotu wypożyczenia.')
        flash('Nie udało się zapisać zwrotu. Spróbuj ponownie.', 'danger')
        return redirect(url_for('views.loans_list'))
    if not returned:
        flash('Wypożyczenie zostało już zwrócone lub nie istnieje.', 'warning')
        return redirect(url_for('views.loans_list'))
    # Automatyczne osiągnięcia – szybki zwrot (dla wypożyczającego)
    try:
        from .achievements_service import maybe_award_on_loan_return
        maybe_award_on_loan_return(loan)
    except Exception as _ach_err:
        current_app.logger.warning(f"Achievements check (loan_return) failed: {_ach_err}")
    flash('Przedmiot został zwrócony.', 'success')
    return redirect(url_for('views.loans_list'))


@views_bp.route('/loan/cancel/<loan_id>', methods=['POST'])
@quartermaster_required
def loan_cancel(loan_id):
    loan = get_item(COLLECTION_WYPOZYCZENIA, loan_id)
    if not loan:
        flash('Nie znaleziono wypożyczenia.', 'danger')
        return redirect(url_for('views.loans_list'))
    if loan.get('status') != 'active' or not is_loan_scheduled(loan):
        flash('Można anulować tylko zaplanowane wypożyczenie, które jeszcze się nie rozpoczęło.', 'warning')
        return redirect(url_for('views.loans_list'))

    cancelled_by = session.get('user_id')
    try:
        cancelled = cancel_scheduled_loan(loan_id, cancelled_by)
    except Exception:
        current_app.logger.exception('Nie udało się anulować zaplanowanego wypożyczenia.')
        flash('Nie udało się anulować wypożyczenia. Spróbuj ponownie.', 'danger')
        return redirect(url_for('views.loans_list'))
    if not cancelled:
        flash('Wypożyczenie nie jest już zaplanowane i nie można go anulować.', 'warning')
        return redirect(url_for('views.loans_list'))

    after_data = dict(loan)
    after_data.update({
        'status': 'cancelled',
        'cancelled_by': cancelled_by,
        'cancelled_at': _warsaw_now(),
    })
    try:
        add_log(cancelled_by, 'loan_cancelled', 'wypozyczenie', loan_id, before=loan, after=after_data)
    except Exception:
        current_app.logger.exception('Wypożyczenie anulowano, ale nie udało się zapisać tego w logach.')
        flash('Zaplanowane wypożyczenie anulowano, ale nie udało się zapisać tej akcji w logach.', 'warning')
        return redirect(url_for('views.loans_list'))

    flash('Zaplanowane wypożyczenie zostało anulowane.', 'success')
    return redirect(url_for('views.loans_list'))


@views_bp.route('/logs')
@quartermaster_required
def logs_list():
    """Wyświetla listę wszystkich logów (QUARTERMASTER/ADMIN)."""
    from time import perf_counter
    from .db_firestore import get_all_logs, get_logs_count, get_logs_by_user, get_logs_by_target
    from .db_users import get_all_users

    start = perf_counter()
    
    page = request.args.get('page', 1, type=int)
    per_page = 50
    offset = (page - 1) * per_page
    
    user_id_filter = request.args.get('user_id')
    target_id_filter = request.args.get('target_id')

    start_logs = perf_counter()
    if user_id_filter:
        logs = get_logs_by_user(user_id_filter, limit=per_page, offset=offset)
        total_logs = get_logs_count(user_id=user_id_filter)
    elif target_id_filter:
        logs = get_logs_by_target(target_id_filter, limit=per_page, offset=offset)
        total_logs = get_logs_count(target_id=target_id_filter)
    else:
        logs = get_all_logs(limit=per_page, offset=offset)
        total_logs = get_logs_count()
    after_logs = perf_counter()

    start_users = perf_counter()
    users = get_all_users()
    user_map = build_user_map(users)
    after_users = perf_counter()

    for log in logs:
        log['user_name'] = user_map.get(log.get('user_id'), log.get('user_id', 'Nieznany'))

    total_pages = (total_logs + per_page - 1) // per_page
    
    end = perf_counter()
    
    current_app.logger.info(
        "logs_list timings: firestore=%.3fs users=%.3fs total=%.3fs page=%s count=%s total_logs=%s",
        after_logs - start_logs,
        after_users - start_users,
        end - start,
        page,
        len(logs),
        total_logs,
    )

    return render_template('logs.html', 
                           logs=logs, 
                           page=page, 
                           total_pages=total_pages,
                           total_logs=total_logs,
                           user_id_filter=user_id_filter,
                           target_id_filter=target_id_filter)

@views_bp.route('/user/<user_id>')
@login_required
def user_profile(user_id):
    """Wyświetla profil użytkownika."""
    from .db_users import get_user_by_uid
    from .db_firestore import get_logs_by_user
    from .achievements_service import get_achievements_defs_map, get_user_achievements_progress, maybe_award_all_for_user

    user = get_user_by_uid(user_id)
    if not user:
        flash('Nie znaleziono użytkownika.', 'danger')
        return redirect(url_for('views.sprzet_list'))

    # Pobieramy tylko ostatnie 15 logów dla wydajności profilu
    logs = get_logs_by_user(user_id, limit=15)

    # Ustawiamy czytelną nazwę użytkownika dla logów
    user_name = f"{user.get('first_name', '')} {user.get('last_name', '')}".strip() or user.get('email', user_id)
    for log in logs:
        log['user_name'] = user_name

    # Progres osiągnięć
    feats = (user or {}).get('features') or {}
    achievements_progress = []
    if feats.get('achievements_enabled'):
        try:
            # Leniwa retro‑ewaluacja: jeśli spełnione progi, przyznaj brakujące odznaki
            maybe_award_all_for_user(user_id)
            achievements_progress = get_user_achievements_progress(user_id)
        except Exception:
            achievements_progress = []

    return render_template(
        'user_profile.html',
        user_info=user,
        logs=logs,
        achievements_defs=get_achievements_defs_map(),
        achievements_progress=achievements_progress,
    )

@views_bp.route('/sprzet/zestawienie')
@pin_restricted_required
def sprzet_zestawienie():
    """Widok zestawienia elementów (porównanie zasobów)."""
    from time import perf_counter
    start = perf_counter()
    
    # Parametry dynamiczne
    cat_a = request.args.get('cat_a')
    cat_b = request.args.get('cat_b')
    magazyn_id = request.args.get('magazyn_id')

    # Predefiniowane presety (kompatybilność wsteczna)
    preset = request.args.get('preset')
    if preset == 'namioty_zelastwo':
        cat_a = CATEGORIES['NAMIOT']
        cat_b = CATEGORIES['ZELASTWO']
    elif preset == 'kanadyjki':
        cat_a = CATEGORIES['KANADYJKI']
        cat_b = CATEGORIES['KANADYJKI']

    start_firestore = perf_counter()
    items = get_all_sprzet()
    after_firestore = perf_counter()

    # Filtrowanie po magazynie (opcjonalne)
    if magazyn_id:
        # Znajdź wszystkie dzieci tego magazynu (rekurencyjnie lub tylko bezpośrednie?)
        # W tej aplikacji struktura jest zazwyczaj: Magazyn -> Polka/Skrzynia -> Przedmiot
        # lub Magazyn -> Przedmiot.
        # Pobierzmy wszystkie przedmioty i przefiltrujmy po parent_id lub lokalizacji.
        magazyn_children_ids = {magazyn_id}
        # Dodajmy półki które są w tym magazynie
        for i in items:
            if i.get('parent_id') == magazyn_id:
                magazyn_children_ids.add(i.get('id'))

        items = [i for i in items if i.get('id') == magazyn_id or i.get('parent_id') in magazyn_children_ids]

    summary = {}

    if cat_a and cat_b:
        group_a = [i for i in items if i.get('category') == cat_a]
        group_b = [i for i in items if i.get('category') == cat_b]

        # Specyficzna logika dla kanadyjek
        if preset == 'kanadyjki' or (cat_a == CATEGORIES['KANADYJKI'] and cat_b == CATEGORIES['KANADYJKI']):
            kanadyjki = [i for i in group_a if 'zestaw naprawczy' not in (i.get('nazwa') or '').lower()]
            naprawcze = [i for i in group_b if 'zestaw naprawczy' in (i.get('nazwa') or '').lower()]

            k_count = len(kanadyjki)
            n_count = sum(int(i.get('ilosc', 0)) for i in naprawcze if str(i.get('ilosc', '')).isdigit())

            summary = {
                'title': 'Zestawienie: Kanadyjki vs Zestawy Naprawcze',
                'rows': [{
                    'label': 'Kanadyjki',
                    'demand': k_count,
                    'supply': n_count,
                    'diff': n_count - k_count,
                    'status': 'ok' if n_count == k_count else ('excess' if n_count > k_count else 'shortage')
                }]
            }
        # Specyficzna logika dla Namioty vs Żelastwo
        elif (cat_a == CATEGORIES['NAMIOT'] and cat_b == CATEGORIES['ZELASTWO']) or \
             (cat_a == CATEGORIES['ZELASTWO'] and cat_b == CATEGORIES['NAMIOT']):

            namioty = group_a if cat_a == CATEGORIES['NAMIOT'] else group_b
            zelastwo = group_b if cat_b == CATEGORIES['ZELASTWO'] else group_a

            namioty_stats = {}
            for n in namioty:
                t = n.get('typ', 'Nieokreślony')
                namioty_stats[t] = namioty_stats.get(t, 0) + 1

            zelastwo_stats = {}
            for z in zelastwo:
                target = z.get('do_czego', 'Nieokreślone')
                qty = z.get('ilosc', 0)
                try: qty = int(qty)
                except (ValueError, TypeError): qty = 0
                zelastwo_stats[target] = zelastwo_stats.get(target, 0) + qty

            summary = {
                'title': 'Zestawienie: Namioty vs Omasztowanie',
                'rows': []
            }
            all_types = sorted(list(set(namioty_stats.keys()) | set(zelastwo_stats.keys())))
            for t in all_types:
                n_val = namioty_stats.get(t, 0)
                z_val = zelastwo_stats.get(t, 0)
                diff = z_val - n_val
                summary['rows'].append({
                    'label': t,
                    'demand': n_val,
                    'supply': z_val,
                    'diff': diff,
                    'status': 'ok' if diff == 0 else ('excess' if diff > 0 else 'shortage')
                })
        else:
            # Generyczna logika dla innych kategorii
            # Próbujemy grupować po 'typ' lub 'nazwa'
            stats_a = {}
            for i in group_a:
                label = i.get('typ') or i.get('nazwa') or 'Inne'
                stats_a[label] = stats_a.get(label, 0) + (int(i.get('ilosc', 1)) if str(i.get('ilosc', '')).isdigit() else 1)

            stats_b = {}
            for i in group_b:
                label = i.get('typ') or i.get('nazwa') or 'Inne'
                stats_b[label] = stats_b.get(label, 0) + (int(i.get('ilosc', 1)) if str(i.get('ilosc', '')).isdigit() else 1)

            summary = {
                'title': f'Zestawienie: {cat_a.capitalize()} vs {cat_b.capitalize()}',
                'rows': []
            }
            all_labels = sorted(list(set(stats_a.keys()) | set(stats_b.keys())))
            for l in all_labels:
                a_val = stats_a.get(l, 0)
                b_val = stats_b.get(l, 0)
                diff = b_val - a_val
                summary['rows'].append({
                    'label': l,
                    'demand': a_val,
                    'supply': b_val,
                    'diff': diff,
                    'status': 'ok' if diff == 0 else ('excess' if diff > 0 else 'shortage')
                })

    # Sumy łączne (jeśli mamy wiersze)
    if summary and isinstance(summary, dict) and summary.get('rows'):
        try:
            total_demand = sum(int(r.get('demand', 0)) for r in summary['rows'])
            total_supply = sum(int(r.get('supply', 0)) for r in summary['rows'])
            summary['totals'] = {
                'demand': total_demand,
                'supply': total_supply,
                'diff': total_supply - total_demand,
            }
        except Exception:
            # W razie nietypowych danych – pomiń sumy, nie przerywaj widoku
            pass

    # Magazyny - pobierz z już pobranej listy zamiast nowego get_all_sprzet()
    magazyny = [i for i in items if i.get('category') == CATEGORIES['MAGAZYN']]
    
    end = perf_counter()
    
    current_app.logger.info(
        "sprzet_zestawienie timings: firestore=%.3fs total=%.3fs count=%s preset=%s",
        after_firestore - start_firestore,
        end - start,
        len(items),
        preset or f"{cat_a}-{cat_b}",
    )

    return render_template('sprzet_zestawienie.html',
                           summary=summary,
                           preset=preset,
                           cat_a=cat_a,
                           cat_b=cat_b,
                           magazyn_id=magazyn_id,
                           kategorie=CATEGORIES,
                           magazyny=magazyny)

@views_bp.route('/sprzet/export')
@login_required
def sprzet_export_config():
    """Strona pośrednia: wybór formatu i kolumn eksportu.

    Zachowuje wszystkie aktualne parametry query (filtry, parent_id, tryb zestawienia).
    Docelowo przekierowuje do /sprzet/export/<format> z parametrami columns=...
    """
    return render_template('sprzet_export_config.html')


@views_bp.route('/sprzet/export/presets')
@login_required
def sprzet_export_presets():
    """Zwraca listę dostępnych presetów eksportu w formacie JSON.
    
    Presety definiują zestawy kolumn do eksportu. Mogą być wbudowane (systemowe)
    lub per-użytkownik (z Firestore - w przyszłości).
    """
    # Wbudowane presety (systemowe)
    builtin_presets = [
        {
            'id': 'all_csv_header',
            'name': 'Wszystkie kolumny (nagłówek CSV)',
            'columns': [
                'oficjalna_ewidencja', 'informacje', 'historia', 'uwagi',
                'category', 'parent_id', 'nazwa', 'zdjecia', 'id', 'return',
                'ilosc', 'jednostka', 'sprawny', 'owner', 'czyWraca'
            ],
            'is_system': True
        },
        {
            'id': 'basic',
            'name': 'Podstawowe',
            'columns': [
                'id', 'category', 'nazwa', 'owner', 'ilosc', 'jednostka', 'magazyn_display'
            ],
            'is_system': True
        },
        {
            'id': 'qr_links',
            'name': 'QR - szybkie linki',
            'columns': [
                'id', 'category', 'nazwa', 'qr_url', 'qr_png_url'
            ],
            'is_system': True
        }
    ]
    
    return jsonify({
        'presets': builtin_presets
    })


@views_bp.route('/sprzet/export/<format>')
@login_required
def export_sprzet(format):
    """Eksportuje listę sprzętu zgodnie z aktualnymi filtrami lub wynik zestawienia."""
    fmt = (format or '').lower().strip()
    if fmt not in {'csv', 'xlsx', 'docx', 'pdf'}:
        flash('Nieobsługiwany format eksportu.', 'danger')
        return redirect(url_for('views.sprzet_list', **request.args))

    # Baza URL dla linków QR/karty w eksporcie (używana przy kolumnach qr_url / qr_png_url)
    qr_base = (os.getenv('QR_URL') or '').strip().rstrip('/')
    if not qr_base:
        # request.host_url ma trailing slash
        qr_base = request.host_url.rstrip('/')

    mode = request.args.get('mode')
    if mode == 'zestawienie':
        preset = request.args.get('preset')
        cat_a = request.args.get('cat_a')
        cat_b = request.args.get('cat_b')
        magazyn_id = request.args.get('magazyn_id')

        if preset == 'namioty_zelastwo':
            cat_a = CATEGORIES['NAMIOT']
            cat_b = CATEGORIES['ZELASTWO']
        elif preset == 'kanadyjki':
            cat_a = CATEGORIES['KANADYJKI']
            cat_b = CATEGORIES['KANADYJKI']

        # Ponownie obliczamy zestawienie
        items = get_all_sprzet()
        
        if magazyn_id:
            magazyn_children_ids = {magazyn_id}
            for i in items:
                if i.get('parent_id') == magazyn_id:
                    magazyn_children_ids.add(i.get('id'))
            items = [i for i in items if i.get('id') == magazyn_id or i.get('parent_id') in magazyn_children_ids]

        export_rows = []
        title = "Zestawienie Elementów"
        
        if cat_a and cat_b:
            group_a = [i for i in items if i.get('category') == cat_a]
            group_b = [i for i in items if i.get('category') == cat_b]

            if preset == 'kanadyjki' or (cat_a == CATEGORIES['KANADYJKI'] and cat_b == CATEGORIES['KANADYJKI']):
                title = "Zestawienie: Kanadyjki vs Zestawy Naprawcze"
                kanadyjki = [i for i in group_a if 'zestaw naprawczy' not in (i.get('nazwa') or '').lower()]
                naprawcze = [i for i in group_b if 'zestaw naprawczy' in (i.get('nazwa') or '').lower()]
                k_c = len(kanadyjki)
                r_c = sum(int(i.get('ilosc', 0)) for i in naprawcze if str(i.get('ilosc', '')).isdigit())
                export_rows.append({
                    'Element': 'Kanadyjki',
                    'Potrzeba': k_c,
                    'Stan (Zestawy)': r_c,
                    'Różnica': r_c - k_c
                })
            elif (cat_a == CATEGORIES['NAMIOT'] and cat_b == CATEGORIES['ZELASTWO']) or \
                 (cat_a == CATEGORIES['ZELASTWO'] and cat_b == CATEGORIES['NAMIOT']):

                title = "Zestawienie: Namioty vs Omasztowanie"
                namioty = group_a if cat_a == CATEGORIES['NAMIOT'] else group_b
                zelastwo = group_b if cat_b == CATEGORIES['ZELASTWO'] else group_a
                
                n_stats = {}
                for n in namioty: t = n.get('typ', 'Nieokreślony'); n_stats[t] = n_stats.get(t, 0) + 1
                z_stats = {}
                for z in zelastwo: 
                    t = z.get('do_czego', 'Nieokreślone')
                    q = z.get('ilosc', 0)
                    try: q = int(q)
                    except (ValueError, TypeError): q = 0
                    z_stats[t] = z_stats.get(t, 0) + q
                all_t = sorted(list(set(n_stats.keys()) | set(z_stats.keys())))
                for t in all_t:
                    export_rows.append({
                        'Typ/Element': t,
                        'Potrzeba (Namioty)': n_stats.get(t, 0),
                        'Stan (Żelastwo)': z_stats.get(t, 0),
                        'Różnica': z_stats.get(t, 0) - n_stats.get(t, 0)
                    })
            else:
                title = f"Zestawienie: {cat_a.capitalize()} vs {cat_b.capitalize()}"
                stats_a = {}
                for i in group_a:
                    label = i.get('typ') or i.get('nazwa') or 'Inne'
                    stats_a[label] = stats_a.get(label, 0) + (int(i.get('ilosc', 1)) if str(i.get('ilosc', '')).isdigit() else 1)
                stats_b = {}
                for i in group_b:
                    label = i.get('typ') or i.get('nazwa') or 'Inne'
                    stats_b[label] = stats_b.get(label, 0) + (int(i.get('ilosc', 1)) if str(i.get('ilosc', '')).isdigit() else 1)
                all_l = sorted(list(set(stats_a.keys()) | set(stats_b.keys())))
                for l in all_l:
                    export_rows.append({
                        'Typ/Element': l,
                        'Potrzeba (A)': stats_a.get(l, 0),
                        'Stan (B)': stats_b.get(l, 0),
                        'Różnica': stats_b.get(l, 0) - stats_a.get(l, 0)
                    })
            
        filename = f"zestawienie_{preset or 'dynamic'}"
        if magazyn_id:
            filename += f"_{magazyn_id}"
            title += f" (Magazyn: {magazyn_id})"
        if fmt == 'csv': return export_to_csv(export_rows, filename)
        if fmt == 'xlsx': return export_to_xlsx(export_rows, filename)
        if fmt == 'docx': return export_to_docx(export_rows, filename, title)
        return export_to_pdf(export_rows, filename, title)

    # Standardowy eksport listy sprzętu (z opcją wyboru kolumn)
    columns = request.args.getlist('columns')
    
    # Presety: jeśli nie podano columns, można wskazać preset=...
    preset_id = (request.args.get('preset') or '').strip()
    if (not columns) and preset_id:
        preset_map = {
            'all_csv_header': [
                'oficjalna_ewidencja', 'informacje', 'historia', 'uwagi',
                'category', 'parent_id', 'nazwa', 'zdjecia', 'id', 'return',
                'ilosc', 'jednostka', 'sprawny', 'owner', 'czyWraca'
            ],
            'basic': ['id', 'category', 'nazwa', 'owner', 'ilosc', 'jednostka', 'magazyn_display'],
            'qr_links': ['id', 'category', 'nazwa', 'qr_url', 'qr_png_url'],
        }
        columns = preset_map.get(preset_id, columns)

    # Obsługa eksportu konkretnego zestawu ID (np. lista użytkownika)
    ids = request.args.getlist('ids')
    items = []
    if ids:
        # Pobierz wszystko i przefiltruj – małe listy, prostota
        all_items = get_all_sprzet()
        ids_set = set(ids)
        items = [i for i in all_items if i.get('id') in ids_set]
    else:
        # Odtwarzamy filtry identycznie jak w sprzet_list
        parent_id = request.args.get('parent_id')
        search_query = request.args.get('search')
        category = request.args.get('category')
        owner = request.args.get('owner')
        typ = request.args.get('typ')
        wodoszczelnosc = request.args.get('wodoszczelnosc')
        lokalizacja = request.args.get('lokalizacja')
        oficjalna_ewidencja = request.args.get('oficjalna_ewidencja')

        filters = []
        if category:
            filters.append(('category', '==', category))
        if owner:
            filters.append(('owner', '==', owner))
        if typ:
            filters.append(('typ', '==', typ))
        if wodoszczelnosc:
            filters.append(('wodoszczelnosc', '==', wodoszczelnosc))
        if lokalizacja:
            filters.append(('lokalizacja', '==', lokalizacja))
        if oficjalna_ewidencja:
            filters.append(('oficjalna_ewidencja', '==', oficjalna_ewidencja))
        if parent_id:
            filters.append(('parent_id', '==', parent_id))

        if filters:
            items = get_items_by_filters(COLLECTION_SPRZET, filters, order_by='__name__', direction=firestore.Query.ASCENDING)
        else:
            items = get_all_sprzet()

    if not ids:
        # wyszukiwanie tylko w trybie filtrów (dla list specyficznych ID pomijamy search)
        if search_query:
            s = search_query.lower()
            items = [
                i for i in items
                if s in str(i.get('id', '')).lower() or
                   s in str(i.get('nazwa', '')).lower() or
                   s in str(i.get('typ', '')).lower() or
                   s in str(i.get('uwagi', '')).lower() or
                   s in str(i.get('informacje', '')).lower()
            ]

    export_rows = []
    for it in items:
        row = {k: v for k, v in it.items() if k != 'zdjecia_lista_url'}

        # Opcjonalne kolumny z linkami do karty/QR (używane w tabelkowych eksportach)
        # Uwaga: dodajemy tylko jeśli użytkownik o nie poprosił, żeby nie zaśmiecać eksportów.
        if columns:
            item_id = row.get('id')
            if item_id:
                if 'qr_url' in columns:
                    row['qr_url'] = f"{qr_base}/sprzet/{item_id}"
                if 'qr_png_url' in columns:
                    row['qr_png_url'] = f"{request.host_url.rstrip('/')}/sprzet/{item_id}/qrcode"

        export_rows.append(row)

    filename = 'sprzet_export'
    title = 'Eksport sprzętu'

    if fmt == 'csv':
        return export_to_csv(export_rows, filename)
    if fmt == 'xlsx':
        return export_to_xlsx(export_rows, filename, columns=columns)
    if fmt == 'docx':
        return export_to_docx(export_rows, filename, title, columns=columns)
    return export_to_pdf(export_rows, filename, title, columns=columns)

@views_bp.route('/usterki/export/<format>')
@login_required
def export_usterki(format):
    """Eksportuje listę usterek zgodnie z aktualnymi filtrami."""
    fmt = (format or '').lower().strip()
    if fmt not in {'csv', 'xlsx', 'docx', 'pdf'}:
        flash('Nieobsługiwany format eksportu.', 'danger')
        return redirect(url_for('views.usterki_list', **request.args))

    status = request.args.get('status')
    magazyn = request.args.get('magazyn')
    sprzet_id = request.args.get('sprzet_id')
    oficjalna_ewidencja = request.args.get('oficjalna_ewidencja')

    usterki = get_all_usterki()
    sprzet_items = get_all_sprzet()
    sprzet_map = {s['id']: s for s in sprzet_items if 'id' in s}

    filtered = []
    for u in usterki:
        s = sprzet_map.get(u.get('sprzet_id'))
        u_row = dict(u)
        u_row['nazwa_sprzetu'] = s.get('nazwa', 'N/A') if s else 'USUNIĘTY'
        u_row['magazyn'] = s.get('lokalizacja', 'N/A') if s else 'N/A'
        u_row['oficjalna_ewidencja'] = s.get('oficjalna_ewidencja', 'Nie') if s else 'Nie'

        match = True
        if status and u_row.get('status') != status:
            match = False
        if magazyn and u_row.get('magazyn') != magazyn:
            match = False
        if sprzet_id and u_row.get('sprzet_id') != sprzet_id:
            match = False
        if oficjalna_ewidencja and u_row.get('oficjalna_ewidencja') != oficjalna_ewidencja:
            match = False

        if match:
            filtered.append(u_row)

    export_rows = [{k: v for k, v in row.items() if k != 'zdjecia_lista_url'} for row in filtered]

    filename = 'usterki_export'
    title = 'Eksport usterek'

    if fmt == 'csv':
        return export_to_csv(export_rows, filename)
    if fmt == 'xlsx':
        return export_to_xlsx(export_rows, filename)
    if fmt == 'docx':
        return export_to_docx(export_rows, filename, title)
    return export_to_pdf(export_rows, filename, title)

@views_bp.route('/sprzet/bulk-edit', methods=['POST'])
@quartermaster_required
def sprzet_bulk_edit():
    """Ekran masowej edycji sprzętu (QUARTERMASTER/ADMIN)."""
    token = request.form.get('_csrf_token')
    if not token or token != session.get('_csrf_token'):
        flash('Błąd weryfikacji CSRF.', 'danger')
        return redirect(url_for('views.sprzet_list'))

    sprzet_ids = request.form.getlist('sprzet_ids')
    if not sprzet_ids:
        flash('Nie wybrano żadnych elementów.', 'warning')
        return redirect(url_for('views.sprzet_list'))

    # Pobieramy dane wybranych sprzętów, aby wyświetlić podsumowanie/przegląd przed masową edycją.
    all_sprzet = get_all_sprzet()
    sprzet_map = {s.get('id'): s for s in all_sprzet if isinstance(s, dict)}
    sprzet_selected = [sprzet_map[s_id] for s_id in sprzet_ids if s_id in sprzet_map]

    return_query = (request.form.get('return_query') or '').strip()
    cancel_url = url_for('views.sprzet_list') + (f'?{return_query}' if return_query else '')

    # Lista potencjalnych rodziców (magazyny + półki)
    sprzet_all = [s for s in get_all_sprzet() if s.get('category') in [CATEGORIES['MAGAZYN'], CATEGORIES['POLKA']]]

    return render_template(
        'sprzet_bulk_edit.html',
        sprzet_ids=sprzet_ids,
        sprzet_selected=sprzet_selected,
        return_query=return_query,
        cancel_url=cancel_url,
        sprzet_all=sprzet_all,
    )


@views_bp.route('/sprzet/bulk-edit/confirm', methods=['POST'])
@quartermaster_required
def sprzet_bulk_edit_confirm():
    """Wykonuje masową edycję sprzętu (QUARTERMASTER/ADMIN)."""
    token = request.form.get('_csrf_token')
    if not token or token != session.get('_csrf_token'):
        flash('Błąd weryfikacji CSRF.', 'danger')
        return redirect(url_for('views.sprzet_list'))

    sprzet_ids = request.form.getlist('sprzet_ids')
    if not sprzet_ids:
        flash('Nie wybrano żadnych elementów.', 'warning')
        return redirect(url_for('views.sprzet_list'))

    # Zbieramy tylko pola niepuste = do aktualizacji.
    updates: dict[str, str] = {}
    basic_fields = ['lokalizacja', 'category', 'wodoszczelnosc', 'stan_ogolny', 'oficjalna_ewidencja', 'uwagi',
                    'sprawny', 'czyWraca', 'typ', 'do_czego']
    for field in basic_fields:
        val = (request.form.get(field) or '').strip()
        if val:
            updates[field] = val

    # owner – normalizacja do znanych wartości
    owner_val = (request.form.get('owner') or '').strip()
    if owner_val:
        updates['owner'] = _normalize_owner(owner_val)

    # parent_id obsługuje specjalne "none" => brak rodzica
    parent_id_val = (request.form.get('parent_id') or '').strip()
    if parent_id_val:
        updates['parent_id'] = '' if parent_id_val.lower() == 'none' else parent_id_val

    if not updates:
        flash('Nie ustawiono żadnych zmian.', 'info')
        return_query = (request.form.get('return_query') or '').strip()
        return redirect(url_for('views.sprzet_list') + (f'?{return_query}' if return_query else ''))

    changed = 0
    skipped_missing = 0
    errors = 0
    error_details: list[str] = []

    for sid in sprzet_ids:
        try:
            current = get_sprzet_item(sid)
            if not current:
                skipped_missing += 1
                continue

            before_data = {k: v for k, v in current.items() if k not in ['id', 'zdjecia_lista_url']}

            effective_updates = {}
            for k, v in updates.items():
                if before_data.get(k) != v:
                    effective_updates[k] = v

            if not effective_updates:
                continue

            update_sprzet(sid, **effective_updates)

            after_data = dict(before_data)
            after_data.update(effective_updates)
            add_log(session.get('user_id'), 'bulk_edit', 'sprzet', sid,
                    before=before_data, after=after_data,
                    details={'fields': list(effective_updates.keys())})
            changed += 1
        except Exception as e:
            errors += 1
            error_msg = f"{sid}: {str(e)}"
            error_details.append(error_msg)
            current_app.logger.error(f"Bulk edit error: {error_msg}", exc_info=True)

    if changed:
        flash(f'Zapisano zmiany dla {changed} pozycji.', 'success')
    if skipped_missing:
        flash(f'Pominięto {skipped_missing} pozycji (nie znaleziono w bazie).', 'warning')
    if errors:
        if errors <= MAX_DISPLAYED_ERRORS:
            flash(f'Wystąpiły błędy dla {errors} pozycji:', 'danger')
        else:
            flash(f'Wystąpiły błędy dla {errors} pozycji. Pierwsze {MAX_DISPLAYED_ERRORS} błędów:', 'danger')
        for err in error_details[:MAX_DISPLAYED_ERRORS]:
            flash(err, 'danger')
        if errors > MAX_DISPLAYED_ERRORS:
            flash(f'... i {errors - MAX_DISPLAYED_ERRORS} więcej. Sprawdź logi serwera dla szczegółów.', 'danger')

    return_query = (request.form.get('return_query') or '').strip()
    return redirect(url_for('views.sprzet_list') + (f'?{return_query}' if return_query else ''))

@views_bp.route('/usterki/bulk-delete', methods=['POST'])
@admin_required
def usterki_bulk_delete():
    """Masowe usuwanie usterek (tylko ADMIN)."""
    token = request.form.get('_csrf_token')
    if not token or token != session.get('_csrf_token'):
        flash('Błąd weryfikacji CSRF.', 'danger')
        return redirect(url_for('views.usterki_list'))

    usterka_ids = request.form.getlist('usterka_ids')
    if not usterka_ids:
        flash('Nie wybrano żadnych usterek.', 'warning')
        return redirect(url_for('views.usterki_list'))

    count = 0
    errors = 0
    error_details = []

    for uid in usterka_ids:
        try:
            delete_item(COLLECTION_USTERKI, uid)
            add_log(session.get('user_id'), 'delete', 'usterka', uid)
            count += 1
        except Exception as e:
            errors += 1
            error_msg = f"{uid}: {str(e)}"
            error_details.append(error_msg)
            current_app.logger.error(f"Bulk delete usterki error: {error_msg}", exc_info=True)

    if count:
        flash(f'Pomyślnie usunięto {count} usterek.', 'success')

    if errors:
        if errors <= MAX_DISPLAYED_ERRORS:
            flash(f'Wystąpiły błędy przy usuwaniu {errors} usterek:', 'danger')
        else:
            flash(f'Wystąpiły błędy przy usuwaniu {errors} usterek. Pierwsze {MAX_DISPLAYED_ERRORS} błędów:', 'danger')

        for err in error_details[:MAX_DISPLAYED_ERRORS]:
            flash(err, 'danger')

    return redirect(url_for('views.usterki_list'))

@views_bp.route('/sprzet/import/template.csv')
@quartermaster_required
def sprzet_import_template_csv():
    """Pobierz szablon CSV z poprawnymi nagłówkami importu sprzętu."""
    path = os.path.join(current_app.root_path, 'static', 'assets', 'import_templates', 'sprzet_import_template.csv')
    return send_file(path, mimetype='text/csv', as_attachment=True, download_name='sprzet_import_template.csv')


@views_bp.route('/sprzet/import/template.xlsx')
@quartermaster_required
def sprzet_import_template_xlsx():
    """Pobierz szablon XLSX z poprawnymi nagłówkami importu sprzętu."""
    cols = [
        'id', 'category', 'parent_id', 'nazwa', 'owner', 'sprawny', 'ilosc', 'jednostka',
        'oficjalna_ewidencja', 'informacje', 'uwagi', 'historia', 'przeznaczenie', 'lokalizacja',
        'typ', 'wodoszczelnosc', 'stan_ogolny', 'zapalki', 'kolor_dachu', 'kolor_bokow',
        'czyWraca', 'return', 'zdjecia',
        # kanadyjki
        'material',
        # żelastwo
        'typ_zelastwa', 'do_czego',
        # magazyny
        'gps_lat', 'gps_lng',
    ]

    df = pd.DataFrame(columns=cols)
    output = BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='sprzet_import')
    output.seek(0)
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name='sprzet_import_template.xlsx'
    )

@views_bp.route('/loan/delete/<loan_id>', methods=['POST'])
@admin_required
def loan_delete(loan_id):
    """Usuwa wypożyczenie z historii (tylko ADMIN)."""
    loan = get_item(COLLECTION_WYPOZYCZENIA, loan_id)
    if not loan:
        flash('Nie znaleziono wypożyczenia.', 'danger')
        return redirect(url_for('views.loans_list', history=1))

    # Bezpiecznik: pozwalamy usuwać tylko zakończone wpisy historyczne.
    if loan.get('status') not in ('returned', 'cancelled'):
        flash('Można usuwać tylko historyczne (zwrócone lub anulowane) wypożyczenia.', 'warning')
        return redirect(url_for('views.loans_list'))

    try:
        before_data = {k: v for k, v in loan.items() if k not in ['id']}
        delete_item(COLLECTION_WYPOZYCZENIA, loan_id)
        add_log(session.get('user_id'), 'delete', 'wypozyczenie', loan_id, before=before_data)
        flash('Historyczne wypożyczenie zostało usunięte.', 'success')
    except Exception as e:
        flash(f'Błąd usuwania wypożyczenia: {e}', 'danger')

    # wróć do historii jeśli user był w historii
    if request.args.get('history') == '1':
        return redirect(url_for('views.loans_list', history=1))
    return redirect(url_for('views.loans_list', history=1))


# =============================
#          LISTY
# =============================

def _can_view_list(lst: dict) -> bool:
    if not lst:
        return False
    uid = session.get('user_id')
    if not uid:
        return False
    if uid == lst.get('owner_id'):
        return True
    if uid in (lst.get('members') or []):
        return True
    # opcjonalnie: publiczne listy
    if not lst.get('is_private'):
        return True
    return False


def _can_edit_list(lst: dict) -> bool:
    if not _can_view_list(lst):
        return False
    role = session.get('user_role')
    return role in ['quartermaster', 'admin']


def _resolve_user_ids_from_query(q: str) -> list[str]:
    from .db_users import get_all_users
    q = (q or '').strip().casefold()
    if not q:
        return []
    users = get_all_users()
    out: list[str] = []
    for u in users:
        uid = u.get('id')
        email = (u.get('email') or '').casefold()
        full_name = f"{(u.get('first_name') or '').strip()} {(u.get('last_name') or '').strip()}".strip().casefold()
        if q == email or (full_name and q == full_name):
            out.append(uid)
    return out


@views_bp.route('/api/users/suggest')
@login_required
def users_suggest():
    """Podpowiedzi użytkowników dla udostępniania listy.
    Zwraca maks. 10 rekordów dopasowanych po fragmencie e‑maila lub Imię Nazwisko (case‑insensitive).
    """
    q = (request.args.get('q') or '').strip()
    if len(q) < 2:
        return jsonify({
            'results': []
        })
    ql = q.casefold()
    from .db_users import get_all_users
    users = get_all_users() or []
    out = []
    for u in users:
        email = (u.get('email') or '')
        first = (u.get('first_name') or '').strip()
        last = (u.get('last_name') or '').strip()
        full_name = f"{first} {last}".strip()
        hay_email = email.casefold()
        hay_full = full_name.casefold()
        if (ql in hay_email) or (full_name and ql in hay_full):
            out.append({
                'id': u.get('id'),
                'email': email,
                'full_name': full_name,
                'role': u.get('role') or 'reporter'
            })
        if len(out) >= 10:
            break
    return jsonify({'results': out})


@views_bp.route('/lists')
@login_required
def lists_index():
    lists = get_lists_for_user(session.get('user_id'))
    return render_template('lists_index.html', lists=lists)


@views_bp.route('/lists/new', methods=['GET', 'POST'])
@login_required
def lists_new():
    if request.method == 'POST':
        token = request.form.get('_csrf_token')
        if not token or token != session.get('_csrf_token'):
            flash('Błąd weryfikacji CSRF.', 'danger')
            return redirect(url_for('views.lists_index'))
        name = (request.form.get('name') or '').strip() or 'Nowa lista'
        list_id = create_list(name, session.get('user_id'), is_private=True)
        flash('Utworzono listę.', 'success')
        return redirect(url_for('views.list_view', list_id=list_id))
    return render_template('lists_new.html')


@views_bp.route('/lists/<list_id>')
@login_required
def list_view(list_id):
    lst = get_list(list_id)
    if not lst or not _can_view_list(lst):
        flash('Brak dostępu do listy.', 'danger')
        return redirect(url_for('views.lists_index'))

    # Pobierz dane wybranych sprzętów dla podglądu
    ids = set(lst.get('items') or [])
    items = []
    if ids:
        all_items = get_all_sprzet()
        items = [i for i in all_items if i.get('id') in ids]
        # zachowaj kolejność jak w liście
        order = {sid: idx for idx, sid in enumerate(lst.get('items'))}
        items.sort(key=lambda it: order.get(it.get('id'), 0))

    # Przygotuj mapę członków (id -> obiekt użytkownika) do wyświetlenia
    members_info = []
    try:
        from .db_users import get_all_users
        users = get_all_users() or []
        users_map = {u.get('id'): u for u in users}
        for mid in (lst.get('members') or []):
            u = users_map.get(mid) or {'id': mid}
            members_info.append({
                'id': mid,
                'email': u.get('email') or '',
                'full_name': f"{(u.get('first_name') or '').strip()} {(u.get('last_name') or '').strip()}".strip()
            })
    except Exception:
        # ciche pominięcie – w UI pokażemy tylko ID
        for mid in (lst.get('members') or []):
            members_info.append({'id': mid, 'email': '', 'full_name': ''})

    return render_template('list_view.html', lst=lst, items=items, can_edit=_can_edit_list(lst), members_info=members_info)


@views_bp.route('/lists/<list_id>/share', methods=['POST'])
@login_required
def list_share(list_id):
    lst = get_list(list_id)
    if not lst or not _can_edit_list(lst):
        flash('Brak uprawnień do udostępniania listy.', 'danger')
        return redirect(url_for('views.lists_index'))
    token = request.form.get('_csrf_token')
    if not token or token != session.get('_csrf_token'):
        flash('Błąd weryfikacji CSRF.', 'danger')
        return redirect(url_for('views.list_view', list_id=list_id))

    q = request.form.get('user_query')
    uids = _resolve_user_ids_from_query(q)
    if not uids:
        flash('Nie znaleziono użytkownika o podanym identyfikatorze.', 'warning')
        return redirect(url_for('views.list_view', list_id=list_id))
    add_members_to_list(list_id, uids)
    flash(f'Dodano {len(uids)} użytk. do listy.', 'success')
    return redirect(url_for('views.list_view', list_id=list_id))


@views_bp.route('/lists/<list_id>/unshare', methods=['POST'])
@login_required
def list_unshare(list_id):
    lst = get_list(list_id)
    if not lst or not _can_edit_list(lst):
        flash('Brak uprawnień do modyfikacji udostępniania.', 'danger')
        return redirect(url_for('views.lists_index'))
    token = request.form.get('_csrf_token')
    if not token or token != session.get('_csrf_token'):
        flash('Błąd weryfikacji CSRF.', 'danger')
        return redirect(url_for('views.list_view', list_id=list_id))
    member_id = (request.form.get('member_id') or '').strip()
    if not member_id:
        flash('Nie wskazano użytkownika do usunięcia.', 'warning')
        return redirect(url_for('views.list_view', list_id=list_id))
    remove_members_from_list(list_id, [member_id])
    flash('Usunięto udostępnienie dla wskazanego użytkownika.', 'success')
    return redirect(url_for('views.list_view', list_id=list_id))


@views_bp.route('/lists/<list_id>/add', methods=['POST'])
@login_required
def list_add_item(list_id):
    lst = get_list(list_id)
    if not lst or not _can_edit_list(lst):
        if request.args.get('ajax'):
            return jsonify({'ok': False, 'error': 'forbidden'}), 403
        flash('Brak uprawnień.', 'danger')
        return redirect(url_for('views.lists_index'))

    token = request.form.get('_csrf_token') or request.args.get('_csrf_token')
    if not token or token != session.get('_csrf_token'):
        if request.args.get('ajax'):
            return jsonify({'ok': False, 'error': 'csrf'}), 400
        flash('Błąd weryfikacji CSRF.', 'danger')
        return redirect(url_for('views.list_view', list_id=list_id))

    item_id = (request.form.get('item_id') or request.args.get('item_id') or '').strip()
    try:
        item_id = parse_qr_sticker_code(item_id) if item_id else item_id
    except ValueError:
        # Zachowaj zwykłe ID sprzętu, jeśli wejście nie jest adresem naklejki QR.
        pass
    item_id = resolve_qr_code(item_id) or item_id
    if not item_id or not get_sprzet_item(item_id):
        if request.args.get('ajax'):
            return jsonify({'ok': False, 'error': 'not_found'}), 404
        flash('Nie znaleziono sprzętu o podanym ID.', 'warning')
        return redirect(url_for('views.list_view', list_id=list_id))

    updated = add_items_to_list(list_id, [item_id])
    if request.args.get('ajax'):
        return jsonify({'ok': True, 'count': len(updated.get('items') or []), 'last': item_id})
    flash('Dodano element do listy.', 'success')
    return redirect(url_for('views.list_view', list_id=list_id))


@views_bp.route('/lists/<list_id>/remove', methods=['POST'])
@login_required
def list_remove_items(list_id):
    lst = get_list(list_id)
    if not lst or not _can_edit_list(lst):
        flash('Brak uprawnień.', 'danger')
        return redirect(url_for('views.lists_index'))
    token = request.form.get('_csrf_token')
    if not token or token != session.get('_csrf_token'):
        flash('Błąd weryfikacji CSRF.', 'danger')
        return redirect(url_for('views.list_view', list_id=list_id))
    sprzet_ids = request.form.getlist('sprzet_ids')
    if not sprzet_ids:
        flash('Nie wybrano elementów.', 'warning')
        return redirect(url_for('views.list_view', list_id=list_id))
    remove_items_from_list(list_id, sprzet_ids)
    flash(f'Usunięto {len(sprzet_ids)} elementów z listy.', 'success')
    return redirect(url_for('views.list_view', list_id=list_id))


@views_bp.route('/lists/<list_id>/make_public', methods=['POST'])
@login_required
def list_make_public(list_id):
    lst = get_list(list_id)
    if not lst or not _can_edit_list(lst):
        flash('Brak uprawnień.', 'danger')
        return redirect(url_for('views.lists_index'))
    token = request.form.get('_csrf_token')
    if not token or token != session.get('_csrf_token'):
        flash('Błąd weryfikacji CSRF.', 'danger')
        return redirect(url_for('views.list_view', list_id=list_id))
    update_list(list_id, is_private=False)
    flash('Lista została udostępniona wszystkim zalogowanym użytkownikom (publiczna).', 'success')
    return redirect(url_for('views.list_view', list_id=list_id))


@views_bp.route('/lists/<list_id>/make_private', methods=['POST'])
@login_required
def list_make_private(list_id):
    lst = get_list(list_id)
    if not lst or not _can_edit_list(lst):
        flash('Brak uprawnień.', 'danger')
        return redirect(url_for('views.lists_index'))
    token = request.form.get('_csrf_token')
    if not token or token != session.get('_csrf_token'):
        flash('Błąd weryfikacji CSRF.', 'danger')
        return redirect(url_for('views.list_view', list_id=list_id))
    update_list(list_id, is_private=True)
    flash('Lista została ustawiona jako prywatna.', 'success')
    return redirect(url_for('views.list_view', list_id=list_id))


@views_bp.route('/lists/<list_id>/delete', methods=['POST'])
@login_required
def list_delete(list_id):
    lst = get_list(list_id)
    if not lst or not _can_edit_list(lst):
        flash('Brak uprawnień.', 'danger')
        return redirect(url_for('views.lists_index'))
    # Dodatkowe zabezpieczenie: tylko właściciel lub KM/Admin
    uid = session.get('user_id')
    role = session.get('user_role')
    if not (uid == lst.get('owner_id') or role in ['quartermaster', 'admin']):
        flash('Tylko właściciel lub Kwatermistrz/Administrator może usuwać listy.', 'danger')
        return redirect(url_for('views.list_view', list_id=list_id))
    token = request.form.get('_csrf_token')
    if not token or token != session.get('_csrf_token'):
        flash('Błąd weryfikacji CSRF.', 'danger')
        return redirect(url_for('views.list_view', list_id=list_id))
    try:
        delete_list(list_id)
        flash('Lista została usunięta.', 'success')
    except Exception as e:
        flash(f'Błąd usuwania listy: {e}', 'danger')
        return redirect(url_for('views.list_view', list_id=list_id))
    return redirect(url_for('views.lists_index'))


@views_bp.route('/lists/<list_id>/export/<format>')
@login_required
def list_export(list_id, format):
    lst = get_list(list_id)
    if not lst or not _can_view_list(lst):
        flash('Brak dostępu.', 'danger')
        return redirect(url_for('views.lists_index'))
    ids = lst.get('items') or []
    # deleguj do istniejącego eksportu, przekazując ids
    fmt = (format or '').lower().strip()
    if fmt not in {'csv', 'xlsx', 'docx', 'pdf'}:
        flash('Nieobsługiwany format eksportu.', 'danger')
        return redirect(url_for('views.list_view', list_id=list_id))
    # Przekazujemy także columns/preset jeśli były w query
    params = []
    for i in ids:
        params.append(('ids', i))
    for c in request.args.getlist('columns'):
        params.append(('columns', c))
    if request.args.get('preset'):
        params.append(('preset', request.args.get('preset')))
    # Zbuduj URL z parametrami wielokrotnymi
    from urllib.parse import urlencode
    q = urlencode(params)
    return redirect(url_for('views.export_sprzet', format=fmt) + (('?' + q) if q else ''))


@views_bp.route('/lists/<list_id>/qr.pdf')
@login_required
def list_qr_pdf(list_id):
    lst = get_list(list_id)
    if not lst or not _can_view_list(lst):
        flash('Brak dostępu.', 'danger')
        return redirect(url_for('views.lists_index'))

    # Baza URL dla QR
    qr_base = (os.getenv('QR_URL') or '').strip().rstrip('/')
    if not qr_base:
        qr_base = request.host_url.rstrip('/')

    data = [{'id': i} for i in (lst.get('items') or [])]
    filename = f"lista_{list_id}"
    return export_qr_codes_pdf(data, filename, qr_base)


@views_bp.route('/lists/scanner')
@login_required
def list_scanner():
    list_id = request.args.get('list_id')
    if not list_id:
        flash('Nie wybrano listy.', 'warning')
        return redirect(url_for('views.lists_index'))
    lst = get_list(list_id)
    if not lst or not _can_view_list(lst):
        flash('Brak dostępu do listy.', 'danger')
        return redirect(url_for('views.lists_index'))
    return render_template('list_scanner.html', lst=lst, can_edit=_can_edit_list(lst))
