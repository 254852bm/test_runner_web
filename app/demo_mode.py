"""Fail-closed route restrictions for the isolated public demo deployment."""

_BLOCKED_PATH_PREFIXES = (
    "/admin", "/api", "/support", "/tg-webhook",
    "/settings/api", "/settings/ai-credentials",
)
_BLOCKED_ENDPOINTS = {"auth.register", "auth.change_password"}
_BLOCKED_ENDPOINT_PREFIXES = (
    "admin.", "api.", "support.", "support_bot.",
    "ai.", "automation_ai.", "ai_credentials.",
)



def demo_request_has_uploads(files):
    """Return True only when a multipart request contains an actual named file."""
    return any(
        bool((getattr(upload, 'filename', '') or '').strip())
        for _, upload in files.items(multi=True)
    )

def demo_request_is_blocked(endpoint, path):
    """Return True for routes that must never be exposed in public demo mode."""
    normalized_path = (path or "/").rstrip("/") or "/"
    if endpoint in _BLOCKED_ENDPOINTS:
        return True
    if endpoint and endpoint.startswith(_BLOCKED_ENDPOINT_PREFIXES):
        return True
    return any(
        normalized_path == prefix or normalized_path.startswith(prefix + "/")
        for prefix in _BLOCKED_PATH_PREFIXES
    )
