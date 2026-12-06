from datetime import datetime, timedelta

import re

import pytest

from app import create_app, db
from app.demo_sessions import get_active_demo_session
from app.models import DemoSession, DemoStartAttempt, Project, TestCase, TestStep, TestStepScreenshot, TestRun, StepRun, User


@pytest.fixture()
def demo_app(tmp_path):
    database_url = f"sqlite:///{tmp_path / 'public-demo.sqlite'}"
    app = create_app({
        "TESTING": True,
        "SECRET_KEY": "test-only-secret-for-demo",
        "INSTANCE_PATH": str(tmp_path / "instance"),
        "SQLALCHEMY_DATABASE_URI": database_url,
        "DEMO_DATABASE_URL": database_url,
        "PRODUCTION_DATABASE_PATH": str(tmp_path.parent.parent / "production-storage" / "production.sqlite"),
        "DEMO_MODE": True,
        "SESSION_COOKIE_SECURE": False,  # secure-cookie behavior is checked separately at app configuration level
    })
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


def _start_demo(client, monkeypatch):
    # The CSRF rejection test covers the missing-token case separately.
    monkeypatch.setattr("app.demo_routes.validate_csrf", lambda token: None)
    return client.post(
        "/demo/start",
        data={"csrf_token": "test-token"},
        follow_redirects=False,
    )


def test_two_visitors_receive_separate_demo_workspaces(demo_app, monkeypatch):
    first = demo_app.test_client()
    second = demo_app.test_client()

    first_response = _start_demo(first, monkeypatch)
    second_response = _start_demo(second, monkeypatch)

    assert first_response.status_code == 302
    assert second_response.status_code == 302
    with first.session_transaction() as first_session:
        assert "_user_id" in first_session, dict(first_session)
        assert "demo_token" in first_session, dict(first_session)
    with second.session_transaction() as second_session:
        assert "_user_id" in second_session, dict(second_session)
        assert "demo_token" in second_session, dict(second_session)
    with demo_app.app_context():
        with first.session_transaction() as first_session:
            first_active = get_active_demo_session(first_session["demo_token"])
            assert first_active is not None
            assert first_active.user_id == int(first_session["_user_id"])
        with second.session_transaction() as second_session:
            second_active = get_active_demo_session(second_session["demo_token"])
            assert second_active is not None
            assert second_active.user_id == int(second_session["_user_id"])

        assert User.query.count() == 2
        assert DemoSession.query.count() == 2
        assert Project.query.count() == 2
        assert TestCase.query.count() == 2
        owners = {project.user_id for project in Project.query.all()}
        assert len(owners) == 2

    first_dashboard = first.get("/dashboard")
    second_dashboard = second.get("/dashboard")
    assert first_dashboard.status_code == 200, first_dashboard.headers.get("Location")
    assert second_dashboard.status_code == 200

    with demo_app.app_context():
        first_user_id = int(first_session["_user_id"])
        first_project = Project.query.filter_by(user_id=first_user_id).one()
        first_project_id = first_project.id
        first_case = TestCase.query.filter_by(project_id=first_project_id).one()
        first_step = TestStep.query.filter_by(test_case_id=first_case.id).first()
        screenshot = TestStepScreenshot(
            test_step_id=first_step.id,
            user_id=first_user_id,
            stored_name="private-demo-screenshot.png",
            original_name="private-demo-screenshot.png",
            mime_type="image/png",
            size_bytes=4,
        )
        db.session.add(screenshot)
        db.session.commit()
        first_case_id = first_case.id
        screenshot_id = screenshot.id

    foreign_project = second.get(f"/project/{first_project_id}")
    assert foreign_project.status_code == 302
    assert foreign_project.headers["Location"].endswith("/projects")

    # A visitor must not reach another user's test case by supplying its IDs.
    foreign_test_case = second.get(
        f"/project/{first_project_id}/test/{first_case_id}"
    )
    assert foreign_test_case.status_code == 302
    assert foreign_test_case.headers["Location"].endswith("/projects")

    # Screenshot endpoints must enforce ownership independently of page access.
    foreign_screenshot = second.get(
        f"/test-step-screenshots/{screenshot_id}"
    )
    assert foreign_screenshot.status_code == 404


def test_demo_seed_provides_dashboard_status_filters(demo_app, monkeypatch):
    client = demo_app.test_client()
    assert _start_demo(client, monkeypatch).status_code == 302

    with demo_app.app_context():
        with client.session_transaction() as browser_session:
            user_id = int(browser_session["_user_id"])
        runs = TestRun.query.filter_by(user_id=user_id).all()
        assert {run.status for run in runs} == {"PASS", "FAIL", "SKIP"}
        assert len(runs) == 3
        assert StepRun.query.join(TestRun).filter(TestRun.user_id == user_id).count() == 9
        step_statuses = {
            run.status: [step.status for step in run.step_runs]
            for run in runs
        }
        assert step_statuses == {
            "PASS": ["PASS", "PASS", "PASS"],
            "FAIL": ["PASS", "FAIL", "PASS"],
            "SKIP": ["PASS", "SKIP", "SKIP"],
        }

    demo_comments = {
        "PASS": "Демонстрационный успешный прогон",
        "FAIL": "Демонстрационный прогон с ошибкой",
        "SKIP": "Демонстрационный частично пропущенный прогон",
    }
    for status, expected_comment in demo_comments.items():
        response = client.get(f"/dashboard?status={status}")
        assert response.status_code == 200
        assert expected_comment.encode("utf-8") in response.data
        # A working filter must exclude runs with the other statuses, not merely
        # keep the selected run somewhere on the page.
        for other_status, other_comment in demo_comments.items():
            if other_status != status:
                assert other_comment.encode("utf-8") not in response.data
    all_runs = client.get("/dashboard")
    assert all_runs.status_code == 200
    assert "Демонстрационный успешный прогон".encode("utf-8") in all_runs.data
    assert "Демонстрационный прогон с ошибкой".encode("utf-8") in all_runs.data
    assert "Демонстрационный частично пропущенный прогон".encode("utf-8") in all_runs.data


def test_demo_feature_pages_are_available_but_sensitive_settings_stay_blocked(demo_app, monkeypatch):
    client = demo_app.test_client()
    assert _start_demo(client, monkeypatch).status_code == 302

    for path in [
        "/demo/feature-info/api-tokens",
        "/demo/feature-info/ai-credentials",
    ]:
        response = client.get(path)
        assert response.status_code == 200
        assert "Вернуться в демо".encode("utf-8") in response.data

    assert client.get("/settings/api").status_code == 404
    assert client.get("/settings/ai-credentials").status_code == 404
    assert client.post("/settings/api/create").status_code == 404


def test_demo_landing_links_to_real_account_registration_and_login(demo_app):
    response = demo_app.test_client().get("/")
    assert response.status_code == 200
    assert b"https://testrun.pro/auth/register" in response.data
    assert b"https://testrun.pro/auth/login" in response.data


def test_active_demo_workspace_offers_real_account_registration(demo_app, monkeypatch):
    client = demo_app.test_client()
    assert _start_demo(client, monkeypatch).status_code == 302

    response = client.get("/dashboard")
    assert response.status_code == 200
    assert "Перейти к регистрации".encode("utf-8") in response.data
    assert b"https://testrun.pro/auth/register" in response.data


def test_demo_start_requires_csrf(demo_app):
    response = demo_app.test_client().post("/demo/start")
    assert response.status_code == 400
    with demo_app.app_context():
        assert User.query.count() == 0
        assert DemoStartAttempt.query.count() == 0


def test_demo_start_is_disabled_outside_demo_mode(tmp_path):
    database_url = f"sqlite:///{tmp_path / 'normal.sqlite'}"
    app = create_app({
        "TESTING": True,
        "SECRET_KEY": "test-only-secret",
        "INSTANCE_PATH": str(tmp_path / "normal-instance"),
        "SQLALCHEMY_DATABASE_URI": database_url,
        "DEMO_MODE": False,
    })
    with app.app_context():
        db.create_all()
    response = app.test_client().post("/demo/start")
    assert response.status_code == 404
    with app.app_context():
        db.session.remove()
        db.drop_all()


def test_expired_demo_session_is_logged_out(demo_app, monkeypatch):
    client = demo_app.test_client()
    assert _start_demo(client, monkeypatch).status_code == 302
    with demo_app.app_context():
        demo_session = DemoSession.query.one()
        demo_session.expires_at = datetime.utcnow() - timedelta(seconds=1)
        db.session.commit()

    response = client.get("/dashboard", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/")


def test_demo_entry_page_auto_submits_the_csrf_protected_start_form(demo_app):
    client = demo_app.test_client()
    response = client.get("/demo/enter")
    assert response.status_code == 200
    assert b'action="/demo/start"' in response.data
    assert b'name="csrf_token"' in response.data
    assert b'requestSubmit()' in response.data
    assert "Открываем демо TestRun".encode("utf-8") in response.data


def test_active_demo_can_return_to_demo_landing(demo_app, monkeypatch):
    client = demo_app.test_client()
    assert _start_demo(client, monkeypatch).status_code == 302
    response = client.get("/dashboard")
    assert response.status_code == 200
    assert "Вернуться на главную демо".encode("utf-8") in response.data
    assert b'href="/"' in response.data
