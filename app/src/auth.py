import html
import os
from flask import Blueprint, current_app, render_template, request, redirect, url_for, flash, session
from functools import wraps
import requests
import secrets
import string
from firebase_admin import auth
from datetime import timedelta, datetime
from urllib.parse import parse_qs, urlencode, urlparse

from . import GOOGLE_API_KEY
from .db_users import get_user_by_uid, create_user
from .db_firestore import _warsaw_now, get_config, update_config  # re-export dla testów i spójnego użycia czasu
from .email_utils import email_button, render_branded_email, send_email

auth_bp = Blueprint('auth', __name__, url_prefix='/')

PASSWORD_MIN_LENGTH = 10
PASSWORD_MAX_LENGTH = 128
PIN_MIN_LENGTH = 8
PIN_MAX_LENGTH = 128
_PIN_SYMBOLS = '!@#$%^&*()-_=+?'
_PIN_LOWERCASE = string.ascii_lowercase
_PIN_UPPERCASE = string.ascii_uppercase
_PIN_DIGITS = string.digits
_PIN_ALPHABET = _PIN_LOWERCASE + _PIN_UPPERCASE + _PIN_DIGITS + _PIN_SYMBOLS


def password_policy_error(password):
    """Returns a localized error for passwords that fail the site's baseline policy."""
    if len(password) < PASSWORD_MIN_LENGTH:
        return f'Hasło musi mieć co najmniej {PASSWORD_MIN_LENGTH} znaków.'
    if len(password) > PASSWORD_MAX_LENGTH:
        return f'Hasło może mieć maksymalnie {PASSWORD_MAX_LENGTH} znaków.'

    normalized = ''.join(character for character in password.casefold() if character.isalnum())
    if len(set(normalized)) < 5:
        return 'Wybierz hasło, które nie składa się głównie z powtarzanych znaków.'
    if any(fragment in normalized for fragment in ('password', 'qwerty', 'letmein', 'welcome', 'szalasapp')):
        return 'Nie używaj popularnych haseł ani nazwy aplikacji.'
    return None


def is_valid_view_pin(pin):
    if not isinstance(pin, str) or not PIN_MIN_LENGTH <= len(pin) <= PIN_MAX_LENGTH:
        return False
    if any(character not in _PIN_ALPHABET for character in pin):
        return False
    return all(
        any(character in group for character in pin)
        for group in (_PIN_LOWERCASE, _PIN_UPPERCASE, _PIN_DIGITS, _PIN_SYMBOLS)
    )


def generate_secure_view_pin(length=10):
    if length < PIN_MIN_LENGTH:
        raise ValueError(f'Kod dostępu musi mieć co najmniej {PIN_MIN_LENGTH} znaków.')
    character_groups = (_PIN_LOWERCASE, _PIN_UPPERCASE, _PIN_DIGITS, _PIN_SYMBOLS)
    characters = [secrets.choice(group) for group in character_groups]
    characters.extend(secrets.choice(_PIN_ALPHABET) for _ in range(length - len(characters)))
    secrets.SystemRandom().shuffle(characters)
    return ''.join(characters)


def generate_password_action_url(email):
    """Tworzy link do ustawienia hasła obsługiwany przez stronę aplikacji."""
    firebase_link = auth.generate_password_reset_link(email)
    oob_code = parse_qs(urlparse(firebase_link).query).get('oobCode', [None])[0]
    if not oob_code:
        raise ValueError('Link Firebase nie zawiera kodu ustawienia hasła.')

    base_url = (os.getenv('BASE_URL') or 'http://localhost:5000').rstrip('/')
    query = urlencode({'oobCode': oob_code})
    return f'{base_url}/password-reset/confirm?{query}'


def _submit_password_action(oob_code, new_password=None):
    if not GOOGLE_API_KEY:
        current_app.logger.error('Brak GOOGLE_API_KEY przy obsłudze kodu ustawienia hasła.')
        return None, {}

    payload = {'oobCode': oob_code}
    if new_password is not None:
        payload['newPassword'] = new_password
    try:
        response = requests.post(
            f'https://identitytoolkit.googleapis.com/v1/accounts:resetPassword?key={GOOGLE_API_KEY}',
            json=payload,
            timeout=10,
        )
    except requests.RequestException:
        current_app.logger.exception('Nie udało się połączyć z Firebase podczas ustawiania hasła.')
        return None, {}

    try:
        response_data = response.json()
    except ValueError:
        response_data = {}
    return response.status_code, response_data


def _password_action_error_code(response_data):
    error = response_data.get('error')
    return str(error.get('message') or '') if isinstance(error, dict) else ''


@auth_bp.after_request
def prevent_password_action_code_referrer(response):
    if request.endpoint == 'auth.password_reset_confirm':
        response.headers['Referrer-Policy'] = 'no-referrer'
    return response


@auth_bp.before_app_request
def require_admin_issued_password_change():
    if not session.get('must_change_password') or not session.get('user_id'):
        return None

    allowed_endpoints = {
        'auth.login',
        'auth.logout',
        'auth.password_reset',
        'auth.password_reset_confirm',
        'oauth.account',
        'oauth.change_password',
        'static',
    }
    if request.endpoint in allowed_endpoints:
        return None

    flash('Dla bezpieczeństwa musisz zmienić hasło przed dalszym korzystaniem z aplikacji.', 'warning')
    return redirect(url_for('oauth.account') + '#change-password')


def login_required(f):
    """Dekorator do sprawdzania, czy użytkownik jest zalogowany (lub zalogowany PINem)."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session and not session.get('is_pin_authenticated'):
            # flash('Musisz się zalogować lub podać PIN, aby uzyskać dostęp.', 'danger')
            return redirect(url_for('auth.pin_login', next=request.full_path))
        return f(*args, **kwargs)
    return decorated_function

def full_login_required(f):
    """Dekorator do sprawdzania, czy użytkownik jest zalogowany pełnym kontem (nie PINem)."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            flash('Ta strona wymaga pełnego logowania.', 'warning')
            if session.get('is_pin_authenticated'):
                return redirect(url_for('views.home'))
            return redirect(url_for('auth.login', next=request.full_path))
        return f(*args, **kwargs)
    return decorated_function

def admin_required(f):
    """Dekorator do sprawdzania, czy użytkownik jest zalogowany i czy jest administratorem."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            flash('Musisz się zalogować, aby uzyskać dostęp.', 'danger')
            return redirect(url_for('auth.login'))
        if session.get('user_role') != 'admin':
            flash('Nie masz uprawnień administratora.', 'danger')
            return redirect(url_for('views.sprzet_list'))
        return f(*args, **kwargs)
    return decorated_function

def quartermaster_required(f):
    """Dekorator do sprawdzania, czy użytkownik jest zalogowany i czy jest kwatermistrzem lub adminem."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            flash('Musisz się zalogować, aby uzyskać dostęp.', 'danger')
            return redirect(url_for('auth.login'))
        if session.get('user_role') not in ['quartermaster', 'admin']:
            flash('Ta strona wymaga uprawnień kwatermistrza.', 'danger')
            return redirect(url_for('views.sprzet_list'))
        return f(*args, **kwargs)
    return decorated_function

def pin_restricted_required(f):
    """Dekorator: dostęp tylko dla pełnego logowania (user_id).

    Użytkownik zalogowany PINem jest uwierzytelniony (login_required), ale ma ograniczony dostęp.
    Dla widoków listowych/administracyjnych blokujemy PIN i przekierowujemy na home.
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        # Najpierw wymuś jakąkolwiek autoryzację (login lub PIN), inaczej daj PIN login.
        if 'user_id' not in session and not session.get('is_pin_authenticated'):
            return redirect(url_for('auth.pin_login', next=request.full_path))

        # Jeśli jest PIN, ale nie ma pełnego user_id => blok.
        if session.get('is_pin_authenticated') and 'user_id' not in session:
            flash('Ta strona wymaga pełnego logowania.', 'warning')
            return redirect(url_for('views.home'))

        return f(*args, **kwargs)
    return decorated_function

def _legal_page(template):
    legal_info = {
        'operator_name': (os.getenv('LEGAL_OPERATOR_NAME') or 'Chorągiew Stołeczna Związku Harcerstwa Polskiego').strip(),
        'operator_address': (os.getenv('LEGAL_OPERATOR_ADDRESS') or 'ul. Piaskowa 4, 01-067 Warszawa').strip(),
        'operator_email': (os.getenv('LEGAL_OPERATOR_EMAIL') or 'stoleczna@zhp.pl').strip(),
        'operator_phone': (os.getenv('LEGAL_OPERATOR_PHONE') or '+48 533 318 712').strip(),
        'operator_krs': (os.getenv('LEGAL_OPERATOR_KRS') or '0000268913').strip(),
        'operator_nip': (os.getenv('LEGAL_OPERATOR_NIP') or '527-252-61-38').strip(),
        'operator_regon': (os.getenv('LEGAL_OPERATOR_REGON') or '140786064').strip(),
        'dpo_name': (os.getenv('LEGAL_DPO_NAME') or 'Justyna Sikorska').strip(),
        'dpo_email': (os.getenv('LEGAL_DPO_EMAIL') or 'rodo@zhp.pl').strip(),
        'transfer_details': os.getenv('LEGAL_TRANSFER_DETAILS', '').strip(),
    }
    legal_info['operator_configured'] = all(
        legal_info[key] for key in ('operator_name', 'operator_address', 'operator_email')
    )
    legal_info['transfer_details_configured'] = bool(legal_info['transfer_details'])
    return render_template(template, legal_info=legal_info)


@auth_bp.route('/privacy')
def privacy_policy():
    return _legal_page('privacy_policy.html')


@auth_bp.route('/cookies')
def cookie_policy():
    return _legal_page('cookie_policy.html')


@auth_bp.route('/terms')
def service_terms():
    return _legal_page('service_terms.html')


@auth_bp.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        email = request.form.get('email')
        password = request.form.get('password')

        if not GOOGLE_API_KEY:
            flash('Brakuje konfiguracji GOOGLE_API_KEY. Skontaktuj się z administratorem.', 'danger')
            return redirect(url_for('auth.login'))

        auth_url = f"https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key={GOOGLE_API_KEY}"

        try:
            response = requests.post(auth_url, json={
                'email': email,
                'password': password,
                'returnSecureToken': True
            }, timeout=15)
            response.raise_for_status()

            id_token = response.json()['idToken']
            decoded_token = auth.verify_id_token(id_token)
            uid = decoded_token['uid']

            # NOTE: Firebase custom claims are top-level keys of decoded_token.
            # Previously we used 'admin', but our user documents store 'is_admin'.
            # Keep session consistent with Firestore field: is_admin.
            is_admin = bool(decoded_token.get('admin', False))

            # Sprawdź, czy użytkownik istnieje w Firestore, jeżeli nie - utwórz
            user = get_user_by_uid(uid)
            if not user:
                create_user(uid, email, is_admin=is_admin)
                user = get_user_by_uid(uid)

            # Jeśli użytkownik jest wyłączony w Firestore
            if not user.get('active', True):
                flash('Twoje konto zostało wyłączone. Skontaktuj się z administratorem.', 'danger')
                return redirect(url_for('auth.login'))

            # Jeśli użytkownik jest wyłączony w Firebase Auth (np. disabled=True)
            try:
                record = auth.get_user(uid)
                if getattr(record, 'disabled', False):
                    flash('Twoje konto zostało wyłączone. Skontaktuj się z administratorem.', 'danger')
                    return redirect(url_for('auth.login'))
            except Exception:
                # nie blokujemy logowania jeśli nie uda się pobrać user record
                pass

            session['user_id'] = uid
            session['is_admin'] = bool(user.get('is_admin', is_admin))
            session['user_role'] = user.get('role', 'admin' if session['is_admin'] else 'reporter')
            session['user_name'] = f"{user.get('first_name', '')} {user.get('last_name', '')}".strip() or email
            session['must_change_password'] = bool(user.get('must_change_password', False))

            flash('Pomyślnie zalogowano!', 'success')
            return redirect(url_for('views.sprzet_list'))

        except requests.exceptions.HTTPError:
            # Błąd 400/401 z Identity Toolkit — najczęściej złe hasło lub email.
            # Dodatkowo możemy podpowiedzieć, jeśli konto jest OAuth-only.
            from .db_users import get_user_by_email
            user = get_user_by_email(email)

            if user and any(user.get(provider_id) for provider_id in ('google_id', 'microsoft_id', 'authentik_id')):
                oauth_methods = []
                if user.get('google_id'):
                    oauth_methods.append('Google')
                if user.get('microsoft_id'):
                    oauth_methods.append('Microsoft')
                if user.get('authentik_id'):
                    oauth_methods.append('Authentik')

                flash(
                    f'Nie udało się zalogować przez e-mail i hasło. To konto ma też logowanie przez '
                    f'{" i ".join(oauth_methods)}. Możesz użyć przycisku dostawcy albo zalogować się hasłem, '
                    'jeśli zostało ustawione. Po zalogowaniu przez dostawcę możesz dodać hasło w sekcji „Moje Konto”.',
                    'warning'
                )
            else:
                flash('Błąd logowania: Nieprawidłowy email lub hasło.', 'danger')

        except requests.exceptions.Timeout:
            flash('Błąd logowania: timeout połączenia z usługą logowania. Spróbuj ponownie.', 'danger')
        except Exception as e:
            flash(f'Wystąpił błąd serwera: {e}', 'danger')

        return redirect(url_for('auth.login'))

    return render_template('login.html')


@auth_bp.route('/password-reset', methods=['GET', 'POST'])
def password_reset():
    if request.method == 'POST':
        token = request.form.get('_csrf_token')
        if not token or token != session.get('_csrf_token'):
            flash('Błąd weryfikacji CSRF. Odśwież stronę i spróbuj ponownie.', 'danger')
            return redirect(url_for('auth.password_reset'))

        email = (request.form.get('email') or '').strip().lower()
        if not email:
            flash('Podaj adres e-mail konta.', 'danger')
            return redirect(url_for('auth.password_reset'))

        try:
            user = auth.get_user_by_email(email)
            if not user.disabled:
                reset_link = generate_password_action_url(email)
                safe_link = html.escape(reset_link, quote=True)
                reset_html = (
                    '<p>Otrzymaliśmy prośbę o ustawienie nowego hasła do SzałasApp.</p>'
                    '<p>Kliknij przycisk, aby bezpiecznie ustawić nowe hasło. Link jest jednorazowy i ma ograniczony czas ważności.</p>'
                    + email_button('Ustaw nowe hasło', reset_link)
                    + '<p style="font-size:13px;color:#66736d;">Jeśli nie proszono o reset hasła, zignoruj tę wiadomość.</p>'
                    + '<p style="font-size:13px;color:#66736d;">Jeśli przycisk nie działa, skopiuj ten adres do przeglądarki:<br>'
                    f'<a href="{safe_link}" style="color:#176b53;word-break:break-all;">{html.escape(reset_link)}</a></p>'
                )
                send_email(
                    [email],
                    'Reset hasła do SzałasApp',
                    (
                        'Otrzymaliśmy prośbę o ustawienie nowego hasła do SzałasApp.\n\n'
                        f'Ustaw nowe hasło, korzystając z linku:\n{reset_link}\n\n'
                        'Jeśli nie proszono o reset hasła, zignoruj tę wiadomość.'
                    ),
                    render_branded_email(
                        'Ustaw nowe hasło',
                        reset_html,
                        preheader='Użyj bezpiecznego linku, aby ustawić nowe hasło do SzałasApp.',
                    ),
                )
        except auth.UserNotFoundError:
            # Jednakowa odpowiedź dla obu przypadków zapobiega ujawnianiu, które konta istnieją.
            pass
        except Exception:
            current_app.logger.exception('Nie udało się przetworzyć prośby o reset hasła.')

        return redirect(url_for('auth.password_reset', sent='1'))

    return render_template('password_reset.html', sent=request.args.get('sent') == '1')


@auth_bp.route('/password-reset/confirm', methods=['GET', 'POST'])
def password_reset_confirm():
    oob_code = (request.values.get('oobCode') or '').strip()
    if not oob_code:
        return render_template('password_reset_confirm.html', state='invalid')

    if request.method == 'POST':
        token = request.form.get('_csrf_token')
        if not token or token != session.get('_csrf_token'):
            flash('Błąd weryfikacji CSRF. Odśwież stronę i spróbuj ponownie.', 'danger')
            return redirect(url_for('auth.password_reset_confirm', oobCode=oob_code))

        password = request.form.get('password') or ''
        password_confirmation = request.form.get('password_confirmation') or ''
        policy_error = password_policy_error(password)
        if policy_error:
            return render_template(
                'password_reset_confirm.html',
                state='ready',
                oob_code=oob_code,
                error=policy_error,
            )
        if password != password_confirmation:
            return render_template(
                'password_reset_confirm.html',
                state='ready',
                oob_code=oob_code,
                error='Podane hasła nie są takie same.',
            )

        status_code, response_data = _submit_password_action(oob_code, password)
        if status_code == 200:
            return render_template('password_reset_confirm.html', state='success')
        error_code = _password_action_error_code(response_data)
        if error_code.startswith('WEAK_PASSWORD'):
            return render_template(
                'password_reset_confirm.html',
                state='ready',
                oob_code=oob_code,
                error='Hasło nie spełnia wymagań bezpieczeństwa. Wybierz inne, mocniejsze hasło.',
            )
        if error_code in ('INVALID_OOB_CODE', 'EXPIRED_OOB_CODE', 'USER_DISABLED'):
            return render_template('password_reset_confirm.html', state='invalid')
        if status_code is not None:
            current_app.logger.error('Firebase odrzucił zmianę hasła (kod błędu: %s).', error_code or status_code)
        return render_template('password_reset_confirm.html', state='service_error')

    status_code, response_data = _submit_password_action(oob_code)
    if status_code == 200:
        return render_template(
            'password_reset_confirm.html',
            state='ready',
            oob_code=oob_code,
            email=response_data.get('email'),
        )
    error_code = _password_action_error_code(response_data)
    if error_code in ('INVALID_OOB_CODE', 'EXPIRED_OOB_CODE', 'USER_DISABLED'):
        return render_template('password_reset_confirm.html', state='invalid')
    if status_code is not None:
        current_app.logger.error('Firebase nie zweryfikował kodu ustawienia hasła (kod błędu: %s).', error_code or status_code)
    return render_template('password_reset_confirm.html', state='service_error')


@auth_bp.route('/logout')
def logout():
    session.pop('user_id', None)
    session.pop('is_admin', None)
    session.pop('user_role', None)
    session.pop('user_name', None)
    session.pop('must_change_password', None)
    session.pop('is_pin_authenticated', None)
    flash('Wylogowano pomyślnie.', 'info')
    return redirect(url_for('views.home'))

def _warsaw_tz():
    """Strefa Europe/Warsaw – nigdy None (fallback na astimezone)."""
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo('Europe/Warsaw')
    except Exception:
        pass
    n = _warsaw_now()
    if getattr(n, 'tzinfo', None) is not None:
        return n.tzinfo
    return datetime.now().astimezone().tzinfo


def get_current_pin():
    """Zwraca aktualny kod dostępu; zastępuje brakujące lub słabe kody silnym kodem."""
    config = get_config()
    pin = config.get('view_pin')
    if not is_valid_view_pin(pin):
        rotate_hours = config.get('pin_rotate_hours', 24)
        pin = generate_secure_view_pin()
        now = _warsaw_now()
        update_config(
            view_pin=pin,
            pin_last_rotate=now,
            pin_next_rotate_at=(now + timedelta(hours=int(rotate_hours) if rotate_hours else 24)),
        )
    return pin


def rotate_pin_if_due():
    """Rotuje słabe kody natychmiast lub silne kody po upływie ustawionego terminu.
    Może być wywoływana okresowo (np. z endpointu healthcheck lub panelu admina), nigdy przy logowaniu PIN."""
    config = get_config()
    pin = config.get('view_pin')
    pin_is_weak = not is_valid_view_pin(pin)
    if not pin_is_weak and not config.get('pin_auto_rotate'):
        return
    last_rotate = config.get('pin_last_rotate')
    next_rotate_at = config.get('pin_next_rotate_at')
    rotate_hours = config.get('pin_rotate_hours', 24)

    wtz = _warsaw_tz()
    now = _warsaw_now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=wtz)
    else:
        now = now.astimezone(wtz)

    def _to_dt(val):
        if not val:
            return None
        if hasattr(val, 'tzinfo'):
            return val
        if isinstance(val, str):
            try:
                return datetime.fromisoformat(val)
            except Exception:
                return None
        return None

    def _to_warsaw_aware(dt):
        if dt is None or wtz is None:
            return None
        if hasattr(dt, 'timestamp'):
            try:
                ts = dt.timestamp()
                tz = getattr(dt, 'tzinfo', None)
                dt = datetime.fromtimestamp(ts, tz=tz) if tz else datetime.fromtimestamp(ts, tz=wtz)
            except Exception:
                pass
        if getattr(dt, 'tzinfo', None) is None:
            return dt.replace(tzinfo=wtz)
        return dt.astimezone(wtz)

    last_rotate_dt = _to_warsaw_aware(_to_dt(last_rotate))
    next_rotate_dt = _to_warsaw_aware(_to_dt(next_rotate_at))

    should_rotate = pin_is_weak
    if not should_rotate and next_rotate_dt and now >= next_rotate_dt:
        should_rotate = True
    elif not should_rotate and last_rotate_dt:
        hrs = int(rotate_hours) if rotate_hours else 24
        if now - last_rotate_dt > timedelta(hours=hrs):
            should_rotate = True

    if should_rotate:
        pin = generate_secure_view_pin()
        update_config(
            view_pin=pin,
            pin_last_rotate=now,
            pin_next_rotate_at=(now + timedelta(hours=int(rotate_hours) if rotate_hours else 24)),
        )

@auth_bp.route('/pin', methods=['GET', 'POST'])
def pin_login():
    if request.method == 'POST':
        entered_pin = request.form.get('pin')
        actual_pin = get_current_pin()
        
        if entered_pin == actual_pin:
            session['is_pin_authenticated'] = True
            # Nadajemy podstawowe uprawnienia "gościa z pinem"
            session['user_role'] = 'reporter'
            session['user_name'] = 'Gość (PIN)'
            flash('Dostęp przyznany za pomocą kodu dostępu.', 'success')
            next_url = request.args.get('next')
            normalized_next = None
            if next_url:
                # Normalizuj i sprawdź, czy URL jest względny (bez hosta i schematu)
                candidate = next_url.replace('\\', '/').strip()
                parsed = urlparse(candidate)

                # Bezpieczeństwo:
                # - blokujemy schemat/host
                # - blokujemy URL typu //evil.com (protocol-relative)
                # - wymagamy, żeby ścieżka była absolutna i w allowliście
                if not parsed.scheme and not parsed.netloc and candidate.startswith('/') and not candidate.startswith('//'):
                    low = candidate.lower()
                    if low.startswith('/sprzet/') or low.startswith('/usterka/'):
                        normalized_next = candidate

            safe_next = normalized_next or url_for('views.sprzet_list')
            return redirect(safe_next)
        else:
            flash('Nieprawidłowy kod dostępu.', 'danger')
            
    return render_template('pin_login.html')
