"""HTTP entry point for isolated public demo sessions."""

import hashlib
import hmac
from datetime import datetime, timedelta

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, session, url_for
from werkzeug.exceptions import HTTPException
from flask_login import login_required, login_user, logout_user
from flask_wtf.csrf import validate_csrf, ValidationError
from sqlalchemy import func

from app import db
from app.demo_sessions import create_demo_identity
from app.models import DemoStartAttempt, Project, TestCase, TestStep, TestRun, StepRun

demo_bp = Blueprint("demo", __name__)

WINDOW = timedelta(hours=1)
PER_IP_LIMIT = 5
GLOBAL_LIMIT = 100


def _source_digest(address):
    secret = str(current_app.config["SECRET_KEY"]).encode("utf-8")
    return hmac.new(secret, (address or "unknown").encode("utf-8"), hashlib.sha256).hexdigest()


def _check_start_limit():
    now = datetime.utcnow()
    cutoff = now - WINDOW
    db.session.query(DemoStartAttempt).filter(
        DemoStartAttempt.created_at < cutoff
    ).delete(synchronize_session=False)

    total = db.session.query(func.count(DemoStartAttempt.id)).filter(
        DemoStartAttempt.created_at >= cutoff
    ).scalar() or 0
    digest = _source_digest(request.remote_addr)
    per_ip = db.session.query(func.count(DemoStartAttempt.id)).filter(
        DemoStartAttempt.source_hash == digest,
        DemoStartAttempt.created_at >= cutoff,
    ).scalar() or 0

    if total >= GLOBAL_LIMIT or per_ip >= PER_IP_LIMIT:
        db.session.rollback()
        abort(429, description="Слишком много запусков демо. Попробуйте позже.")

    db.session.add(DemoStartAttempt(source_hash=digest, created_at=now))
    db.session.commit()


def _seed_example(user_id):
    project = Project(name="Демонстрационный проект: интернет-магазин", user_id=user_id)
    db.session.add(project)
    db.session.flush()

    case = TestCase(
        title="Авторизация зарегистрированного пользователя",
        precondition="Пользователь зарегистрирован. Страница входа доступна.",
        steps="Открыть страницу входа\nВвести корректный email\nВвести корректный пароль\nНажать «Войти»",
        expected_result="Пользователь успешно авторизован и попадает в личный кабинет.",
        project_id=project.id,
    )
    db.session.add(case)
    db.session.flush()
    steps = [
        TestStep(test_case_id=case.id, position=1, action="Открыть страницу входа", expected_result="Отображается форма входа"),
        TestStep(test_case_id=case.id, position=2, action="Ввести корректные учётные данные", expected_result="Поля заполнены"),
        TestStep(test_case_id=case.id, position=3, action="Нажать «Войти»", expected_result="Открывается личный кабинет"),
    ]
    db.session.add_all(steps)
    db.session.flush()

    # Give every new demo visitor meaningful dashboard data for all status filters.
    demo_runs = [
        ("PASS", "Демонстрационный успешный прогон", 2, ["PASS", "PASS", "PASS"]),
        ("FAIL", "Демонстрационный прогон с ошибкой", 1, ["PASS", "FAIL", "PASS"]),
        ("SKIP", "Демонстрационный частично пропущенный прогон", 0, ["PASS", "SKIP", "SKIP"]),
    ]
    for overall_status, comment, days_ago, step_statuses in demo_runs:
        run = TestRun(
            status=overall_status,
            comment=comment,
            timestamp=datetime.utcnow() - timedelta(days=days_ago),
            test_case_id=case.id,
            user_id=user_id,
            source="manual",
            duration_ms=4200,
        )
        db.session.add(run)
        db.session.flush()
        for step, step_status in zip(steps, step_statuses):
            db.session.add(StepRun(
                test_run_id=run.id,
                test_step_id=step.id,
                status=step_status,
                step_text=step.action,
                expected_result=step.expected_result or "",
                actual_result=(
                    "Результат соответствует ожиданию"
                    if step_status == "PASS"
                    else "Требуется дополнительная проверка"
                    if step_status == "SKIP"
                    else "Форма не отправилась после нажатия кнопки"
                ),
            ))



@demo_bp.route("/demo/support-info", methods=["GET"])
@login_required
def support_info():
    """Explain that support tickets are unavailable in the public demo."""
    if not current_app.config.get("DEMO_MODE", False):
        abort(404)
    return render_template("demo_support_info.html")


@demo_bp.route("/demo/feature-info/<feature>", methods=["GET"])
@login_required
def feature_info(feature):
    """Show safe read-only explanations for features disabled in the public demo."""
    if not current_app.config.get("DEMO_MODE", False):
        abort(404)

    features = {
        "api-tokens": {
            "icon": "🔑",
            "title": "API-токены",
            "description": "API-токены позволяют внешним системам и автотестам безопасно передавать результаты проверок в TestRun.",
            "points": [
                "Создание отдельных токенов для интеграций.",
                "Управление доступом и разрешениями.",
                "Отзыв токена, когда интеграция больше не нужна.",
            ],
            "notice": "В публичном демо создание и управление API-токенами отключены. В полной версии раздел доступен владельцу аккаунта.",
        },
        "ai-credentials": {
            "icon": "✦",
            "title": "Настройка AI-ключа",
            "description": "TestRun может использовать ваш собственный ключ Yandex AI Studio для подготовки черновиков тест-кейсов и автотестов.",
            "points": [
                "Вы сами подключаете ключ и Folder ID.",
                "Ключ хранится в зашифрованном виде.",
                "Сохранение ключа не запускает платный запрос.",
                "Каждый запрос требует отдельного подтверждения и оплачивается на вашем аккаунте провайдера.",
            ],
            "notice": "В публичном демо подключение ключей и генерация отключены. Никакие AI-запросы и расходы не выполняются.",
        },
    }
    selected_feature = features.get(feature)
    if selected_feature is None:
        abort(404)
    return render_template("demo_feature_info.html", feature=selected_feature)


@demo_bp.route("/demo/enter", methods=["GET"])
def enter():
    """Open the demo directly while preserving the CSRF-protected POST start flow."""
    if not current_app.config.get("DEMO_MODE", False):
        abort(404)
    if session.get("demo_token"):
        return redirect(url_for("main.dashboard"))
    return render_template("demo_enter.html")


@demo_bp.route("/demo/start", methods=["POST"])
def start():
    if not current_app.config.get("DEMO_MODE", False):
        abort(404)

    try:
        validate_csrf(request.form.get("csrf_token"))
    except ValidationError:
        abort(400, description="Недействительный CSRF-токен")

    # A browser must be sent to a clean, anonymous state before a new identity
    # is created. This prevents a normal account from being reused as demo.
    logout_user()
    session.clear()

    try:
        _check_start_limit()
        user, raw_token = create_demo_identity(ttl_minutes=30)
        _seed_example(user.id)
        db.session.commit()
    except HTTPException:
        raise
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Could not start isolated public demo")
        abort(503, description="Демо временно недоступно. Попробуйте позже.")

    session["demo_token"] = raw_token
    session.permanent = True
    login_user(user, remember=False, fresh=True)
    flash("Демо-пространство готово. Время работы — 30 минут.", "success")
    return redirect(url_for("main.dashboard"))
