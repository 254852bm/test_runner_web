"""Fail-closed route restrictions and bounded uploads for the isolated public demo deployment."""

_BLOCKED_PATH_PREFIXES = (
    "/admin", "/api", "/support", "/tg-webhook",
    "/settings/api", "/settings/ai-credentials",
)
_BLOCKED_ENDPOINTS = {"auth.register", "auth.change_password"}
_BLOCKED_ENDPOINT_PREFIXES = (
    "admin.", "api.", "support.", "support_bot.",
    "ai.", "automation_ai.", "ai_credentials.",
)

DEMO_MAX_UPLOAD_FILES = 5
DEMO_MAX_UPLOAD_FILE_BYTES = 2 * 1024 * 1024
DEMO_MAX_UPLOAD_TOTAL_BYTES = 4 * 1024 * 1024


def demo_request_has_uploads(files):
    """Return True only when a multipart request contains an actual named file."""
    return any(
        bool((getattr(upload, "filename", "") or "").strip())
        for _, upload in files.items(multi=True)
    )


def demo_uploads_are_allowed(files, endpoint):
    """Allow small screenshots only on test-run submission in the isolated demo."""
    uploads = [
        upload for _, upload in files.items(multi=True)
        if (getattr(upload, "filename", "") or "").strip()
    ]
    if not uploads:
        return True
    if endpoint != "main.run_tests" or len(uploads) > DEMO_MAX_UPLOAD_FILES:
        return False

    total_size = 0
    for upload in uploads:
        stream = getattr(upload, "stream", None)
        if stream is None or not hasattr(stream, "seek") or not hasattr(stream, "tell"):
            return False
        try:
            original_position = stream.tell()
            stream.seek(0, 2)
            file_size = stream.tell()
            stream.seek(original_position)
        except (OSError, ValueError):
            return False
        if file_size < 0 or file_size > DEMO_MAX_UPLOAD_FILE_BYTES:
            return False
        total_size += file_size
        if total_size > DEMO_MAX_UPLOAD_TOTAL_BYTES:
            return False
    return True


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
