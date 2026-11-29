"""Server-side token lifecycle for temporary public-demo identities."""

import hashlib
import secrets
from datetime import datetime, timedelta

from werkzeug.security import generate_password_hash

from app import db
from app.models import DemoSession, User

DEFAULT_TTL_MINUTES = 30


def _token_digest(raw_token):
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_demo_identity(now=None, ttl_minutes=DEFAULT_TTL_MINUTES):
    """Create a fresh isolated demo user and return (user, one-time raw token).

    The raw token is returned only to the caller; only its SHA-256 digest is
    persisted. The caller must put the raw token in the signed Flask session.
    """
    if not isinstance(ttl_minutes, int) or not 5 <= ttl_minutes <= 60:
        raise ValueError("Demo session lifetime must be between 5 and 60 minutes")
    now = now or datetime.utcnow()
    raw_token = secrets.token_urlsafe(32)
    random_password = secrets.token_urlsafe(48)
    user = User(
        email=f"demo-{secrets.token_hex(16)}@demo.invalid",
        password=generate_password_hash(random_password),
        company_name="Демонстрационное пространство",
        tariff="free",
    )
    db.session.add(user)
    db.session.flush()
    demo_session = DemoSession(
        user_id=user.id,
        token_hash=_token_digest(raw_token),
        created_at=now,
        expires_at=now + timedelta(minutes=ttl_minutes),
        last_seen_at=now,
    )
    db.session.add(demo_session)
    db.session.commit()
    return user, raw_token


def get_active_demo_session(raw_token, now=None):
    """Resolve an unexpired session from its raw bearer token, if any."""
    if not isinstance(raw_token, str) or not 20 <= len(raw_token) <= 256:
        return None
    now = now or datetime.utcnow()
    return DemoSession.query.filter(
        DemoSession.token_hash == _token_digest(raw_token),
        DemoSession.expires_at > now,
    ).first()
