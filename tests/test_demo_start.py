from datetime import datetime, timedelta

import re

from app import create_app, db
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
        "DEMO_MODE": True,
        # Test client uses HTTP; production demo must retain Secure cookies.
        "SESSION_COOKIE_SECURE": False,
    })
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


def _start_demo(client):
    landing = client.get("/", base_url="https://localhost")
    match = re.search(r'name="csrf_token" value="([^"]+)"', landing.get_data(as_text=True))
    assert match, "demo landing page must provide a CSRF token"
    return client.post(
        "/demo/start",
        data={"csrf_token": match.group(1)},
        base_url="https://localhost",
        follow_redirects=False,
    )


def test_two_visitors_receive_separate_demo_workspaces(demo_app):
    first = demo_app.test_client()
    second = demo_app.test_client()

    first_response = _start_demo(first)
    second_response = _start_demo(second)

    assert first_response.status_code == 302
    assert second_response.status_code == 302

    with demo_app.app_context():
        assert User.query.count() == 2
        assert DemoSession.query.count() == 2
        assert Project.query.count() == 2
        assert TestCase.query.count() == 2
        owners = {project.user_id for project in Project.query.all()}
        assert len(owners) == 2

    first_dashboard = first.get("/dashboard", base_url="https://localhost")
    second_dashboard = second.get("/dashboard", base_url="https://localhost")
    assert first_dashboard.status_code == 200
    assert second_dashboard.status_code == 200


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


def test_expired_demo_session_is_logged_out(demo_app):
    client = demo_app.test_client()
    assert _start_demo(client).status_code == 302
    with demo_app.app_context():
        demo_session = DemoSession.query.one()
        demo_session.expires_at = datetime.utcnow() - timedelta(seconds=1)
        db.session.commit()

    response = client.get("/dashboard", base_url="https://localhost", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/")
