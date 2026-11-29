"""WSGI entrypoint for the isolated public-demo service.

This module must only be used by the dedicated testrun-demo systemd unit.
It deliberately requires a complete, separate environment and fails closed.
"""
import os

from app import create_app


def _required(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} must be configured for the public demo")
    return value


demo_database_url = _required("DEMO_DATABASE_URL")
demo_instance_path = _required("DEMO_INSTANCE_PATH")
production_database_path = _required("PRODUCTION_DATABASE_PATH")
trusted_proxy_count = _required("DEMO_TRUSTED_PROXY_COUNT")

if os.environ.get("DEMO_MODE") != "1":
    raise RuntimeError("The isolated demo service requires DEMO_MODE=1")

# create_app validates that all storage is absolute and separate from the
# production database directory. SECRET_KEY is loaded from this service's
# dedicated EnvironmentFile and must never be copied from production.
app = create_app({
    "DEMO_MODE": True,
    "DEMO_DATABASE_URL": demo_database_url,
    "SQLALCHEMY_DATABASE_URI": demo_database_url,
    "INSTANCE_PATH": demo_instance_path,
    "PRODUCTION_DATABASE_PATH": production_database_path,
    "DEMO_TRUSTED_PROXY_COUNT": trusted_proxy_count,
})
