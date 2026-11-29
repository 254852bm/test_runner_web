from datetime import datetime, timedelta

import re

import pytest

from app import create_app, db
from app.demo_sessions import get_active_demo_session
from app.models import DemoSession, DemoStartAttempt, Project, TestCase, User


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
        first_project_id = Project.query.filter_by(user_id=first_user_id).one().id
    foreign_project = second.get(f"/project/{first_project_id}")
    assert foreign_project.status_code == 302
    assert foreign_project.headers["Location"].endswith("/projects")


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
