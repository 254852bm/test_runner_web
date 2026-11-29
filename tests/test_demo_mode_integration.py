import io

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
            "PRODUCTION_DATABASE_PATH": str(tmp_path.parent.parent / "production-storage" / "production.sqlite") if demo_mode else None,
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



def test_non_testing_demo_requires_secure_session_cookie(tmp_path):
    database_url = f"sqlite:///{tmp_path / 'isolated-demo.sqlite'}"
    app = create_app({
        "TESTING": False,
        "SKIP_DB_CREATE_ALL": True,
        "SECRET_KEY": "dedicated-demo-secret-key-with-at-least-32-chars",
        "INSTANCE_PATH": str(tmp_path / "demo-instance"),
        "SQLALCHEMY_DATABASE_URI": database_url,
        "DEMO_DATABASE_URL": database_url,
        "PRODUCTION_DATABASE_PATH": str(tmp_path.parent.parent / "production-storage" / "production.sqlite"),
        "DEMO_MODE": True,
        "DEMO_TRUSTED_PROXY_COUNT": 1,
    })
    assert app.config["SESSION_COOKIE_SECURE"] is True
    assert app.config["SESSION_COOKIE_HTTPONLY"] is True
    assert app.config["SESSION_COOKIE_SAMESITE"] == "Lax"



def test_demo_mode_rejects_file_uploads(app_factory):
    app = app_factory(True)
    response = app.test_client().post(
        "/demo/start",
        data={"attachment": (io.BytesIO(b"demo"), "attachment.txt")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 404
    assert app.config["MAX_CONTENT_LENGTH"] == 5 * 1024 * 1024



def test_demo_mode_refuses_database_storage_shared_with_production(tmp_path):
    database_url = f"sqlite:///{tmp_path / 'demo.sqlite'}"
    with pytest.raises(RuntimeError, match="separate from production"):
        create_app({
            "TESTING": True,
            "SECRET_KEY": "test-only-secret",
            "INSTANCE_PATH": str(tmp_path / "demo-instance"),
            "SQLALCHEMY_DATABASE_URI": database_url,
            "DEMO_DATABASE_URL": database_url,
            "PRODUCTION_DATABASE_PATH": str(tmp_path / "production.sqlite"),
            "DEMO_MODE": True,
        })



def test_non_testing_demo_refuses_missing_trusted_proxy_count(tmp_path):
    database_url = f"sqlite:///{tmp_path / 'isolated-demo.sqlite'}"
    with pytest.raises(RuntimeError, match="DEMO_TRUSTED_PROXY_COUNT"):
        create_app({
            "TESTING": False,
            "SKIP_DB_CREATE_ALL": True,
            "SECRET_KEY": "dedicated-demo-secret-key-with-at-least-32-chars",
            "INSTANCE_PATH": str(tmp_path / "demo-instance"),
            "SQLALCHEMY_DATABASE_URI": database_url,
            "DEMO_DATABASE_URL": database_url,
            "PRODUCTION_DATABASE_PATH": str(tmp_path.parent.parent / "production-storage" / "production.sqlite"),
            "DEMO_MODE": True,
        })
