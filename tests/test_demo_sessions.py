from datetime import datetime, timedelta

import pytest

from app import create_app, db
from app.demo_sessions import create_demo_identity, get_active_demo_session
from app.models import DemoSession, User


@pytest.fixture()
def app(tmp_path):
    instance_path = tmp_path / "instance"
    app = create_app({
        "TESTING": True,
        "SECRET_KEY": "test-only-secret",
        "INSTANCE_PATH": str(instance_path),
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'demo-sessions.sqlite'}",
        "DEMO_DATABASE_URL": f"sqlite:///{tmp_path / 'demo-sessions.sqlite'}",
        "PRODUCTION_DATABASE_PATH": str(tmp_path.parent.parent / "production-storage" / "production.sqlite"),
        "DEMO_MODE": True,
    })
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


def test_demo_identity_uses_unique_users_and_persists_only_token_hash(app):
    with app.app_context():
        now = datetime(2026, 11, 29, 12, 0, 0)
        first_user, first_token = create_demo_identity(now=now)
        second_user, second_token = create_demo_identity(now=now)

        assert first_user.id != second_user.id
        assert first_user.email != second_user.email
        assert first_token != second_token
        assert get_active_demo_session(first_token, now=now).user_id == first_user.id
        assert get_active_demo_session(second_token, now=now).user_id == second_user.id
        assert DemoSession.query.filter_by(token_hash=first_token).first() is None


def test_demo_session_is_rejected_after_expiration(app):
    with app.app_context():
        now = datetime(2026, 11, 29, 12, 0, 0)
        _, token = create_demo_identity(now=now, ttl_minutes=5)
        assert get_active_demo_session(token, now=now + timedelta(minutes=4)) is not None
        assert get_active_demo_session(token, now=now + timedelta(minutes=5)) is None


def test_demo_session_lifetime_is_bounded(app):
    with app.app_context():
        with pytest.raises(ValueError):
            create_demo_identity(ttl_minutes=1)
        assert User.query.count() == 0
