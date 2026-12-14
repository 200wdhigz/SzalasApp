import re
from datetime import date, datetime
from urllib.parse import urlparse, unquote

from . import get_firestore_client
from google.cloud import firestore

COLLECTION_SPRZET = 'sprzet'
COLLECTION_USTERKI = 'usterki'
COLLECTION_LOGS = 'logs'
COLLECTION_WYPOZYCZENIA = 'wypozyczenia'
COLLECTION_LOAN_REQUESTS = 'loan_requests'
COLLECTION_NOTIFICATIONS = 'notifications'
COLLECTION_ACHIEVEMENTS = 'achievements'
COLLECTION_QR_ASSIGNMENTS = 'qr_assignments'
MAX_RENAME_ACTIVE_LOANS = 498
PREDEFINED_QR_RE = re.compile(r'^R[A-Z0-9]{13}$')


class LoanAlreadyActive(Exception):
    """Raised when equipment already has an active loan."""


class LoanItemUnavailable(Exception):
    """Raised when equipment cannot be borrowed."""


class LoanRequestConflict(Exception):
    """Raised when a loan request cannot be approved because its dates overlap."""

    def __init__(self, message, conflicting_record=None):
        super().__init__(message)
        self.conflicting_record = conflicting_record or {}


class LoanRequestAlreadyReviewed(Exception):
    """Raised when a loan request has already been reviewed."""


class LoanRequestNotFound(Exception):
    """Raised when a loan request does not exist."""


class SprzetRenameError(Exception):
    """Raised when an equipment ID change cannot safely proceed."""


class SprzetRenameConflict(SprzetRenameError):
    """Raised when an equipment ID change conflicts with existing data."""


class SprzetRenameInProgress(SprzetRenameError):
    """Raised when equipment writes overlap an ID change."""


class SprzetRenameTooManyActiveLoans(SprzetRenameError):
    """Raised when moving active loans would exceed Firestore transaction limits."""


class QrAssignmentError(Exception):
    """Raised when a predefined QR sticker cannot be assigned safely."""


class QrAssignmentConflict(QrAssignmentError):
    """Raised when a QR sticker conflicts with equipment or another assignment."""

CATEGORIES = {
    'MAGAZYN': 'magazyn',
    'POLKA': 'polka_skrzynia',
    'NAMIOT': 'namiot',
    'PRZEDMIOT': 'przedmiot',
    'ZELASTWO': 'zelastwo',
    'KANADYJKI': 'kanadyjki',
    'MATERACE': 'materace',
}

DEFAULT_APP_LISTS = {
    # Właściciele (jednostki) sprzętu
    'owners': [
        'Szczep',
        'Leśnicy',
        'Leśne duszki',
        'Szkrzaty',
        'Leśne Błotniaczki',
        'Rota',
    ],
    # Podpowiedzi nazw magazynów/obszarów
    'magazyny_names': [
        'Esperanto',
        'Obozowa/magazynek',
        'Obozowa/skrzynie',
        'Obozowa/piwnica',
        'Leśniczy/strych',
        'Leśniczy/schody',
        'Leśniczy/magazynek'
    ],
    # Statusy usterek
    'usterki_statuses': ['oczekuje', 'w trakcie', 'naprawiona', 'odrzucona'],
}

def _warsaw_now():
    """Zwraca bieżący czas lokalny dla Polski (Europe/Warsaw) jako datetime timezone-aware."""
    from datetime import datetime
    try:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError  # py3.9+
        tz = ZoneInfo('Europe/Warsaw')
    except (ImportError, ZoneInfoNotFoundError):
        # Fallback gdyby zoneinfo nie było dostępne lub strefa czasowa nie została znaleziona
        tz = None
    if tz is None:
        # lokalny czas systemu
        return datetime.now().astimezone()
    return datetime.now(tz)

def _sanitize_log_url(value):
    if not isinstance(value, str):
        return value
    if not value.startswith(('http://', 'https://')):
        return value
    parsed = urlparse(value)
    name = unquote(parsed.path.rsplit('/', 1)[-1]).strip()
    return name or '[URL]'


def _sanitize_log_payload(payload):
    if not isinstance(payload, dict):
        return payload
    sanitized = {}
    excluded = {'_loan_sync', 'zdjecia_lista_url', 'usun_zdjecia'}
    for key, value in payload.items():
        if key in excluded:
            continue
        if key in {'zdjecia', 'zdjecia_lista'} and isinstance(value, list):
            sanitized[key] = [_sanitize_log_url(item) for item in value]
        elif isinstance(value, dict):
            sanitized[key] = _sanitize_log_payload(value)
        elif isinstance(value, list):
            sanitized[key] = [
                _sanitize_log_payload(item) if isinstance(item, dict)
                else _sanitize_log_url(item)
                for item in value
            ]
        else:
            sanitized[key] = _sanitize_log_url(value)
    return sanitized


def add_log(user_id, action, target_type, target_id, details=None, before=None, after=None):
    """Zapisuje log akcji użytkownika.

    Uwaga: zapisujemy czas lokalny (Warszawa) zamiast timestampu serwera Firestore,
    żeby użytkownicy widzieli spójne godziny niezależnie od strefy serwera.
    """
    db = get_firestore_client()
    log_data = {
        'user_id': user_id,
        'action': action,
        'target_type': target_type,
        'target_id': target_id,
        'details': _sanitize_log_payload(details),
        'before': _sanitize_log_payload(before),
        'after': _sanitize_log_payload(after),
        'timestamp': _warsaw_now(),
    }
    db.collection(COLLECTION_LOGS).add(log_data)

def get_logs_by_user(user_id, limit=None, offset=None):
    """Pobiera logi dla konkretnego użytkownika."""
    db = get_firestore_client()
    query = db.collection(COLLECTION_LOGS).where(filter=firestore.FieldFilter('user_id', '==', user_id)).order_by('timestamp', direction=firestore.Query.DESCENDING)
    if limit:
        query = query.limit(limit)
    if offset:
        query = query.offset(offset)
    return [_get_doc_data(doc) for doc in query.stream()]

def get_logs_by_target(target_id, limit=None, offset=None):
    """Pobiera logi dla konkretnego obiektu (sprzętu lub usterki)."""
    db = get_firestore_client()
    query = db.collection(COLLECTION_LOGS).where(filter=firestore.FieldFilter('target_id', '==', target_id)).order_by('timestamp', direction=firestore.Query.DESCENDING)
    if limit:
        query = query.limit(limit)
    if offset:
        query = query.offset(offset)
    return [_get_doc_data(doc) for doc in query.stream()]

def get_all_logs(limit=None, offset=None):
    """Pobiera wszystkie logi (dla admina/zalogowanych)."""
    db = get_firestore_client()
    query = db.collection(COLLECTION_LOGS).order_by('timestamp', direction=firestore.Query.DESCENDING)
    if limit:
        query = query.limit(limit)
    if offset:
        query = query.offset(offset)
    return [_get_doc_data(doc) for doc in query.stream()]

def get_logs_count(user_id=None, target_id=None):
    """Zwraca liczbę logów, opcjonalnie filtrowaną."""
    db = get_firestore_client()
    query = db.collection(COLLECTION_LOGS)
    if user_id:
        query = query.where(filter=firestore.FieldFilter('user_id', '==', user_id))
    if target_id:
        query = query.where(filter=firestore.FieldFilter('target_id', '==', target_id))
    
    # Uwaga: count() w Firestore jest bardzo szybkie i tanie
    return query.count().get()[0][0].value

def get_log(log_id):
    """Pobiera pojedynczy log."""
    db = get_firestore_client()
    doc = db.collection(COLLECTION_LOGS).document(log_id).get()
    return _get_doc_data(doc)

def restore_item(log_id, user_id):
    """Przywraca stan obiektu z loga."""
    log = get_log(log_id)
    if not log:
        return False, "Nie znaleziono loga."

    target_type = log.get('target_type')
    target_id = log.get('target_id')
    action = log.get('action')

    # Walidacja: sprawdź czy log zawiera wymagane pola target_type i target_id
    if not target_type or not target_id:
        return False, "Log nie zawiera wymaganych informacji o celu przywrócenia."

    collection = COLLECTION_SPRZET if target_type == 'sprzet' else COLLECTION_USTERKI

    if action == 'add':
        # Cofnięcie dodania = usunięcie elementu
        current_item = get_item(collection, target_id)
        if not current_item:
            return False, f"Nie można cofnąć dodania, ponieważ obiekt {target_type} {target_id} już nie istnieje."

        try:
            delete_item(collection, target_id)
        except SprzetRenameInProgress as e:
            return False, str(e)
        add_log(user_id, 'restore_delete', target_type, target_id, details={'restored_from_log_id': log_id})
        return True, f"Cofnięto dodanie {target_type} {target_id} (element został usunięty)."

    if not log.get('before'):
        return False, "Nie znaleziono danych do przywrócenia."

    before_data = log.get('before')

    # Walidacja: sprawdź czy target_type jest poprawny
    valid_types = [COLLECTION_SPRZET, COLLECTION_USTERKI]
    if target_type not in valid_types:
        return False, f"Nieprawidłowy typ obiektu w logu: {target_type}."

    # Usuwamy pola, które nie powinny być nadpisywane podczas przywracania (np. id, timestampy jeśli są)
    data_to_restore = {k: v for k, v in before_data.items() if k not in ['id']}

    collection = COLLECTION_SPRZET if target_type == 'sprzet' else COLLECTION_USTERKI

    # Pobierz aktualny stan przed przywróceniem (do logowania)
    current_item = get_item(collection, target_id)

    # Walidacja: sprawdź czy obiekt docelowy istnieje
    if not current_item:
        return False, f"Nie znaleziono obiektu {target_type} o ID {target_id}."

    current_data = {k: v for k, v in current_item.items() if k not in ['id', 'zdjecia_lista_url']}

    # Przywróć dane
    try:
        set_item(collection, target_id, data_to_restore)
    except SprzetRenameInProgress as e:
        return False, str(e)

    # Zaloguj akcję przywrócenia
    add_log(user_id, 'restore', target_type, target_id, before=current_data, after=data_to_restore, details={'restored_from_log_id': log_id})

    return True, f"Przywrócono stan {target_type} {target_id}."

def _get_doc_data(doc):
    """Pomocnicza funkcja do konwersji dokumentu Firestore na słownik z ID i formatowaniem daty."""
    if not doc.exists:
        return None
    data = doc.to_dict()
    data['id'] = doc.id
    if 'data_zgloszenia' in data and hasattr(data['data_zgloszenia'], 'strftime'):
        data['data_zgloszenia'] = data['data_zgloszenia'].strftime('%Y-%m-%d %H:%M')
    if 'timestamp' in data and hasattr(data['timestamp'], 'strftime'):
        data['timestamp'] = data['timestamp'].strftime('%Y-%m-%d %H:%M')
    return data

def get_item(collection: str, item_id: str):
    """Pobiera pojedynczy element z dowolnej kolekcji."""
    db = get_firestore_client()
    doc = db.collection(collection).document(item_id).get()
    return _get_doc_data(doc)

def get_all_items(collection: str, order_by=None, direction=firestore.Query.DESCENDING):
    """Pobiera wszystkie elementy z kolekcji z opcjonalnym sortowaniem."""
    db = get_firestore_client()
    query = db.collection(collection)
    if order_by:
        query = query.order_by(order_by, direction=direction)
    return [_get_doc_data(doc) for doc in query.stream()]

def get_items_by_filters(collection: str, filters: list, order_by=None, direction=firestore.Query.DESCENDING):
    """Pobiera elementy z kolekcji na podstawie wielu filtrów."""
    db = get_firestore_client()
    query = db.collection(collection)
    for field, op, val in filters:
        query = query.where(filter=firestore.FieldFilter(field, op, val))
    if order_by:
        query = query.order_by(order_by, direction=direction)
    return [_get_doc_data(doc) for doc in query.stream()]

def get_items_by_filter(collection: str, field: str, operator: str, value: str, order_by=None, direction=firestore.Query.DESCENDING):
    """Pobiera elementy z kolekcji na podstawie filtra z opcjonalnym sortowaniem."""
    return get_items_by_filters(collection, [(field, operator, value)], order_by, direction)

def get_sprzet_item(sprzet_id: str):
    return get_item(COLLECTION_SPRZET, sprzet_id)

def get_usterka_item(usterka_id: str):
    return get_item(COLLECTION_USTERKI, usterka_id)

def get_all_sprzet(category=None):
    if category:
        return get_items_by_filter(COLLECTION_SPRZET, 'category', '==', category, order_by='__name__', direction=firestore.Query.ASCENDING)
    return get_all_items(COLLECTION_SPRZET, order_by='__name__', direction=firestore.Query.ASCENDING)

def get_items_by_parent(parent_id):
    return get_items_by_filter(COLLECTION_SPRZET, 'parent_id', '==', parent_id, order_by='__name__', direction=firestore.Query.ASCENDING)

def get_all_usterki(limit=None, offset=None):
    """Pobiera usterki z opcjonalną paginacją."""
    db = get_firestore_client()
    query = db.collection(COLLECTION_USTERKI).order_by('data_zgloszenia', direction=firestore.Query.DESCENDING)

    if offset is not None:
        if not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be a non-negative integer or None")
        query = query.offset(offset)

    if limit is not None:
        if not isinstance(limit, int) or limit < 0:
            raise ValueError("limit must be a non-negative integer or None")
        query = query.limit(limit)
    return [_get_doc_data(doc) for doc in query.stream()]

def get_usterki_for_sprzet(sprzet_id: str, order_by_date=True):
    return get_items_by_filter(COLLECTION_USTERKI, 'sprzet_id', '==', sprzet_id,
                               order_by='data_zgloszenia' if order_by_date else None)

def update_item(collection: str, item_id: str, **kwargs):
    """Aktualizuje dokument w dowolnej kolekcji."""
    if collection == COLLECTION_SPRZET:
        return _update_sprzet_item(item_id, kwargs)
    db = get_firestore_client()
    db.collection(collection).document(item_id).update(kwargs)

def update_usterka(usterka_id: str, **kwargs):
    update_item(COLLECTION_USTERKI, usterka_id, **kwargs)

def update_sprzet(sprzet_id: str, **kwargs):
    update_item(COLLECTION_SPRZET, sprzet_id, **kwargs)

def set_item(collection: str, item_id: str, data: dict):
    """Tworzy lub nadpisuje dokument o konkretnym ID."""
    if collection == COLLECTION_SPRZET:
        return _set_sprzet_item(item_id, data)
    db = get_firestore_client()
    db.collection(collection).document(item_id).set(data)
    return item_id

def add_item(collection: str, data: dict):
    """Dodaje element do kolekcji.

    Jeśli `data` zawiera pole `id`, traktujemy je jako ID dokumentu.
    To umożliwia testom i importom tworzenie przewidywalnych rekordów.
    """
    db = get_firestore_client()
    doc_id = (data or {}).get('id')
    if collection == COLLECTION_SPRZET:
        if not doc_id:
            doc_id = db.collection(collection).document().id
        return _set_sprzet_item(str(doc_id), data, db=db)
    if doc_id:
        db.collection(collection).document(str(doc_id)).set({k: v for k, v in data.items() if k != 'id'})
        return str(doc_id)

    doc_ref = db.collection(collection).add(data)
    return doc_ref[1].id

def delete_item(collection: str, item_id: str):
    """Usuwa dokument z kolekcji."""
    db = get_firestore_client()
    if collection == COLLECTION_SPRZET:
        item_ref = db.collection(collection).document(item_id)
        transaction = db.transaction()

        @firestore.transactional
        def delete_sprzet(tx):
            snapshot = next(iter(tx.get(item_ref)))
            if snapshot.exists:
                _assert_sprzet_editable(snapshot.to_dict())
            tx.delete(item_ref)

        return delete_sprzet(transaction)
    db.collection(collection).document(item_id).delete()


def _assert_sprzet_editable(item_data):
    sync_data = (item_data or {}).get('_loan_sync')
    if isinstance(sync_data, dict) and (sync_data.get('renamed_to') or sync_data.get('rename_in_progress')):
        raise SprzetRenameInProgress('Nie można zmienić sprzętu podczas zmiany ID.')


def is_predefined_qr_code(value):
    return bool(PREDEFINED_QR_RE.fullmatch(str(value or '').strip()))


def assign_qr_code(code, item_id):
    code = str(code or '').strip()
    item_id = str(item_id or '').strip()
    if not is_predefined_qr_code(code):
        raise QrAssignmentConflict('Niepoprawny identyfikator naklejki QR.')
    if not item_id:
        raise QrAssignmentConflict('Nie wskazano sprzętu.')

    db = get_firestore_client()
    code_ref = db.collection(COLLECTION_QR_ASSIGNMENTS).document(code)
    item_ref = db.collection(COLLECTION_SPRZET).document(item_id)
    code_as_item_ref = db.collection(COLLECTION_SPRZET).document(code)
    transaction = db.transaction()

    @firestore.transactional
    def assign(tx):
        code_snapshot = next(iter(tx.get(code_ref)))
        item_snapshot = next(iter(tx.get(item_ref)))
        code_as_item_snapshot = next(iter(tx.get(code_as_item_ref)))
        if not item_snapshot.exists:
            raise QrAssignmentConflict(f'Sprzęt "{item_id}" nie istnieje.')
        if code_as_item_snapshot.exists and str(code_as_item_ref.id) != item_id:
            raise QrAssignmentConflict(f'Kod "{code}" jest już ID innego sprzętu.')

        item_data = code_snapshot.to_dict() or {} if code_snapshot.exists else {}
        existing_item_id = str(item_data.get('item_id') or '').strip()
        if existing_item_id:
            if existing_item_id == item_id:
                return code
            raise QrAssignmentConflict(f'Kod "{code}" jest już przypisany do sprzętu "{existing_item_id}".')

        tx.set(code_ref, {'item_id': item_id})
        return code

    return assign(transaction)


def unassign_qr_code(code, item_id):
    code = str(code or '').strip()
    item_id = str(item_id or '').strip()
    if not is_predefined_qr_code(code):
        raise QrAssignmentConflict('Niepoprawny identyfikator naklejki QR.')

    db = get_firestore_client()
    code_ref = db.collection(COLLECTION_QR_ASSIGNMENTS).document(code)
    transaction = db.transaction()

    @firestore.transactional
    def unassign(tx):
        snapshot = next(iter(tx.get(code_ref)))
        if not snapshot.exists:
            return code
        owner = str((snapshot.to_dict() or {}).get('item_id') or '').strip()
        if owner != item_id:
            raise QrAssignmentConflict(f'Kod "{code}" nie jest przypisany do sprzętu "{item_id}".')
        tx.delete(code_ref)
        return code

    return unassign(transaction)


def get_qr_assignment(code):
    code = str(code or '').strip()
    if not is_predefined_qr_code(code):
        return None
    snapshot = get_firestore_client().collection(COLLECTION_QR_ASSIGNMENTS).document(code).get()
    if not snapshot.exists:
        return None
    data = snapshot.to_dict() or {}
    item_id = str(data.get('item_id') or '').strip()
    return item_id or None


def get_sprzet_qr_assignments(item_id):
    item_id = str(item_id or '').strip()
    if not item_id:
        return []
    snapshots = get_firestore_client().collection(COLLECTION_QR_ASSIGNMENTS).where(
        filter=firestore.FieldFilter('item_id', '==', item_id)
    ).stream()
    return sorted([snapshot.id for snapshot in snapshots])


def resolve_qr_code(code):
    target = get_qr_assignment(code)
    if target:
        return target
    if is_predefined_qr_code(code):
        return None
    return str(code or '').strip() or None


def _set_sprzet_item(item_id, data, db=None):
    db = db or get_firestore_client()
    item_id = str(item_id)
    item_ref = db.collection(COLLECTION_SPRZET).document(item_id)
    qr_ref = db.collection(COLLECTION_QR_ASSIGNMENTS).document(item_id)
    payload = {
        key: value for key, value in dict(data or {}).items()
        if key != 'id' and '_loan_sync' not in key
    }
    transaction = db.transaction()

    @firestore.transactional
    def save_sprzet(tx):
        snapshot = next(iter(tx.get(item_ref)))
        qr_snapshot = next(iter(tx.get(qr_ref))) if is_predefined_qr_code(item_id) else None
        item_data = snapshot.to_dict() or {} if snapshot.exists else {}
        if qr_snapshot is not None and qr_snapshot.exists:
            owner = str((qr_snapshot.to_dict() or {}).get('item_id') or '').strip()
            if owner and owner != item_id:
                raise SprzetRenameConflict(f'Identyfikator {item_id} jest zarezerwowany przez przypisaną naklejkę.')
            if not snapshot.exists:
                # Przywracanie: przypisanie może wskazywać stary dokument do czasu
                # ponownego utworzenia sprzętu pod tym samym rzeczywistym ID.
                pass
        elif is_predefined_qr_code(item_id) and not snapshot.exists:
            raise SprzetRenameConflict(f'Nie można utworzyć sprzętu o zarezerwowanym formatem ID {item_id}.')
        _assert_sprzet_editable(item_data)
        safe_payload = dict(payload)
        if '_loan_sync' in item_data:
            safe_payload['_loan_sync'] = item_data['_loan_sync']
        tx.set(item_ref, safe_payload)
        return str(item_id)

    return save_sprzet(transaction)


def set_sprzet_from_import(item_id, data, db=None):
    """Bezpiecznie nadpisuje sprzęt z importu, zachowując znacznik transakcyjny."""
    return _set_sprzet_item(item_id, data, db=db)


def _update_sprzet_item(item_id, updates, db=None):
    db = db or get_firestore_client()
    item_ref = db.collection(COLLECTION_SPRZET).document(str(item_id))
    payload = {
        key: value for key, value in dict(updates or {}).items()
        if '_loan_sync' not in key
    }
    if not payload:
        return None
    transaction = db.transaction()

    @firestore.transactional
    def update_sprzet_item(tx):
        snapshot = next(iter(tx.get(item_ref)))
        item_data = snapshot.to_dict() or {} if snapshot.exists else {}
        _assert_sprzet_editable(item_data)
        tx.update(item_ref, payload)

    return update_sprzet_item(transaction)


def update_sprzet_data(item_id, updates, db=None):
    """Bezpiecznie aktualizuje wybrane pola sprzętu przez zewnętrzny skrypt."""
    return _update_sprzet_item(item_id, updates, db=db)

# =======================================================================
#                       OSIĄGNIĘCIA (DEFINICJE)
# =======================================================================

def get_all_achievements():
    """Pobiera listę wszystkich osiągnięć z kolekcji achievements."""
    db = get_firestore_client()
    query = db.collection(COLLECTION_ACHIEVEMENTS).order_by('order', direction=firestore.Query.ASCENDING)
    return [_get_doc_data(doc) for doc in query.stream()]


def get_achievements_map() -> dict:
    """Zwraca mapę id -> definicja osiągnięcia."""
    items = get_all_achievements()
    mp = {}
    for it in items:
        aid = it.get('id') or it.get('doc_id') or it.get('docId') or it.get('doc_id')
        # _get_doc_data dokleja klucz 'id'
        aid = it.get('id', aid)
        if not aid:
            continue
        mp[str(aid)] = it
    return mp


def set_achievement_def(achievement_id: str, data: dict):
    """Tworzy/aktualizuje definicję osiągnięcia."""
    base = dict(data or {})
    if 'id' not in base:
        base['id'] = achievement_id
    set_item(COLLECTION_ACHIEVEMENTS, achievement_id, base)


def ensure_default_achievements_seeded():
    """Zasila kolekcję achievements domyślnymi wpisami, tylko gdy pusta.

    Wartości domyślne pochodzą z modułu app.src.achievements (MVP seed-only).
    """
    try:
        db = get_firestore_client()
        # Sprawdź istniejące definicje i dodaj tylko brakujące wpisy
        existing_ids = set()
        try:
            for doc in db.collection(COLLECTION_ACHIEVEMENTS).stream():
                if doc and doc.id:
                    existing_ids.add(doc.id)
        except Exception:
            existing_ids = set()

        # Wbudowane wartości domyślne (bez zależności od modułu achievements.py)
        defaults = [
            {
                'id': 'first_report',
                'name': 'Pierwsze Zgłoszenie',
                'description': 'Użytkownik dodał swoje pierwsze zgłoszenie usterki.',
                'icon': '🆕',
            },
            {
                'id': 'five_reports',
                'name': 'Reporter 5/5',
                'description': 'Użytkownik dodał 5 zgłoszeń.',
                'icon': '🥉',
            },
            {
                'id': 'ten_borrows',
                'name': 'Aktywny Wypożyczający',
                'description': 'Użytkownik wypożyczył sprzęt 10 razy.',
                'icon': '📦',
            },
            {
                'id': 'speedy_return',
                'name': 'Szybki Zwrot',
                'description': 'Użytkownik zwrócił sprzęt tego samego dnia.',
                'icon': '⚡',
            },
            {
                'id': 'helping_hand',
                'name': 'Pomocna Dłoń',
                'description': 'Użytkownik pomógł rozwiązać zgłoszenie innej osoby.',
                'icon': '🤝',
            },
            # Nowe, dodatkowe osiągnięcia (eksperymentalne)
            {
                'id': 'first_item_add',
                'name': 'Pierwszy Sprzęt',
                'description': 'Użytkownik dodał pierwszy element sprzętu do ewidencji.',
                'icon': '🧰',
            },
            {
                'id': 'item_add_10',
                'name': 'Magazynier 10/10',
                'description': 'Użytkownik dodał 10 elementów sprzętu.',
                'icon': '📦',
            },
            {
                'id': 'item_edit_10',
                'name': 'Konserwator 10/10',
                'description': 'Użytkownik wykonał 10 edycji elementów sprzętu.',
                'icon': '✏️',
            },
            {
                'id': 'logs_50',
                'name': 'Aktywny Pomocnik',
                'description': 'Użytkownik wykonał 50 akcji w systemie (logi).',
                'icon': '📋',
            },
            {
                'id': 'ten_reports',
                'name': 'Reporter 10/10',
                'description': 'Użytkownik dodał 10 zgłoszeń usterek.',
                'icon': '🥈',
            },
        ]
        order = 0
        for a in defaults:
            order += 1
            # Zmapuj znane ID na domyślne warunki
            cond = None
            if a['id'] == 'first_report':
                cond = {'type': 'event_count', 'event': 'report_created', 'threshold': 1}
            elif a['id'] == 'five_reports':
                cond = {'type': 'event_count', 'event': 'report_created', 'threshold': 5}
            elif a['id'] == 'ten_borrows':
                cond = {'type': 'event_count', 'event': 'loan_created', 'threshold': 10}
            elif a['id'] == 'speedy_return':
                cond = {'type': 'speedy_return', 'event': 'loan_return'}
            elif a['id'] == 'helping_hand':
                cond = {'type': 'help_resolve', 'event': 'help_resolve'}
            elif a['id'] == 'first_item_add':
                cond = {'type': 'item_add_count', 'threshold': 1}
            elif a['id'] == 'item_add_10':
                cond = {'type': 'item_add_count', 'threshold': 10}
            elif a['id'] == 'item_edit_10':
                cond = {'type': 'item_edit_count', 'threshold': 10}
            elif a['id'] == 'logs_50':
                cond = {'type': 'log_count', 'threshold': 50}
            elif a['id'] == 'ten_reports':
                cond = {'type': 'event_count', 'event': 'report_created', 'threshold': 10}

            payload = {
                'id': a['id'],
                'name': a['name'],
                'description': a['description'],
                'icon': a['icon'],
                'enabled': True,
                # Domyślnie osiągnięcia nie są sekretne/ukryte do czasu zdobycia
                'secret': False,
                'order': order,
                'condition': cond,
            }
            # Wstaw tylko jeśli nie istnieje
            if a['id'] not in existing_ids:
                set_item(COLLECTION_ACHIEVEMENTS, a['id'], payload)
    except Exception:
        # Nie wywalaj aplikacji jeśli seed się nie uda – to tylko ułatwienie startu.
        pass

# =======================================================================
#                       WYPOŻYCZENIA
# =======================================================================

def _next_loan_sync(item_data):
    sync_data = item_data.get('_loan_sync')
    if isinstance(sync_data, dict):
        sync_data = dict(sync_data)
        version = sync_data.get('version')
    else:
        version = sync_data
        sync_data = {}
    if not isinstance(version, int) or isinstance(version, bool) or version < 0:
        version = 0
    sync_data['version'] = version + 1
    return sync_data


def _as_loan_date(value):
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(_warsaw_now().tzinfo)
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


def _loan_ranges_overlap(start, end, existing):
    existing_start = _as_loan_date(existing.get('od_kiedy'))
    if existing_start is None:
        existing_start = _as_loan_date(existing.get('timestamp'))
    existing_end = _as_loan_date(existing.get('do_kiedy'))
    return (
        (existing_end is None or start <= existing_end)
        and (end is None or existing_start is None or end >= existing_start)
    )


def find_loan_request_conflict(request_data, loan_records, prior_requests, start=None, end=None):
    """Returns the earliest active loan or approved request that overlaps this request."""
    start = start or _as_loan_date(request_data.get('od_kiedy'))
    end = end or _as_loan_date(request_data.get('do_kiedy'))
    if start is None or end is None:
        return None

    item_id = str(request_data.get('item_id') or '')
    active_loan_ids = {
        str(loan.get('id'))
        for loan in loan_records
        if (
            loan.get('status') == 'active'
            and str(loan.get('item_id') or '') == item_id
            and loan.get('id')
        )
    }
    conflicting_loans = []
    for loan in loan_records:
        if (
            loan.get('status') != 'active'
            or str(loan.get('item_id') or '') != item_id
            or not _loan_ranges_overlap(start, end, loan)
        ):
            continue
        conflict = dict(loan)
        conflict['record_type'] = 'loan'
        conflict_start = (
            _as_loan_date(loan.get('od_kiedy'))
            or _as_loan_date(loan.get('timestamp'))
            or date.max
        )
        conflicting_loans.append((conflict_start, str(loan.get('id') or ''), conflict))
    if conflicting_loans:
        return min(conflicting_loans, key=lambda match: (match[0], match[1]))[2]

    conflicting_requests = []
    request_id = str(request_data.get('id') or '')
    for prior in prior_requests:
        if (
            prior.get('status') != 'approved'
            or str(prior.get('item_id') or '') != item_id
            or str(prior.get('id') or '') == request_id
        ):
            continue
        prior_loan_id = prior.get('loan_id')
        if prior_loan_id and str(prior_loan_id) not in active_loan_ids:
            continue
        if not _loan_ranges_overlap(start, end, prior):
            continue
        conflict = dict(prior)
        conflict['record_type'] = 'request'
        conflict_start = _as_loan_date(prior.get('od_kiedy')) or date.max
        conflicting_requests.append((conflict_start, str(prior.get('id') or ''), conflict))
    if conflicting_requests:
        return min(conflicting_requests, key=lambda match: (match[0], match[1]))[2]
    return None


def is_loan_current(loan, reference_date=None):
    today = reference_date or _warsaw_now().date()
    start, end = _as_loan_date(loan.get('od_kiedy')), _as_loan_date(loan.get('do_kiedy'))
    if start is None:
        start = _as_loan_date(loan.get('timestamp'))
    return (start is None or start <= today) and (end is None or today <= end)


def is_loan_scheduled(loan, reference_date=None):
    today = reference_date or _warsaw_now().date()
    start = _as_loan_date(loan.get('od_kiedy'))
    return start is not None and start > today


def _validate_loan_range(start_value, end_value, end_required=False):
    start = _as_loan_date(start_value)
    end = _as_loan_date(end_value)
    if start is None or (end_required and end is None):
        raise LoanItemUnavailable('Podaj prawidłowe daty początku i końca wypożyczenia.')
    if end_value and end is None:
        raise LoanItemUnavailable('Podaj prawidłową datę końca wypożyczenia.')
    if end and start > end:
        raise LoanItemUnavailable('Data początku wypożyczenia nie może być późniejsza niż data końca.')
    return start, end


def begin_sprzet_id_rename(old_id, new_id, overrides=None):
    """Atomowo tworzy nowe ID, blokuje stare i przenosi aktywne wypożyczenia."""
    old_id = str(old_id or '').strip()
    new_id = str(new_id or '').strip()
    if not old_id or not new_id or old_id == new_id:
        raise SprzetRenameConflict('Nieprawidłowa zmiana identyfikatora sprzętu.')

    db = get_firestore_client()
    item_collection = db.collection(COLLECTION_SPRZET)
    loan_collection = db.collection(COLLECTION_WYPOZYCZENIA)
    old_ref = item_collection.document(old_id)
    new_ref = item_collection.document(new_id)
    new_qr_ref = db.collection(COLLECTION_QR_ASSIGNMENTS).document(new_id)
    old_assignments_query = db.collection(COLLECTION_QR_ASSIGNMENTS).where(
        filter=firestore.FieldFilter('item_id', '==', old_id)
    )
    old_loans_query = loan_collection.where(filter=firestore.FieldFilter('item_id', '==', old_id))
    new_loans_query = loan_collection.where(filter=firestore.FieldFilter('item_id', '==', new_id))
    item_requests_query = db.collection(COLLECTION_LOAN_REQUESTS).where(
        filter=firestore.FieldFilter('item_id', '==', old_id)
    )
    overrides = dict(overrides or {})
    transaction = db.transaction()

    @firestore.transactional
    def begin_rename(tx):
        old_snapshot = next(iter(tx.get(old_ref)))
        new_snapshot = next(iter(tx.get(new_ref)))
        new_qr_snapshot = next(iter(tx.get(new_qr_ref))) if is_predefined_qr_code(new_id) else None
        old_assignment_snapshots = list(old_assignments_query.get(transaction=tx))
        old_loans = list(old_loans_query.get(transaction=tx))
        new_loans = list(new_loans_query.get(transaction=tx))
        item_requests = list(item_requests_query.get(transaction=tx))
        if not old_snapshot.exists:
            raise SprzetRenameConflict(f'Nie znaleziono sprzętu o ID {old_id}.')

        old_data = old_snapshot.to_dict() or {}
        if any((request.to_dict() or {}).get('status') == 'pending' for request in item_requests):
            raise SprzetRenameInProgress('Nie można zmienić ID sprzętu z nierozpatrzonymi prośbami o wypożyczenie.')
        if new_qr_snapshot is not None and new_qr_snapshot.exists:
            owner = str((new_qr_snapshot.to_dict() or {}).get('item_id') or '').strip()
            if owner and owner not in (old_id, new_id):
                raise SprzetRenameConflict(f'Identyfikator {new_id} jest zajęty przez przypisaną naklejkę.')
        if is_predefined_qr_code(new_id) and (new_qr_snapshot is None or not new_qr_snapshot.exists):
            raise SprzetRenameConflict(f'Nie można ustawić zarezerwowanego ID naklejki {new_id}.')
        old_sync = old_data.get('_loan_sync')
        old_sync = dict(old_sync) if isinstance(old_sync, dict) else {}
        resuming = old_sync.get('rename_in_progress') and old_sync.get('renamed_to') == new_id
        if (old_sync.get('rename_in_progress') or old_sync.get('renamed_to')) and not resuming:
            raise SprzetRenameInProgress('Sprzęt jest już objęty inną zmianą ID.')

        new_data = new_snapshot.to_dict() or {} if new_snapshot.exists else None
        if new_data is not None:
            new_sync = new_data.get('_loan_sync')
            if not (
                resuming
                and isinstance(new_sync, dict)
                and new_sync.get('rename_in_progress')
                and new_sync.get('renamed_from') == old_id
            ):
                raise SprzetRenameConflict(f'Identyfikator {new_id} jest już zajęty.')
        elif not resuming and any((loan.to_dict() or {}).get('status') == 'active' for loan in new_loans):
            raise SprzetRenameConflict(f'Istnieją aktywne wypożyczenia wskazujące ID {new_id}.')

        active_loans = [loan for loan in old_loans if (loan.to_dict() or {}).get('status') == 'active']
        estimated_writes = len(active_loans) + len(old_assignment_snapshots) + 2
        if len(active_loans) > MAX_RENAME_ACTIVE_LOANS or estimated_writes > 498:
            raise SprzetRenameTooManyActiveLoans(
                f'Nie można przenieść powiązań i wypożyczeń w jednej transakcji.'
            )

        if new_data is None:
            new_data = {key: value for key, value in old_data.items() if key != 'id'}
            for key, value in overrides.items():
                if key != 'id' and key != '_loan_sync' and not key.startswith('_loan_sync.'):
                    new_data[key] = value
            new_sync = _next_loan_sync(old_data)
            new_sync.pop('renamed_to', None)
            new_sync['renamed_from'] = old_id
            new_sync['rename_in_progress'] = True
            new_data['_loan_sync'] = new_sync
            tx.create(new_ref, new_data)

        if not resuming:
            old_sync = _next_loan_sync(old_data)
            old_sync['renamed_to'] = new_id
            old_sync['rename_in_progress'] = True
            tx.set(old_ref, {'_loan_sync': old_sync}, merge=True)

        for assignment_snapshot in old_assignment_snapshots:
            tx.update(assignment_snapshot.reference, {'item_id': new_id})
        for loan_snapshot in active_loans:
            tx.update(loan_snapshot.reference, {'item_id': new_id})
        return len(active_loans)

    return begin_rename(transaction)


def complete_sprzet_id_rename(old_id, new_id):
    """Odblokowuje nowe ID i usuwa stary dokument po przeniesieniu aktywnych referencji."""
    db = get_firestore_client()
    item_collection = db.collection(COLLECTION_SPRZET)
    old_ref = item_collection.document(str(old_id))
    new_ref = item_collection.document(str(new_id))
    old_loans_query = db.collection(COLLECTION_WYPOZYCZENIA).where(
        filter=firestore.FieldFilter('item_id', '==', str(old_id))
    )
    transaction = db.transaction()

    @firestore.transactional
    def complete_rename(tx):
        old_snapshot = next(iter(tx.get(old_ref)))
        new_snapshot = next(iter(tx.get(new_ref)))
        remaining_loans = list(old_loans_query.get(transaction=tx))
        if not old_snapshot.exists or not new_snapshot.exists:
            raise SprzetRenameConflict('Brakuje dokumentu źródłowego lub docelowego zmiany ID.')

        old_data = old_snapshot.to_dict() or {}
        new_data = new_snapshot.to_dict() or {}
        old_sync = old_data.get('_loan_sync')
        new_sync = new_data.get('_loan_sync')
        if not (
            isinstance(old_sync, dict)
            and old_sync.get('rename_in_progress')
            and old_sync.get('renamed_to') == str(new_id)
            and isinstance(new_sync, dict)
            and new_sync.get('rename_in_progress')
            and new_sync.get('renamed_from') == str(old_id)
        ):
            raise SprzetRenameConflict('Zmiana ID nie jest w stanie oczekującym na zakończenie.')
        if any((loan.to_dict() or {}).get('status') == 'active' for loan in remaining_loans):
            raise SprzetRenameConflict('Pozostały aktywne wypożyczenia przypisane do starego ID.')

        new_sync = _next_loan_sync(new_data)
        new_sync['rename_in_progress'] = False
        tx.set(new_ref, {'_loan_sync': new_sync}, merge=True)
        tx.delete(old_ref)
        return True

    return complete_rename(transaction)


def add_loan(data):
    """Dodaje wypożyczenie, jeśli jego termin nie koliduje z aktywnym wypożyczeniem."""
    payload = dict(data or {})
    item_id = str(payload.get('item_id') or '').strip()
    if not item_id:
        raise LoanItemUnavailable('Brak identyfikatora sprzętu.')
    start, end = _validate_loan_range(
        payload.get('od_kiedy') or _warsaw_now().date().isoformat(),
        payload.get('do_kiedy'),
    )
    payload['item_id'] = item_id
    payload['od_kiedy'] = start.isoformat()
    payload['do_kiedy'] = end.isoformat() if end else None
    payload.pop('_loan_sync', None)
    payload['status'] = 'active'
    payload['timestamp'] = _warsaw_now()

    db = get_firestore_client()
    item_ref = db.collection(COLLECTION_SPRZET).document(item_id)
    loans = db.collection(COLLECTION_WYPOZYCZENIA)
    loan_ref = loans.document()
    item_loans = loans.where(filter=firestore.FieldFilter('item_id', '==', item_id))
    transaction = db.transaction()

    @firestore.transactional
    def create_loan(tx):
        item_snapshot = next(iter(tx.get(item_ref)))
        if not item_snapshot.exists:
            raise LoanItemUnavailable('Sprzęt nie istnieje.')

        item_data = item_snapshot.to_dict() or {}
        if not item_data.get('category') or item_data.get('category') == CATEGORIES['MAGAZYN']:
            raise LoanItemUnavailable('Tego sprzętu nie można wypożyczyć.')

        sync_data = item_data.get('_loan_sync')
        if isinstance(sync_data, dict) and (sync_data.get('renamed_to') or sync_data.get('rename_in_progress')):
            raise LoanItemUnavailable('Identyfikator sprzętu jest zmieniany.')

        existing_loans = item_loans.get(transaction=tx)
        if any(
            (loan_data := (loan.to_dict() or {})).get('status') == 'active'
            and _loan_ranges_overlap(start, end, loan_data)
            for loan in existing_loans
        ):
            raise LoanAlreadyActive('Sprzęt ma już aktywne wypożyczenie.')

        tx.set(item_ref, {'_loan_sync': _next_loan_sync(item_data)}, merge=True)
        tx.create(loan_ref, payload)
        return loan_ref.id

    return create_loan(transaction)


def submit_loan_request(data):
    """Tworzy oczekujące żądanie wypożyczenia."""
    payload = dict(data or {})
    item_id = str(payload.get('item_id') or '').strip()
    requester_id = str(payload.get('requester_id') or '').strip()
    if not item_id or not requester_id:
        raise LoanItemUnavailable('Brakuje sprzętu lub zalogowanego wnioskodawcy.')
    start, end = _validate_loan_range(
        payload.get('od_kiedy'),
        payload.get('do_kiedy'),
        end_required=True,
    )
    borrower = str(payload.get('przez_kogo') or '').strip()
    if not borrower:
        raise LoanItemUnavailable('Podaj osobę, która chce wypożyczyć sprzęt.')
    if len(borrower) > 160 or len(str(payload.get('kontakt') or '')) > 160 or len(str(payload.get('uwagi') or '')) > 1000:
        raise LoanItemUnavailable('Dane prośby przekraczają dozwoloną długość.')

    payload.update({
        'item_id': item_id,
        'requester_id': requester_id,
        'od_kiedy': start.isoformat(),
        'do_kiedy': end.isoformat(),
        'przez_kogo': borrower,
        'status': 'pending',
        'created_at': _warsaw_now(),
    })
    db = get_firestore_client()
    request_ref = db.collection(COLLECTION_LOAN_REQUESTS).document()
    log_ref = db.collection(COLLECTION_LOGS).document()
    item_ref = db.collection(COLLECTION_SPRZET).document(item_id)
    transaction = db.transaction()

    @firestore.transactional
    def create_request(tx):
        item_snapshot = next(iter(tx.get(item_ref)))
        if not item_snapshot.exists:
            raise LoanItemUnavailable('Sprzęt nie istnieje.')
        item_data = item_snapshot.to_dict() or {}
        if not item_data.get('category') or item_data.get('category') == CATEGORIES['MAGAZYN']:
            raise LoanItemUnavailable('Tego sprzętu nie można wypożyczyć.')
        sync_data = item_data.get('_loan_sync')
        if isinstance(sync_data, dict) and (sync_data.get('renamed_to') or sync_data.get('rename_in_progress')):
            raise LoanItemUnavailable('Identyfikator sprzętu jest zmieniany.')
        tx.set(item_ref, {'_loan_sync': _next_loan_sync(item_data)}, merge=True)
        tx.create(request_ref, payload)
        tx.create(log_ref, {
            'user_id': requester_id,
            'action': 'loan_request',
            'target_type': 'loan_request',
            'target_id': request_ref.id,
            'details': _sanitize_log_payload({'item_id': item_id}),
            'before': None,
            'after': _sanitize_log_payload(payload),
            'timestamp': _warsaw_now(),
        })
        return request_ref.id

    return create_request(transaction)


def get_loan_request(request_id):
    db = get_firestore_client()
    return _get_doc_data(db.collection(COLLECTION_LOAN_REQUESTS).document(str(request_id)).get())


def get_loan_requests(status=None):
    db = get_firestore_client()
    query = db.collection(COLLECTION_LOAN_REQUESTS)
    if status:
        query = query.where(filter=firestore.FieldFilter('status', '==', status))
    requests = [_get_doc_data(doc) for doc in query.stream()]
    return sorted(requests, key=lambda request: str(request.get('created_at') or ''), reverse=True)


def review_loan_request(request_id, decision, reviewer_id, rationale=''):
    """Rozstrzyga żądanie raz; akceptacja atomowo rezerwuje sprzęt i tworzy wypożyczenie."""
    if decision not in ('approved', 'rejected'):
        raise ValueError('Nieprawidłowy werdykt dla żądania wypożyczenia.')

    db = get_firestore_client()
    request_ref = db.collection(COLLECTION_LOAN_REQUESTS).document(str(request_id))
    log_ref = db.collection(COLLECTION_LOGS).document()
    transaction = db.transaction()

    @firestore.transactional
    def review(tx):
        request_snapshot = next(iter(tx.get(request_ref)))
        if not request_snapshot.exists:
            raise LoanRequestNotFound('Nie znaleziono żądania wypożyczenia.')
        request_data = request_snapshot.to_dict() or {}
        if request_data.get('status') != 'pending':
            raise LoanRequestAlreadyReviewed('To żądanie zostało już rozpatrzone.')

        updated = {
            'status': decision,
            'reviewed_by': reviewer_id,
            'reviewed_at': _warsaw_now(),
            'rationale': str(rationale or '').strip(),
        }

        if decision == 'approved':
            item_id = str(request_data.get('item_id') or '').strip()
            start, end = _validate_loan_range(
                request_data.get('od_kiedy'),
                request_data.get('do_kiedy'),
                end_required=True,
            )
            item_ref = db.collection(COLLECTION_SPRZET).document(item_id)
            item_snapshot = next(iter(tx.get(item_ref)))
            if not item_snapshot.exists:
                raise LoanItemUnavailable('Sprzęt z żądania już nie istnieje.')
            item_data = item_snapshot.to_dict() or {}
            if not item_data.get('category') or item_data.get('category') == CATEGORIES['MAGAZYN']:
                raise LoanItemUnavailable('Tego sprzętu nie można wypożyczyć.')
            sync_data = item_data.get('_loan_sync')
            if isinstance(sync_data, dict) and (sync_data.get('renamed_to') or sync_data.get('rename_in_progress')):
                raise LoanItemUnavailable('Identyfikator sprzętu jest zmieniany.')

            item_loans = db.collection(COLLECTION_WYPOZYCZENIA).where(
                filter=firestore.FieldFilter('item_id', '==', item_id)
            )
            loan_snapshots = list(item_loans.get(transaction=tx))
            prior_requests = db.collection(COLLECTION_LOAN_REQUESTS).where(
                filter=firestore.FieldFilter('item_id', '==', item_id)
            )
            prior_snapshots = list(prior_requests.get(transaction=tx))
            loan_records = [
                {**(snapshot.to_dict() or {}), 'id': snapshot.id}
                for snapshot in loan_snapshots
            ]
            prior_records = [
                {**(snapshot.to_dict() or {}), 'id': snapshot.id}
                for snapshot in prior_snapshots
            ]
            conflict = find_loan_request_conflict(
                request_data,
                loan_records,
                prior_records,
                start=start,
                end=end,
            )
            if conflict:
                message = (
                    'Termin koliduje z istniejącym wypożyczeniem.'
                    if conflict['record_type'] == 'loan'
                    else 'Termin koliduje z wcześniej zaakceptowanym żądaniem.'
                )
                raise LoanRequestConflict(message, conflict)

            loan_ref = db.collection(COLLECTION_WYPOZYCZENIA).document()
            loan_data = {
                'item_id': item_id,
                'od_kiedy': start.isoformat(),
                'do_kiedy': end.isoformat(),
                'przez_kogo': request_data.get('przez_kogo'),
                'kontakt': (
                    str(request_data.get('kontakt') or '').strip()
                    or str(request_data.get('requester_email') or '').strip()
                ),
                'uwagi': request_data.get('uwagi'),
                'added_by': reviewer_id,
                'requested_by': request_data.get('requester_id'),
                'loan_request_id': str(request_id),
                'status': 'active',
                'timestamp': _warsaw_now(),
            }
            tx.set(item_ref, {'_loan_sync': _next_loan_sync(item_data)}, merge=True)
            tx.create(loan_ref, loan_data)
            updated['loan_id'] = loan_ref.id

        tx.update(request_ref, updated)
        request_data.update(updated)
        request_data['id'] = str(request_id)
        tx.create(log_ref, {
            'user_id': reviewer_id,
            'action': f'loan_request_{decision}',
            'target_type': 'loan_request',
            'target_id': str(request_id),
            'details': _sanitize_log_payload({
                'item_id': request_data.get('item_id'),
                'rationale': rationale,
            }),
            'before': _sanitize_log_payload(request_snapshot.to_dict() or {}),
            'after': _sanitize_log_payload(request_data),
            'timestamp': _warsaw_now(),
        })
        return request_data

    return review(transaction)


def add_notification(user_id, notification):
    if not user_id:
        raise ValueError('Powiadomienie wymaga odbiorcy.')
    payload = dict(notification or {})
    payload.update({
        'recipient_id': str(user_id),
        'read': False,
        'created_at': _warsaw_now(),
    })
    ref = get_firestore_client().collection(COLLECTION_NOTIFICATIONS).document()
    ref.set(payload)
    payload['id'] = ref.id
    return payload


def get_notifications(user_id, unread_only=False, limit=20):
    if not user_id:
        return []
    query = get_firestore_client().collection(COLLECTION_NOTIFICATIONS).where(
        filter=firestore.FieldFilter('recipient_id', '==', str(user_id))
    )
    notifications = [_get_doc_data(doc) for doc in query.stream()]
    if unread_only:
        notifications = [item for item in notifications if not item.get('read')]
    notifications.sort(key=lambda item: str(item.get('created_at') or ''), reverse=True)
    return notifications[:max(1, int(limit))]


def mark_notification_read(notification_id, user_id):
    db = get_firestore_client()
    ref = db.collection(COLLECTION_NOTIFICATIONS).document(str(notification_id))
    transaction = db.transaction()

    @firestore.transactional
    def mark_read(tx):
        snapshot = next(iter(tx.get(ref)))
        if not snapshot.exists:
            return False
        notification = snapshot.to_dict() or {}
        if notification.get('recipient_id') != str(user_id):
            return False
        if not notification.get('read'):
            tx.update(ref, {'read': True, 'read_at': _warsaw_now()})
        return True

    return mark_read(transaction)


def mark_loan_request_notifications_read(request_id, user_id=None):
    """Marks reviewer alerts for one request as read, optionally for one recipient."""
    db = get_firestore_client()
    query = db.collection(COLLECTION_NOTIFICATIONS).where(
        filter=firestore.FieldFilter('request_id', '==', str(request_id))
    )
    batch = db.batch()
    now = _warsaw_now()
    updated = 0
    for snapshot in query.stream():
        notification = snapshot.to_dict() or {}
        if notification.get('type') != 'loan_request' or notification.get('read'):
            continue
        if user_id and notification.get('recipient_id') != str(user_id):
            continue
        batch.update(snapshot.reference, {'read': True, 'read_at': now})
        updated += 1
    if updated:
        batch.commit()
    return updated


def mark_all_notifications_read(user_id):
    """Marks every unread notification belonging to one user as read."""
    if not user_id:
        return 0
    db = get_firestore_client()
    query = db.collection(COLLECTION_NOTIFICATIONS).where(
        filter=firestore.FieldFilter('recipient_id', '==', str(user_id))
    )
    batch = db.batch()
    now = _warsaw_now()
    updated = 0
    pending = 0
    for snapshot in query.stream():
        notification = snapshot.to_dict() or {}
        if notification.get('read'):
            continue
        batch.update(snapshot.reference, {'read': True, 'read_at': now})
        updated += 1
        pending += 1
        if pending == 450:
            batch.commit()
            batch = db.batch()
            pending = 0
    if pending:
        batch.commit()
    return updated


def get_active_loans():
    """Pobiera wszystkie aktywne wypożyczenia."""
    loans = get_items_by_filter(COLLECTION_WYPOZYCZENIA, 'status', '==', 'active')
    return sorted(loans, key=lambda loan: str(loan.get('timestamp') or ''), reverse=True)

def get_loans_for_item(item_id, order_by_timestamp=True):
    """Pobiera historię wypożyczeń dla przedmiotu, także starsze rekordy bez czasu."""
    db = get_firestore_client()
    query = db.collection(COLLECTION_WYPOZYCZENIA).where(
        filter=firestore.FieldFilter('item_id', '==', item_id)
    )
    if order_by_timestamp:
        query = query.order_by('timestamp')
    return [_get_doc_data(doc) for doc in query.stream()]

def mark_loan_returned(loan_id):
    """Transakcyjnie oznacza aktywne wypożyczenie jako zwrócone."""
    db = get_firestore_client()
    loan_ref = db.collection(COLLECTION_WYPOZYCZENIA).document(str(loan_id))
    return_timestamp = _warsaw_now()
    transaction = db.transaction()

    @firestore.transactional
    def return_loan(tx):
        loan_snapshot = next(iter(tx.get(loan_ref)))
        if not loan_snapshot.exists:
            return False

        loan_data = loan_snapshot.to_dict() or {}
        if loan_data.get('status') != 'active':
            return False

        item_ref = None
        item_data = None
        item_id = str(loan_data.get('item_id') or '').strip()
        if item_id:
            item_ref = db.collection(COLLECTION_SPRZET).document(item_id)
            item_snapshot = next(iter(tx.get(item_ref)))
            if item_snapshot.exists:
                item_data = item_snapshot.to_dict() or {}

        tx.update(loan_ref, {'status': 'returned', 'return_timestamp': return_timestamp})
        if item_ref is not None and item_data is not None:
            tx.set(item_ref, {'_loan_sync': _next_loan_sync(item_data)}, merge=True)
        return True

    return return_loan(transaction)


def cancel_scheduled_loan(loan_id, cancelled_by):
    """Transakcyjnie anuluje aktywne wypożyczenie, które jeszcze się nie rozpoczęło."""
    db = get_firestore_client()
    loan_ref = db.collection(COLLECTION_WYPOZYCZENIA).document(str(loan_id))
    cancelled_at = _warsaw_now()
    transaction = db.transaction()

    @firestore.transactional
    def cancel_loan(tx):
        loan_snapshot = next(iter(tx.get(loan_ref)))
        if not loan_snapshot.exists:
            return False

        loan_data = loan_snapshot.to_dict() or {}
        if loan_data.get('status') != 'active' or not is_loan_scheduled(loan_data):
            return False

        item_ref = None
        item_data = None
        item_id = str(loan_data.get('item_id') or '').strip()
        if item_id:
            item_ref = db.collection(COLLECTION_SPRZET).document(item_id)
            item_snapshot = next(iter(tx.get(item_ref)))
            if item_snapshot.exists:
                item_data = item_snapshot.to_dict() or {}

        tx.update(loan_ref, {
            'status': 'cancelled',
            'cancelled_at': cancelled_at,
            'cancelled_by': str(cancelled_by),
        })
        if item_ref is not None and item_data is not None:
            tx.set(item_ref, {'_loan_sync': _next_loan_sync(item_data)}, merge=True)
        return True

    return cancel_loan(transaction)


def get_config():
    from . import get_firestore_client
    db = get_firestore_client()
    doc = db.collection('config').document('app_settings').get()
    if doc.exists:
        return doc.to_dict()
    return {}

def update_config(**kwargs):
    from . import get_firestore_client
    db = get_firestore_client()
    db.collection('config').document('app_settings').set(kwargs, merge=True)

def get_list_setting(key: str) -> list[str]:
    """Zwraca listę z ustawień aplikacji w Firestore (config/app_settings).

    Jeśli brak w bazie albo wartość jest nieprawidłowa/zasilona starym typem,
    zwraca bezpieczny fallback z DEFAULT_APP_LISTS.
    """
    cfg = get_config() or {}
    val = cfg.get(key)
    if isinstance(val, list):
        # normalizuj: stringi, bez pustych, trim
        out: list[str] = []
        seen = set()
        for x in val:
            if x is None:
                continue
            s = str(x).strip()
            if not s:
                continue
            if s in seen:
                continue
            out.append(s)
            seen.add(s)
        if out:
            return out
    # fallback
    return list(DEFAULT_APP_LISTS.get(key, []))


def update_list_setting(key: str, values: list[str]):
    """Zapisuje listę do config/app_settings jako ustawienie aplikacji."""
    if values is None:
        values = []
    cleaned: list[str] = []
    seen = set()
    for v in values:
        if v is None:
            continue
        s = str(v).strip()
        if not s or s in seen:
            continue
        cleaned.append(s)
        seen.add(s)
    update_config(**{key: cleaned})

# Kompatybilność wsteczna: historycznie część widoków importowała MAGAZYNY_NAMES.
# Źródłem prawdy jest config/app_settings (klucz: magazyny_names).
try:
    MAGAZYNY_NAMES = get_list_setting('magazyny_names')
except Exception:
    MAGAZYNY_NAMES = list(DEFAULT_APP_LISTS['magazyny_names'])

# =======================================================================
#                       LISTY UŻYTKOWNIKA (SPRZĘTU)
# =======================================================================

COLLECTION_LISTS = 'lists'

def _now_ts():
    # Alias na lokalny czas Warszawa – spójny ze stosowanym w logach/wypożyczeniach
    return _warsaw_now()

def get_list(list_id: str) -> dict | None:
    db = get_firestore_client()
    doc = db.collection(COLLECTION_LISTS).document(list_id).get()
    if not doc.exists:
        return None
    data = doc.to_dict() or {}
    data['id'] = doc.id
    # Normalizacje pól tablicowych
    data['items'] = list(dict.fromkeys(list(data.get('items') or [])))  # unique, keep order
    data['members'] = list(dict.fromkeys(list(data.get('members') or [])))
    return data

def get_lists_for_user(user_id: str) -> list[dict]:
    """Zwraca listy, których użytkownik jest właścicielem lub członkiem.

    Uwaga: brak OR w Firestore – wykonujemy dwa zapytania i łączymy wyniki.
    """
    db = get_firestore_client()
    out: dict[str, dict] = {}
    q1 = db.collection(COLLECTION_LISTS).where(filter=firestore.FieldFilter('owner_id', '==', user_id)).order_by('updated_at', direction=firestore.Query.DESCENDING)
    for doc in q1.stream():
        d = doc.to_dict() or {}
        d['id'] = doc.id
        out[doc.id] = d
    q2 = db.collection(COLLECTION_LISTS).where(filter=firestore.FieldFilter('members', 'array_contains', user_id)).order_by('updated_at', direction=firestore.Query.DESCENDING)
    for doc in q2.stream():
        if doc.id in out:
            continue
        d = doc.to_dict() or {}
        d['id'] = doc.id
        out[doc.id] = d
    # Zwróć w kolejności ostatnio aktualizowanych
    return sorted(out.values(), key=lambda x: x.get('updated_at') or x.get('created_at') or 0, reverse=True)

def create_list(name: str, owner_id: str, is_private: bool = True, items: list[str] | None = None) -> str:
    db = get_firestore_client()
    payload = {
        'name': (name or '').strip() or 'Nowa lista',
        'owner_id': owner_id,
        'is_private': bool(is_private),
        'members': [],
        'items': list(dict.fromkeys(list(items or []))),
        'created_at': _now_ts(),
        'updated_at': _now_ts(),
    }
    ref = db.collection(COLLECTION_LISTS).add(payload)[1]  # returns (write_result, ref)
    return ref.id

def update_list(list_id: str, **kwargs) -> None:
    if not kwargs:
        return
    kwargs['updated_at'] = _now_ts()
    db = get_firestore_client()
    db.collection(COLLECTION_LISTS).document(list_id).set(kwargs, merge=True)

def delete_list(list_id: str) -> None:
    db = get_firestore_client()
    db.collection(COLLECTION_LISTS).document(list_id).delete()

def add_items_to_list(list_id: str, item_ids: list[str]) -> dict | None:
    """Dodaje unikalnie elementy do listy. Zwraca zaktualizowaną listę."""
    if not item_ids:
        return get_list(list_id)
    cur = get_list(list_id)
    if not cur:
        return None
    existing = list(cur.get('items') or [])
    seen = set(existing)
    for iid in item_ids:
        s = str(iid).strip()
        if not s or s in seen:
            continue
        existing.append(s)
        seen.add(s)
    update_list(list_id, items=existing)
    return get_list(list_id)

def remove_items_from_list(list_id: str, item_ids: list[str]) -> dict | None:
    if not item_ids:
        return get_list(list_id)
    cur = get_list(list_id)
    if not cur:
        return None
    to_remove = {str(x).strip() for x in item_ids if str(x).strip()}
    remaining = [x for x in (cur.get('items') or []) if x not in to_remove]
    update_list(list_id, items=remaining)
    return get_list(list_id)

def add_members_to_list(list_id: str, user_ids: list[str]) -> dict | None:
    cur = get_list(list_id)
    if not cur:
        return None
    existing = list(cur.get('members') or [])
    seen = set(existing)
    for uid in user_ids or []:
        s = str(uid).strip()
        if not s or s in seen:
            continue
        existing.append(s)
        seen.add(s)
    update_list(list_id, members=existing)
    return get_list(list_id)

def remove_members_from_list(list_id: str, user_ids: list[str]) -> dict | None:
    cur = get_list(list_id)
    if not cur:
        return None
    to_remove = {str(x).strip() for x in user_ids or [] if str(x).strip()}
    remaining = [x for x in (cur.get('members') or []) if x not in to_remove]
    update_list(list_id, members=remaining)
    return get_list(list_id)
