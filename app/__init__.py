from flask import Flask, request
from flask_wtf.csrf import generate_csrf
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager
from dotenv import load_dotenv
import os
import logging

load_dotenv()

db = SQLAlchemy()
login_manager = LoginManager()

def create_app(test_config=None):
    # Позволяет запускать тестовую копию с отдельной папкой instance и базой данных.
    # По умолчанию поведение production-приложения остаётся прежним.
    test_config = dict(test_config or {})
    configured_instance_path = test_config.pop('INSTANCE_PATH', None)
    flask_kwargs = {
        'template_folder': '../templates',
        'static_folder': '../static',
    }
    if configured_instance_path:
        flask_kwargs['instance_path'] = os.path.abspath(configured_instance_path)
    app = Flask(__name__, **flask_kwargs)
    app.config['SECRET_KEY'] = os.getenv('SECRET_KEY', 'dev-key')
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///../instance/test_runner.db'
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    # A dedicated Fernet key is required for any future secret test data.
    # It must be configured separately from Flask's session SECRET_KEY.
    app.config['TEST_DATA_ENCRYPTION_KEY'] = os.getenv('TEST_DATA_ENCRYPTION_KEY', '')
    # Ограничиваем общий размер запроса с изображениями, чтобы избежать чрезмерной загрузки памяти.
    app.config['MAX_CONTENT_LENGTH'] = 30 * 1024 * 1024
    app.config.update(test_config)

    if app.config.get('DEMO_MODE', False):
        # Public demo must fail closed unless it has an explicitly separate,
        # absolute SQLite database and an isolated instance directory.
        from sqlalchemy.engine import make_url
        demo_database_url = app.config.get('DEMO_DATABASE_URL')
        if not configured_instance_path or not os.path.isabs(configured_instance_path):
            raise RuntimeError('DEMO_MODE requires an explicit absolute INSTANCE_PATH')
        if not demo_database_url or demo_database_url != app.config.get('SQLALCHEMY_DATABASE_URI'):
            raise RuntimeError('DEMO_MODE requires DEMO_DATABASE_URL to match SQLALCHEMY_DATABASE_URI')
        parsed_demo_url = make_url(demo_database_url)
        if (parsed_demo_url.get_backend_name() != 'sqlite' or not parsed_demo_url.database
                or not os.path.isabs(parsed_demo_url.database)):
            raise RuntimeError('DEMO_MODE requires an absolute SQLite database path')
        if not app.config.get('TESTING') and len(str(app.config.get('SECRET_KEY') or '')) < 32:
            raise RuntimeError('DEMO_MODE requires a dedicated SECRET_KEY of at least 32 characters')

        trusted_proxy_count = app.config.get('DEMO_TRUSTED_PROXY_COUNT', os.getenv('DEMO_TRUSTED_PROXY_COUNT', '0'))
        try:
            trusted_proxy_count = int(trusted_proxy_count)
        except (TypeError, ValueError):
            trusted_proxy_count = 0
        if not app.config.get('TESTING') and not 1 <= trusted_proxy_count <= 3:
            raise RuntimeError('DEMO_MODE requires DEMO_TRUSTED_PROXY_COUNT between 1 and 3')
        if not app.config.get('TESTING'):
            from werkzeug.middleware.proxy_fix import ProxyFix
            app.wsgi_app = ProxyFix(
                app.wsgi_app,
                x_for=trusted_proxy_count,
                x_proto=trusted_proxy_count,
            )

        # Require a known production database path so a misconfigured demo
        # service cannot accidentally open the live database or its storage.
        from pathlib import Path
        production_database_path = app.config.get('PRODUCTION_DATABASE_PATH') or os.getenv('PRODUCTION_DATABASE_PATH', '')
        if not production_database_path or not os.path.isabs(production_database_path):
            raise RuntimeError('DEMO_MODE requires an absolute PRODUCTION_DATABASE_PATH for isolation checks')
        production_parent = Path(production_database_path).resolve().parent
        demo_parent = Path(parsed_demo_url.database).resolve().parent
        demo_instance = Path(app.instance_path).resolve()

        def paths_overlap(first, second):
            return first == second or first in second.parents or second in first.parents

        if paths_overlap(demo_parent, production_parent):
            raise RuntimeError('DEMO_MODE database storage must be separate from production storage')
        if paths_overlap(demo_instance, production_parent):
            raise RuntimeError('DEMO_MODE instance storage must be separate from production storage')

        from datetime import timedelta
        app.config.update(
            MAX_CONTENT_LENGTH=5 * 1024 * 1024,
            # Keep Secure cookies in every real demo deployment. Flask's
            # test client uses an in-process test transport, so allow its
            # cookie jar to exercise the same session flow under TESTING.
            SESSION_COOKIE_SECURE=not bool(app.config.get('TESTING', False)),
            SESSION_COOKIE_HTTPONLY=True,
            SESSION_COOKIE_SAMESITE='Lax',
            PERMANENT_SESSION_LIFETIME=timedelta(minutes=30),
            SESSION_REFRESH_EACH_REQUEST=False,
        )

    if not os.getenv('SECRET_KEY') or os.getenv('SECRET_KEY') == 'dev-key':
        app.logger.warning('SECRET_KEY is missing or using the development fallback')
    os.makedirs(app.instance_path, exist_ok=True)
    from logging.handlers import RotatingFileHandler
    error_log_path = os.path.join(app.instance_path, 'admin-errors.log')
    if not any(getattr(handler, 'baseFilename', None) == error_log_path for handler in app.logger.handlers):
        handler = RotatingFileHandler(error_log_path, maxBytes=1_000_000, backupCount=3, encoding='utf-8')
        handler.setLevel(logging.ERROR)
        handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
        app.logger.addHandler(handler)
    app.logger.setLevel(logging.INFO)

    db.init_app(app)
    login_manager.init_app(app)
    login_manager.login_view = 'auth.login'
    login_manager.login_message = 'Пожалуйста, войдите для доступа.'

    from .auth import auth_bp
    from .routes import main_bp
    app.register_blueprint(auth_bp, url_prefix='/auth')
    app.register_blueprint(main_bp)
    from .support_bot import support_bp
    app.register_blueprint(support_bp)
    from .support_routes import support_bp as user_support_bp
    app.register_blueprint(user_support_bp)
    from .api import api_bp
    app.register_blueprint(api_bp)
    from .admin_routes import admin_bp
    app.register_blueprint(admin_bp)
    from .ai.routes import ai_bp
    app.register_blueprint(ai_bp)
    from .ai.automation_routes import automation_ai_bp
    app.register_blueprint(automation_ai_bp)
    from .ai.credential_routes import ai_credentials_bp
    app.register_blueprint(ai_credentials_bp)
    app.config.setdefault('AI_CREDENTIAL_ENCRYPTION_KEY', os.getenv('AI_CREDENTIAL_ENCRYPTION_KEY', ''))
    app.config.setdefault('PUBLIC_DEMO_URL', os.getenv('PUBLIC_DEMO_URL', ''))
    app.config.setdefault('PUBLIC_APP_LOGIN_URL', os.getenv('PUBLIC_APP_LOGIN_URL', 'https://testrun.pro/auth/login'))
    app.config.setdefault('PUBLIC_APP_REGISTER_URL', os.getenv('PUBLIC_APP_REGISTER_URL', 'https://testrun.pro/auth/register'))

    if app.config.get('DEMO_MODE', False):
        from .demo_routes import demo_bp
        app.register_blueprint(demo_bp)

    # This guard is activated only by an explicitly isolated demo deployment.
    # Production behavior is unchanged unless DEMO_MODE=True is configured.
    if app.config.get('DEMO_MODE', False):
        from flask import abort
        from .demo_mode import demo_request_has_uploads, demo_request_is_blocked, demo_upload_rejection_reason

        from flask import session
        from flask_login import current_user, logout_user
        from .demo_sessions import get_active_demo_session

        @app.before_request
        def restrict_public_demo_routes():
            endpoint = request.endpoint
            if demo_request_is_blocked(endpoint, request.path, request.method):
                abort(404)
            # Only small screenshot uploads on a test-run submission are allowed.
            # Other upload endpoints remain unavailable in the public demo.
            if demo_request_has_uploads(request.files):
                rejection = demo_upload_rejection_reason(request.files, endpoint)
                if rejection:
                    app.logger.warning("Public demo upload rejected: endpoint=%s reason=%s", endpoint, rejection)
                    abort(404)

            # Password-based login is not available in a public demo. Every
            # authenticated request must carry a live, server-validated token.
            if endpoint == 'auth.login':
                return redirect(url_for('main.index'))

            if current_user.is_authenticated:
                raw_token = session.get('demo_token')
                active = get_active_demo_session(raw_token)
                if not active or str(active.user_id) != str(session.get('_user_id', '')):
                    logout_user()
                    session.clear()
                    if endpoint not in {'main.index', 'demo.start', 'demo.enter'}:
                        flash('Демо-сессия завершилась. Запустите демо ещё раз.', 'info')
                        return redirect(url_for('main.index'))
            elif session.get('demo_token'):
                session.clear()

        @app.after_request
        def prevent_demo_response_caching(response):
            response.headers['Cache-Control'] = 'no-store, private'
            response.headers['Pragma'] = 'no-cache'
            return response

    @app.context_processor
    def inject_csrf_token():
        return {'csrf_token': generate_csrf}

    @app.context_processor
    def inject_admin_context():
        from flask_login import current_user
        expected = os.getenv('ADMIN_EMAIL', '').strip().lower()
        return {
            'admin_email': expected,
            'is_site_admin': bool(expected and current_user.is_authenticated and current_user.email.strip().lower() == expected),
        }

    from flask_login import current_user, logout_user
    from flask import flash, redirect, url_for

    @app.before_request
    def reject_blocked_sessions():
        if current_user.is_authenticated and getattr(current_user, 'is_deleted', False):
            logout_user()
            flash('Этот аккаунт удалён. Обратитесь к администратору.', 'danger')
            return redirect(url_for('auth.login'))
        if current_user.is_authenticated and getattr(current_user, 'is_blocked_now', False):
            logout_user()
            flash('Доступ к аккаунту временно ограничен.', 'danger')
            return redirect(url_for('auth.login'))

    @app.errorhandler(Exception)
    def log_unhandled_error(error):
        from werkzeug.exceptions import HTTPException
        if isinstance(error, HTTPException):
            return error
        app.logger.exception('Unhandled application error at endpoint %s', request.endpoint or 'unknown')
        try:
            from .models import AppErrorLog
            user_id = current_user.id if current_user.is_authenticated else None
            db.session.add(AppErrorLog(endpoint=(request.endpoint or '')[:200], method=request.method[:10], error_type=type(error).__name__[:120], user_id=user_id))
            db.session.commit()
        except Exception:
            db.session.rollback()
            app.logger.exception('Could not persist application error record')
        return 'Внутренняя ошибка сервера. Попробуйте позже.', 500

    if os.getenv('SKIP_DB_CREATE_ALL') != '1' and not app.config.get('SKIP_DB_CREATE_ALL', False):
        with app.app_context():
            db.create_all()

    return app
