"""Expire old public-demo sessions in a dedicated demo database only.

Required environment: DEMO_MODE=1, DEMO_DATABASE_URL (absolute SQLite URL),
DEMO_INSTANCE_PATH, DEMO_UPLOAD_DIR, PRODUCTION_DATABASE_PATH,
DEMO_TRUSTED_PROXY_COUNT, and a dedicated SECRET_KEY.
"""

import os
from datetime import datetime
from pathlib import Path

from sqlalchemy.engine import make_url

from app import create_app, db
from app.demo_cleanup import delete_demo_user
from app.models import DemoSession


def _required_path(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} must be configured")
    path = Path(value)
    if not path.is_absolute():
        raise RuntimeError(f"{name} must be an absolute path")
    return path.resolve()


def _paths_overlap(first, second):
    return first == second or first in second.parents or second in first.parents


def main():
    if os.environ.get("DEMO_MODE") != "1":
        raise SystemExit("Refusing cleanup: DEMO_MODE must be exactly 1")

    database_url = os.environ.get("DEMO_DATABASE_URL", "").strip()
    if not database_url:
        raise SystemExit("Refusing cleanup: DEMO_DATABASE_URL is required")
    parsed = make_url(database_url)
    if parsed.get_backend_name() != "sqlite" or not parsed.database or not Path(parsed.database).is_absolute():
        raise SystemExit("Refusing cleanup: DEMO_DATABASE_URL must point to an absolute SQLite file")

    demo_database = Path(parsed.database).resolve()
    production_database = _required_path("PRODUCTION_DATABASE_PATH")
    instance_path = _required_path("DEMO_INSTANCE_PATH")
    upload_dir = _required_path("DEMO_UPLOAD_DIR")

    if _paths_overlap(demo_database.parent, production_database.parent):
        raise SystemExit("Refusing cleanup: demo DB path overlaps production storage")
    if _paths_overlap(instance_path, production_database.parent):
        raise SystemExit("Refusing cleanup: demo instance path overlaps production storage")
    if _paths_overlap(upload_dir, production_database.parent):
        raise SystemExit("Refusing cleanup: demo upload path overlaps production storage")

    app = create_app({
        "DEMO_MODE": True,
        "DEMO_DATABASE_URL": database_url,
        "PRODUCTION_DATABASE_PATH": str(production_database),
        "SQLALCHEMY_DATABASE_URI": database_url,
        "INSTANCE_PATH": str(instance_path),
    })
    with app.app_context():
        expired = DemoSession.query.filter(DemoSession.expires_at <= datetime.utcnow()).all()
        expired_user_ids = sorted({row.user_id for row in expired})
        removed_users = 0
        removed_sessions = 0
        removed_files = 0
        for user_id in expired_user_ids:
            active = DemoSession.query.filter(
                DemoSession.user_id == user_id,
                DemoSession.expires_at > datetime.utcnow(),
            ).first()
            if active:
                count = DemoSession.query.filter(
                    DemoSession.user_id == user_id,
                    DemoSession.expires_at <= datetime.utcnow(),
                ).delete(synchronize_session=False)
                db.session.commit()
                removed_sessions += count
                continue
            removed_users += 1
            removed_sessions += DemoSession.query.filter_by(user_id=user_id).count()
            removed_files += delete_demo_user(user_id, upload_dir)
        print(f"Expired sessions processed; users removed: {removed_users}; sessions removed: {removed_sessions}; files removed: {removed_files}")


if __name__ == "__main__":
    main()
