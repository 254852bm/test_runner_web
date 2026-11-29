import pytest

from app import create_app, db


@pytest.fixture()
def app_factory(tmp_path):
    created = []

    def factory(demo_mode):
        root = tmp_path / ("demo" if demo_mode else "normal")
        root.mkdir(exist_ok=True)
        app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-only-secret",
            "INSTANCE_PATH": str(root / "instance"),
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{root / 'app.sqlite'}",
            "DEMO_DATABASE_URL": f"sqlite:///{root / 'app.sqlite'}" if demo_mode else None,
            "DEMO_MODE": demo_mode,
        })
        with app.app_context():
            db.create_all()
        created.append(app)
        return app

    yield factory
    for app in created:
        with app.app_context():
            db.session.remove()
            db.drop_all()


def test_demo_mode_blocks_sensitive_routes_before_authentication(app_factory):
    app = app_factory(True)
    client = app.test_client()

    for path in ["/api/ping", "/admin/", "/support/", "/auth/register", "/settings/api"]:
        response = client.get(path)
        assert response.status_code == 404, path

    assert client.get("/").status_code == 200
    login_response = client.get("/auth/login")
    assert login_response.status_code == 302
    assert login_response.headers["Location"].endswith("/")


def test_normal_mode_keeps_existing_api_ping_available(app_factory):
    app = app_factory(False)
    response = app.test_client().get("/api/ping")
    assert response.status_code == 200
    assert response.get_json()["ok"] is True
