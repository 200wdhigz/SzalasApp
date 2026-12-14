from flask import Blueprint, current_app, request, redirect, url_for, flash, session, render_template
import os
import secrets
import requests
from authlib.integrations.requests_client import OAuth2Session
from firebase_admin import auth as firebase_auth

from . import GOOGLE_API_KEY
from .db_users import (
    get_user_by_google_id, get_user_by_microsoft_id, get_user_by_authentik_id, get_user_by_uid,
    create_user, link_google_account, link_microsoft_account, link_authentik_account,
    unlink_google_account, unlink_microsoft_account, unlink_authentik_account, update_user_name,
    update_user,
)
from .db_firestore import get_logs_by_user
from .auth import full_login_required, login_required, password_policy_error

oauth_bp = Blueprint('oauth', __name__, url_prefix='/auth')


def validate_csrf_token():
    """Waliduje token CSRF z formularza."""
    token = request.form.get('_csrf_token')
    if not token or token != session.get('_csrf_token'):
        flash('Błąd weryfikacji CSRF. Odśwież stronę i spróbuj ponownie.', 'danger')
        return False
    return True

# OAuth Configuration
GOOGLE_CLIENT_ID = os.getenv('GOOGLE_CLIENT_ID')
GOOGLE_CLIENT_SECRET = os.getenv('GOOGLE_CLIENT_SECRET')
GOOGLE_DISCOVERY_URL = "https://accounts.google.com/.well-known/openid-configuration"
GOOGLE_AUTHORIZATION_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_ENDPOINT = "https://www.googleapis.com/oauth2/v2/userinfo"

MICROSOFT_CLIENT_ID = os.getenv('MICROSOFT_CLIENT_ID')
MICROSOFT_CLIENT_SECRET = os.getenv('MICROSOFT_CLIENT_SECRET')
MICROSOFT_TENANT_ID = os.getenv('MICROSOFT_TENANT_ID', 'common')
MICROSOFT_AUTHORIZATION_ENDPOINT = f"https://login.microsoftonline.com/{MICROSOFT_TENANT_ID}/oauth2/v2.0/authorize"
MICROSOFT_TOKEN_ENDPOINT = f"https://login.microsoftonline.com/{MICROSOFT_TENANT_ID}/oauth2/v2.0/token"
MICROSOFT_USERINFO_ENDPOINT = "https://graph.microsoft.com/v1.0/me"

# Parse allowed Microsoft domains from environment variable
ALLOWED_MICROSOFT_DOMAINS = os.getenv('MICROSOFT_ALLOWED_DOMAINS', 'zhp.net.pl,zhp.pl').split(',')

# Authentik OAuth Configuration
AUTHENTIK_CLIENT_ID = os.getenv('AUTHENTIK_CLIENT_ID')
AUTHENTIK_CLIENT_SECRET = os.getenv('AUTHENTIK_CLIENT_SECRET')
AUTHENTIK_BASE_URL = os.getenv('AUTHENTIK_BASE_URL')
if not AUTHENTIK_BASE_URL or AUTHENTIK_BASE_URL == "https://authentik.example.com":
    raise RuntimeError(
        "AUTHENTIK_BASE_URL environment variable must be set to your Authentik instance URL "
        "and must not use the placeholder 'https://authentik.example.com'."
    )
AUTHENTIK_AUTHORIZATION_ENDPOINT = f"{AUTHENTIK_BASE_URL}/application/o/authorize/"
AUTHENTIK_TOKEN_ENDPOINT = f"{AUTHENTIK_BASE_URL}/application/o/token/"
AUTHENTIK_USERINFO_ENDPOINT = f"{AUTHENTIK_BASE_URL}/application/o/userinfo/"


def get_redirect_uri(provider):
    """Generuje redirect URI dla danego providera."""
    base_url = os.getenv('BASE_URL', 'http://localhost:5000')
    return f"{base_url}/auth/{provider}/callback"


# =======================================================================
#                       GOOGLE OAUTH
# =======================================================================

@oauth_bp.route('/google')
def google_login():
    """Inicjuje proces logowania przez Google OAuth."""
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        flash('Google OAuth nie jest skonfigurowany.', 'danger')
        return redirect(url_for('auth.login'))
    
    # Generuj state dla bezpieczeństwa CSRF
    state = secrets.token_urlsafe(32)
    session['oauth_state'] = state
    
    # Zapisz, czy to jest proces linkowania (użytkownik już zalogowany)
    if 'user_id' in session:
        session['oauth_linking'] = True
    
    redirect_uri = get_redirect_uri('google')
    
    client = OAuth2Session(
        GOOGLE_CLIENT_ID,
        redirect_uri=redirect_uri,
        scope='openid email profile'
    )
    
    authorization_url, state = client.create_authorization_url(
        GOOGLE_AUTHORIZATION_ENDPOINT,
        state=state
    )
    
    return redirect(authorization_url)


@oauth_bp.route('/google/callback')
def google_callback():
    """Obsługuje callback z Google OAuth."""
    # Sprawdź state dla ochrony CSRF
    state = request.args.get('state')
    if state != session.get('oauth_state'):
        flash('Błąd weryfikacji stanu OAuth.', 'danger')
        return redirect(url_for('auth.login'))
    
    # Usuń state z sesji
    session.pop('oauth_state', None)
    
    code = request.args.get('code')
    if not code:
        flash('Błąd podczas logowania przez Google.', 'danger')
        return redirect(url_for('auth.login'))
    
    redirect_uri = get_redirect_uri('google')
    
    try:
        client = OAuth2Session(
            GOOGLE_CLIENT_ID,
            redirect_uri=redirect_uri
        )
        
        token = client.fetch_token(
            GOOGLE_TOKEN_ENDPOINT,
            code=code,
            client_secret=GOOGLE_CLIENT_SECRET
        )
        
        # Pobierz informacje o użytkowniku
        resp = client.get(GOOGLE_USERINFO_ENDPOINT)
        user_info = resp.json()
        
        google_id = user_info.get('id')
        email = user_info.get('email')
        given_name = user_info.get('given_name')  # Imię
        family_name = user_info.get('family_name')  # Nazwisko

        if not google_id or not email:
            flash('Nie udało się pobrać informacji o użytkowniku z Google.', 'danger')
            return redirect(url_for('auth.login'))
        
        # Sprawdź, czy to proces linkowania
        if session.get('oauth_linking'):
            session.pop('oauth_linking', None)
            current_user_id = session.get('user_id')
            
            # Sprawdź, czy to konto Google nie jest już powiązane z innym użytkownikiem
            existing_user = get_user_by_google_id(google_id)
            if existing_user and existing_user['id'] != current_user_id:
                flash('To konto Google jest już powiązane z innym użytkownikiem.', 'danger')
                return redirect(url_for('oauth.account'))
            
            # Powiąż konto Google z aktualnym użytkownikiem i zaktualizuj imię/nazwisko
            link_google_account(current_user_id, google_id)
            # Aktualizuj imię i nazwisko jeśli są dostępne
            if given_name or family_name:
                update_user_name(current_user_id, first_name=given_name, last_name=family_name)
            flash('Konto Google zostało pomyślnie powiązane.', 'success')
            return redirect(url_for('oauth.account'))
        
        # Proces logowania
        # Sprawdź, czy użytkownik z tym Google ID już istnieje
        user = get_user_by_google_id(google_id)
        
        if user:
            # Sprawdź, czy konto jest aktywne
            if not user.get('active', True):
                flash('Twoje konto zostało wyłączone. Skontaktuj się z administratorem.', 'danger')
                return redirect(url_for('auth.login'))
            
            # Zaloguj użytkownika
            session['user_id'] = user['id']
            session['is_admin'] = user.get('is_admin', False)
            session['user_role'] = user.get('role', 'admin' if session['is_admin'] else 'reporter')
            session['user_name'] = f"{user.get('first_name', '')} {user.get('last_name', '')}".strip() or user.get('email')
            session['must_change_password'] = bool(user.get('must_change_password', False))
            flash('Pomyślnie zalogowano przez Google!', 'success')
            return redirect(url_for('views.sprzet_list'))
        else:
            # Nowy użytkownik - w tym systemie tylko admin może tworzyć użytkowników
            flash('Nie znaleziono konta powiązanego z tym kontem Google. Poproś administratora o utworzenie konta.', 'warning')
            return redirect(url_for('auth.login'))
    
    except Exception as e:
        # Log the error internally but don't expose details to user
        print(f'Google OAuth error: {str(e)}')
        flash('Wystąpił błąd podczas logowania przez Google.', 'danger')
        return redirect(url_for('auth.login'))


# =======================================================================
#                       MICROSOFT OAUTH
# =======================================================================

@oauth_bp.route('/microsoft')
def microsoft_login():
    """Inicjuje proces logowania przez Microsoft OAuth."""
    if not MICROSOFT_CLIENT_ID or not MICROSOFT_CLIENT_SECRET:
        flash('Microsoft OAuth nie jest skonfigurowany.', 'danger')
        return redirect(url_for('auth.login'))
    
    # Generuj state dla bezpieczeństwa CSRF
    state = secrets.token_urlsafe(32)
    session['oauth_state'] = state
    
    # Zapisz, czy to jest proces linkowania
    if 'user_id' in session:
        session['oauth_linking'] = True
    
    redirect_uri = get_redirect_uri('microsoft')
    
    client = OAuth2Session(
        MICROSOFT_CLIENT_ID,
        redirect_uri=redirect_uri,
        scope='openid email profile User.Read'
    )
    
    authorization_url, state = client.create_authorization_url(
        MICROSOFT_AUTHORIZATION_ENDPOINT,
        state=state
    )
    
    return redirect(authorization_url)


@oauth_bp.route('/microsoft/callback')
def microsoft_callback():
    """Obsługuje callback z Microsoft OAuth."""
    # Sprawdź state dla ochrony CSRF
    state = request.args.get('state')
    if state != session.get('oauth_state'):
        flash('Błąd weryfikacji stanu OAuth.', 'danger')
        return redirect(url_for('auth.login'))
    
    # Usuń state z sesji
    session.pop('oauth_state', None)
    
    code = request.args.get('code')
    if not code:
        flash('Błąd podczas logowania przez Microsoft.', 'danger')
        return redirect(url_for('auth.login'))
    
    redirect_uri = get_redirect_uri('microsoft')
    
    try:
        client = OAuth2Session(
            MICROSOFT_CLIENT_ID,
            redirect_uri=redirect_uri
        )
        
        token = client.fetch_token(
            MICROSOFT_TOKEN_ENDPOINT,
            code=code,
            client_secret=MICROSOFT_CLIENT_SECRET
        )
        
        # Pobierz informacje o użytkowniku
        resp = client.get(MICROSOFT_USERINFO_ENDPOINT)
        user_info = resp.json()
        
        microsoft_id = user_info.get('id')
        email = user_info.get('mail') or user_info.get('userPrincipalName')
        given_name = user_info.get('givenName')  # Imię
        surname = user_info.get('surname')  # Nazwisko

        if not microsoft_id or not email:
            flash('Nie udało się pobrać informacji o użytkowniku z Microsoft.', 'danger')
            return redirect(url_for('auth.login'))
        
        # Sprawdź domenę email (tylko zhp.net.pl i zhp.pl)
        email_domain = email.split('@')[-1].lower()
        if email_domain not in ALLOWED_MICROSOFT_DOMAINS:
            flash(f'Tylko konta z domen {", ".join(ALLOWED_MICROSOFT_DOMAINS)} są dozwolone.', 'danger')
            return redirect(url_for('auth.login'))
        
        # Sprawdź, czy to proces linkowania
        if session.get('oauth_linking'):
            session.pop('oauth_linking', None)
            current_user_id = session.get('user_id')
            
            # Sprawdź, czy to konto Microsoft nie jest już powiązane z innym użytkownikiem
            existing_user = get_user_by_microsoft_id(microsoft_id)
            if existing_user and existing_user['id'] != current_user_id:
                flash('To konto Microsoft jest już powiązane z innym użytkownikiem.', 'danger')
                return redirect(url_for('oauth.account'))
            
            # Powiąż konto Microsoft z aktualnym użytkownikiem i zaktualizuj imię/nazwisko
            link_microsoft_account(current_user_id, microsoft_id)
            # Aktualizuj imię i nazwisko jeśli są dostępne
            if given_name or surname:
                update_user_name(current_user_id, first_name=given_name, last_name=surname)
            flash('Konto Microsoft zostało pomyślnie powiązane.', 'success')
            return redirect(url_for('oauth.account'))
        
        # Proces logowania
        # Sprawdź, czy użytkownik z tym Microsoft ID już istnieje
        user = get_user_by_microsoft_id(microsoft_id)
        
        if user:
            # Sprawdź, czy konto jest aktywne
            if not user.get('active', True):
                flash('Twoje konto zostało wyłączone. Skontaktuj się z administratorem.', 'danger')
                return redirect(url_for('auth.login'))
            
            # Zaloguj użytkownika
            session['user_id'] = user['id']
            session['is_admin'] = user.get('is_admin', False)
            session['user_role'] = user.get('role', 'admin' if session['is_admin'] else 'reporter')
            session['user_name'] = f"{user.get('first_name', '')} {user.get('last_name', '')}".strip() or user.get('email')
            session['must_change_password'] = bool(user.get('must_change_password', False))
            flash('Pomyślnie zalogowano przez Microsoft!', 'success')
            return redirect(url_for('views.sprzet_list'))
        else:
            # Nowy użytkownik - w tym systemie tylko admin może tworzyć użytkowników
            flash('Nie znaleziono konta powiązanego z tym kontem Microsoft. Poproś administratora o utworzenie konta.', 'warning')
            return redirect(url_for('auth.login'))
    
    except Exception as e:
        # Log the error internally but don't expose details to user
        print(f'Microsoft OAuth error: {str(e)}')
        flash('Wystąpił błąd podczas logowania przez Microsoft.', 'danger')
        return redirect(url_for('auth.login'))


# =======================================================================
#                       AUTHENTIK OAUTH
# =======================================================================

@oauth_bp.route('/authentik')
def authentik_login():
    """Inicjuje proces logowania przez Authentik OAuth."""
    if not AUTHENTIK_CLIENT_ID or not AUTHENTIK_CLIENT_SECRET:
        flash('Authentik OAuth nie jest skonfigurowany.', 'danger')
        return redirect(url_for('auth.login'))

    # Generuj state dla bezpieczeństwa CSRF
    state = secrets.token_urlsafe(32)
    session['oauth_state'] = state

    # Zapisz, czy to jest proces linkowania
    if 'user_id' in session:
        session['oauth_linking'] = True

    redirect_uri = get_redirect_uri('authentik')

    client = OAuth2Session(
        AUTHENTIK_CLIENT_ID,
        redirect_uri=redirect_uri,
        scope='openid email profile'
    )

    authorization_url, state = client.create_authorization_url(
        AUTHENTIK_AUTHORIZATION_ENDPOINT,
        state=state
    )

    return redirect(authorization_url)


@oauth_bp.route('/authentik/callback')
def authentik_callback():
    """Obsługuje callback z Authentik OAuth."""
    # Sprawdź state dla ochrony CSRF
    state = request.args.get('state')
    if state != session.get('oauth_state'):
        flash('Błąd weryfikacji stanu OAuth.', 'danger')
        return redirect(url_for('auth.login'))

    # Usuń state z sesji
    session.pop('oauth_state', None)

    code = request.args.get('code')
    if not code:
        flash('Błąd podczas logowania przez Authentik.', 'danger')
        return redirect(url_for('auth.login'))

    redirect_uri = get_redirect_uri('authentik')

    try:
        client = OAuth2Session(
            AUTHENTIK_CLIENT_ID,
            redirect_uri=redirect_uri
        )

        client.fetch_token(
            AUTHENTIK_TOKEN_ENDPOINT,
            code=code,
            client_secret=AUTHENTIK_CLIENT_SECRET
        )

        # Pobierz informacje o użytkowniku
        resp = client.get(AUTHENTIK_USERINFO_ENDPOINT)
        user_info = resp.json()

        authentik_id = user_info.get('sub')  # Authentik używa 'sub' jako ID
        email = user_info.get('email')
        given_name = user_info.get('given_name') or (user_info.get('name', '').split()[0] if user_info.get('name') else None)
        family_name = user_info.get('family_name') or (user_info.get('name', '').split()[-1] if user_info.get('name') and len(user_info.get('name', '').split()) > 1 else None)

        if not authentik_id or not email:
            flash('Nie udało się pobrać informacji o użytkowniku z Authentik.', 'danger')
            return redirect(url_for('auth.login'))

        # Sprawdź, czy to proces linkowania
        if session.get('oauth_linking'):
            session.pop('oauth_linking', None)
            current_user_id = session.get('user_id')

            # Sprawdź, czy to konto Authentik nie jest już powiązane z innym użytkownikiem
            existing_user = get_user_by_authentik_id(authentik_id)
            if existing_user and existing_user['id'] != current_user_id:
                flash('To konto Authentik jest już powiązane z innym użytkownikiem.', 'danger')
                return redirect(url_for('oauth.account'))

            # Powiąż konto Authentik z aktualnym użytkownikiem i zaktualizuj imię/nazwisko
            link_authentik_account(current_user_id, authentik_id)
            # Aktualizuj imię i nazwisko jeśli są dostępne
            if given_name or family_name:
                update_user_name(current_user_id, first_name=given_name, last_name=family_name)
            flash('Konto Authentik zostało pomyślnie powiązane.', 'success')
            return redirect(url_for('oauth.account'))

        # Proces logowania
        # Sprawdź, czy użytkownik z tym Authentik ID już istnieje
        user = get_user_by_authentik_id(authentik_id)

        if user:
            # Sprawdź, czy konto jest aktywne
            if not user.get('active', True):
                flash('Twoje konto zostało wyłączone. Skontaktuj się z administratorem.', 'danger')
                return redirect(url_for('auth.login'))

            # Zaloguj użytkownika
            session['user_id'] = user['id']
            session['is_admin'] = user.get('is_admin', False)
            session['user_role'] = user.get('role', 'admin' if session['is_admin'] else 'reporter')
            session['user_name'] = f"{user.get('first_name', '')} {user.get('last_name', '')}".strip() or user.get('email')
            session['must_change_password'] = bool(user.get('must_change_password', False))
            flash('Pomyślnie zalogowano przez Authentik!', 'success')
            return redirect(url_for('views.sprzet_list'))
        else:
            # Nowy użytkownik - w tym systemie tylko admin może tworzyć użytkowników
            flash('Nie znaleziono konta powiązanego z tym kontem Authentik. Poproś administratora o utworzenie konta.', 'warning')
            return redirect(url_for('auth.login'))

    except Exception as e:
        # Log the error internally but don't expose details to user
        print(f'Authentik OAuth error: {str(e)}')
        flash('Wystąpił błąd podczas logowania przez Authentik.', 'danger')
        return redirect(url_for('auth.login'))


# =======================================================================
#                       ACCOUNT MANAGEMENT
# =======================================================================

@oauth_bp.route('/account')
@login_required
def account():
    """Wyświetla panel zarządzania kontem użytkownika."""
    user_id = session.get('user_id')
    user = get_user_by_uid(user_id)
    
    if not user:
        flash('Nie znaleziono danych użytkownika.', 'danger')
        return redirect(url_for('views.sprzet_list'))
    
    try:
        firebase_user = firebase_auth.get_user(user_id)
        user['has_password_provider'] = any(
            provider.provider_id == 'password'
            for provider in (firebase_user.provider_data or [])
        )
    except Exception:
        current_app.logger.exception('Nie udało się sprawdzić metod logowania użytkownika.')
        user['has_password_provider'] = True

    logs = get_logs_by_user(user_id)
    return render_template('account.html', user=user, logs=logs)


@oauth_bp.route('/account/unlink/google', methods=['POST'])
@login_required
def unlink_google():
    """Rozłącza konto Google od konta użytkownika."""
    if not validate_csrf_token():
        return redirect(url_for('oauth.account'))
    
    user_id = session.get('user_id')
    user = get_user_by_uid(user_id)
    
    if not user or not user.get('google_id'):
        flash('Brak powiązanego konta Google.', 'warning')
        return redirect(url_for('oauth.account'))
    
    unlink_google_account(user_id)
    flash('Konto Google zostało rozłączone.', 'success')
    return redirect(url_for('oauth.account'))


@oauth_bp.route('/account/unlink/microsoft', methods=['POST'])
@login_required
def unlink_microsoft():
    """Rozłącza konto Microsoft od konta użytkownika."""
    if not validate_csrf_token():
        return redirect(url_for('oauth.account'))
    
    user_id = session.get('user_id')
    user = get_user_by_uid(user_id)
    
    if not user or not user.get('microsoft_id'):
        flash('Brak powiązanego konta Microsoft.', 'warning')
        return redirect(url_for('oauth.account'))
    
    unlink_microsoft_account(user_id)
    flash('Konto Microsoft zostało rozłączone.', 'success')
    return redirect(url_for('oauth.account'))


@oauth_bp.route('/account/unlink/authentik', methods=['POST'])
@login_required
def unlink_authentik():
    """Rozłącza konto Authentik od konta użytkownika."""
    if not validate_csrf_token():
        return redirect(url_for('oauth.account'))

    user_id = session.get('user_id')
    user = get_user_by_uid(user_id)

    if not user or not user.get('authentik_id'):
        flash('Brak powiązanego konta Authentik.', 'warning')
        return redirect(url_for('oauth.account'))

    unlink_authentik_account(user_id)
    flash('Konto Authentik zostało rozłączone.', 'success')
    return redirect(url_for('oauth.account'))


@oauth_bp.route('/account/change-email', methods=['POST'])
@login_required
def change_email():
    """Zmienia email użytkownika."""
    if not validate_csrf_token():
        return redirect(url_for('oauth.account'))

    user_id = session.get('user_id')
    new_email = request.form.get('new_email', '').strip()
    password = request.form.get('password', '').strip()

    if not new_email:
        flash('Nowy email jest wymagany.', 'danger')
        return redirect(url_for('oauth.account'))

    try:
        # Najpierw zweryfikuj hasło użytkownika
        user = get_user_by_uid(user_id)
        auth_url = f"https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key={GOOGLE_API_KEY}"

        response = requests.post(auth_url, json={
            'email': user.get('email'),
            'password': password,
            'returnSecureToken': True
        })

        if response.status_code != 200:
            flash('Nieprawidłowe hasło. Nie można zmienić emaila.', 'danger')
            return redirect(url_for('oauth.account'))

        # Zaktualizuj email w Firebase Auth
        firebase_auth.update_user(user_id, email=new_email)

        # Zaktualizuj email w Firestore
        from .db_users import update_user_email
        update_user_email(user_id, new_email)

        flash(f'Email został pomyślnie zmieniony na {new_email}.', 'success')

    except firebase_auth.EmailAlreadyExistsError:
        flash('Ten adres email jest już używany przez inne konto.', 'danger')
    except Exception as e:
        flash(f'Wystąpił błąd podczas zmiany emaila: {str(e)}', 'danger')

    return redirect(url_for('oauth.account'))


@oauth_bp.route('/account/change-password', methods=['POST'])
@full_login_required
def change_password():
    """Zmienia hasło użytkownika."""
    if not validate_csrf_token():
        return redirect(url_for('oauth.account'))

    user_id = session.get('user_id')
    current_password = request.form.get('current_password', '')
    new_password = request.form.get('new_password', '')
    confirm_password = request.form.get('confirm_password', '')

    if not new_password or not confirm_password:
        flash('Podaj nowe hasło i jego potwierdzenie.', 'danger')
        return redirect(url_for('oauth.account'))

    if new_password != confirm_password:
        flash('Nowe hasła nie pasują do siebie.', 'danger')
        return redirect(url_for('oauth.account'))

    if new_password == current_password:
        flash('Nowe hasło musi różnić się od obecnego hasła.', 'danger')
        return redirect(url_for('oauth.account'))

    policy_error = password_policy_error(new_password)
    if policy_error:
        flash(policy_error, 'danger')
        return redirect(url_for('oauth.account'))

    try:
        user = get_user_by_uid(user_id)
        if not user:
            flash('Nie znaleziono danych użytkownika.', 'danger')
            return redirect(url_for('auth.login'))
        firebase_user = firebase_auth.get_user(user_id)
        has_password_provider = any(
            provider.provider_id == 'password'
            for provider in (firebase_user.provider_data or [])
        )
        if has_password_provider and not session.get('must_change_password'):
            if not current_password:
                flash('Podaj obecne hasło.', 'danger')
                return redirect(url_for('oauth.account'))
            auth_url = f"https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key={GOOGLE_API_KEY}"
            response = requests.post(auth_url, json={
                'email': user.get('email'),
                'password': current_password,
                'returnSecureToken': True
            }, timeout=15)

            if response.status_code != 200:
                flash('Nieprawidłowe obecne hasło.', 'danger')
                return redirect(url_for('oauth.account'))

        # Zaktualizuj hasło w Firebase Auth
        firebase_auth.update_user(user_id, password=new_password)
        update_user(user_id, must_change_password=False)
        session['must_change_password'] = False

        flash('Hasło zostało pomyślnie zmienione.', 'success')

    except Exception as e:
        flash(f'Wystąpił błąd podczas zmiany hasła: {str(e)}', 'danger')

    return redirect(url_for('oauth.account'))


@oauth_bp.route('/account/update-name', methods=['POST'])
@login_required
def update_name():
    """Aktualizuje imię i nazwisko użytkownika."""
    if not validate_csrf_token():
        return redirect(url_for('oauth.account'))

    user_id = session.get('user_id')
    first_name = request.form.get('first_name', '').strip()
    last_name = request.form.get('last_name', '').strip()

    try:
        # Aktualizuj imię i nazwisko w Firestore
        update_user_name(user_id, first_name=first_name or None, last_name=last_name or None)
        flash('Imię i nazwisko zostały zaktualizowane.', 'success')
    except Exception as e:
        flash(f'Wystąpił błąd podczas aktualizacji danych: {str(e)}', 'danger')

    return redirect(url_for('oauth.account'))
