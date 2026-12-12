from flask import Flask, session
from firebase_admin import credentials, initialize_app, firestore, _apps
from werkzeug.middleware.proxy_fix import ProxyFix
import os
import secrets

# Load .env (development/local) early so the app behaves the same under gunicorn and flask.
# Prefer app/.env if present, otherwise fall back to repo-root .env.
try:
    from dotenv import load_dotenv

    here = os.path.dirname(os.path.abspath(__file__))
    app_dir = os.path.dirname(here)  # .../app
    repo_root = os.path.dirname(app_dir)

    # 1) app/.env
    load_dotenv(os.path.join(app_dir, '.env'), override=False)
    # 2) repo root .env
    load_dotenv(os.path.join(repo_root, '.env'), override=True)
except Exception:
    # dotenv is optional in production; ignore if missing
    pass

GOOGLE_API_KEY = os.getenv('GOOGLE_API_KEY')
GOOGLE_MAPS_API_KEY = os.getenv('GOOGLE_MAPS_API_KEY')
GOOGLE_PROJECT_ID = os.getenv('GOOGLE_PROJECT_ID')
GOOGLE_CLOUD_STORAGE_BUCKET_NAME = os.getenv('GOOGLE_CLOUD_STORAGE_BUCKET_NAME')


def generate_csrf_token():
    """Generuje token CSRF dla sesji."""
    if '_csrf_token' not in session:
        session['_csrf_token'] = secrets.token_hex(32)
    return session['_csrf_token']


def get_firestore_client():
    """Zwraca klienta Firestore."""
    return firestore.client()


def _init_firebase_admin():
    """Inicjalizuje Firebase Admin w sposób przyjazny dla localhost/Docker.

    Preferuje service account JSON (GOOGLE_APPLICATION_CREDENTIALS), bo ADC na
    środowiskach bez metadata server potrafi kończyć się długim timeoutem.
    """
    if _apps:
        return

    cred_path = os.getenv('GOOGLE_APPLICATION_CREDENTIALS')
    try:
        if cred_path and os.path.exists(cred_path):
            cred = credentials.Certificate(cred_path)
            initialize_app(cred, {'projectId': GOOGLE_PROJECT_ID} if GOOGLE_PROJECT_ID else {})
            return

        # Fallback: Application Default Credentials
        cred = credentials.ApplicationDefault()
        initialize_app(cred, {'projectId': GOOGLE_PROJECT_ID} if GOOGLE_PROJECT_ID else {})
    except Exception as e:
        # Nie wywalamy aplikacji przy starcie, ale logujemy ostrzeżenie.
        print(f"Firebase initialization warning: {e}")


def _is_truthy(value: str | None) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def create_app():
    template_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'templates')
    app = Flask("SzalasApp", template_folder=template_dir)
    app.secret_key = os.getenv('SECRET_KEY')

    # Konfiguracja dla reverse proxy (Nginx Proxy Manager, etc.)
    # To pozwala Flask prawidłowo rozpoznać prawdziwy adres IP klienta
    # oraz schemat protokołu (http/https) za proxy
    use_proxy_fix = _is_truthy(os.getenv('USE_PROXY_FIX', 'True'))
    if use_proxy_fix:
        app.wsgi_app = ProxyFix(
            app.wsgi_app,
            x_for=1,        # X-Forwarded-For (adres IP klienta)
            x_proto=1,      # X-Forwarded-Proto (http/https)
            x_host=1,       # X-Forwarded-Host (domena)
            x_prefix=1      # X-Forwarded-Prefix (prefix URL)
        )
        app.logger.info("ProxyFix middleware enabled for reverse proxy support")

    # Konfiguracja bezpiecznych cookies dla HTTPS
    preferred_scheme = os.getenv('PREFERRED_URL_SCHEME', 'http')
    if preferred_scheme == 'https':
        app.config['SESSION_COOKIE_SECURE'] = True  # Cookie tylko przez HTTPS
        app.config['SESSION_COOKIE_HTTPONLY'] = True  # Brak dostępu z JavaScript
        app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'  # CSRF protection
        app.logger.info("Secure cookies enabled for HTTPS")

    @app.context_processor
    def inject_vars():
        user_role = session.get('user_role')

        # Allowed hosts for QR scans: derived from QR_URL (.env)
        qr_allowed_hosts: list[str] = []
        try:
            from urllib.parse import urlparse
            qr_env = (os.getenv('QR_URL') or '').strip()
            if qr_env:
                parsed = urlparse(qr_env)
                if parsed.hostname:
                    qr_allowed_hosts.append(parsed.hostname.lower())
        except Exception:
            qr_allowed_hosts = []
        if '200wdhigz.github.io' not in qr_allowed_hosts:
            qr_allowed_hosts.append('200wdhigz.github.io')

        return dict(
            is_debug=app.debug,
            IS_LOGGED_IN=('user_id' in session or session.get('is_pin_authenticated')),
            IS_PIN_AUTH=bool(session.get('is_pin_authenticated')),
            IS_ADMIN=('user_id' in session and user_role == 'admin'),
            IS_QUARTERMASTER=('user_id' in session and user_role in ['quartermaster', 'admin']),
            USER_ROLE=user_role,
            csrf_token=generate_csrf_token,
            hasattr=hasattr,
            QR_ALLOWED_HOSTS=qr_allowed_hosts,
            GOOGLE_MAPS_API_KEY=GOOGLE_MAPS_API_KEY,
        )

    _init_firebase_admin()

    from .views import views_bp
    from .auth import auth_bp
    from .oauth import oauth_bp
    from .admin import admin_bp
    app.register_blueprint(views_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(oauth_bp)
    app.register_blueprint(admin_bp)

    # Seed domyślnych osiągnięć (gdy kolekcja pusta); best-effort, brak twardego błędu przy starcie
    try:
        from .achievements_service import ensure_seeded as _ensure_achievements_seeded
        _ensure_achievements_seeded()
    except Exception as _seed_err:
        app.logger.warning(f"Achievements seed skipped: {_seed_err}")

    @app.route('/health')
    def health_check():
        """Health check endpoint.

        Domyślnie jest to **liveness** (czy aplikacja działa) i zwraca 200 nawet
        bez połączenia do Firestore (np. lokalnie / w CI bez credentials).

        Jeśli chcesz wymusić sprawdzenie zależności (readiness), ustaw:
        HEALTHCHECK_STRICT=true

        Endpoint uruchamia też sprawdzenie rotacji PIN-u (rotate_pin_if_due),
        dzięki czemu PIN może być rotowany co 5 minut na bazie ping-ów.
        """
        strict = _is_truthy(os.getenv("HEALTHCHECK_STRICT"))
        try:
            if strict:
                if not _apps:
                    raise RuntimeError("Firebase Admin not initialized")
                firestore.client()

            # Sprawdź i wykonaj rotację PIN-u jeśli to wymagane.
            # Błąd rotacji (np. brak Firebase) nie powinien psuć liveness.
            try:
                from .auth import rotate_pin_if_due
                rotate_pin_if_due()
            except Exception as pin_err:
                if strict:
                    # W trybie strict błąd rotacji może maskować problemy z dostępem do Firestore.
                    raise
                app.logger.warning(f"PIN rotation check failed (non-fatal): {pin_err}")

            return {
                'status': 'healthy',
                'service': 'SzalasApp',
                'firebase_initialized': bool(_apps),
                'strict': strict,
            }, 200
        except Exception as e:
            # Nie ujawniamy szczegółów wyjątku w odpowiedzi HTTP (info leakage)
            app.logger.error(f"Health check failed: {e}")
            return {
                'status': 'unhealthy',
                'service': 'SzalasApp',
                'firebase_initialized': bool(_apps),
                'strict': strict,
                'error': 'internal error'
            }, 503

    @app.route('/.well-known/<path:filename>')
    def well_known(filename):
        """Serves .well-known files."""
        return app.send_static_file(os.path.join('.well-known', filename))

    @app.route('/service-worker.js')
    def service_worker():
        """Serves the service worker from root path with correct MIME type."""
        from flask import send_from_directory
        response = send_from_directory('static', 'service-worker.js')
        response.headers['Content-Type'] = 'application/javascript'
        response.headers['Service-Worker-Allowed'] = '/'
        return response

    @app.route('/manifest.json')
    def manifest():
        """Serves the PWA manifest with correct MIME type."""
        from flask import send_from_directory
        response = send_from_directory('static', 'manifest.json')
        response.headers['Content-Type'] = 'application/manifest+json'
        return response

    return app
