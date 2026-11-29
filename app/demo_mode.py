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
# Only these AI pages are visible in demo mode. Their POST handlers remain blocked.
_DEMO_AI_READONLY_ENDPOINTS = {
    "ai.test_case_draft",
    "automation_ai.automation_test_draft",
}

DEMO_MAX_UPLOAD_FILES = 5
DEMO_MAX_UPLOAD_FILE_BYTES = 2 * 1024 * 1024
DEMO_MAX_UPLOAD_TOTAL_BYTES = 4 * 1024 * 1024


def demo_request_has_uploads(files):
    """Return True only when a multipart request contains an actual named file."""
    return any(
        bool((getattr(upload, "filename", "") or "").strip())
        for _, upload in files.items(multi=True)
    )


def demo_upload_rejection_reason(files, endpoint):
    """Explain why a named upload is rejected; return None when it is allowed."""
    uploads = [
        (field, upload) for field, upload in files.items(multi=True)
        if (getattr(upload, "filename", "") or "").strip()
    ]
    if not uploads:
        return None
    if endpoint != "main.run_tests":
        return "uploads are allowed only on main.run_tests"
    
    import re
    per_step_counts = {}
    total_size = 0
    for field, upload in uploads:
        match = re.fullmatch(r"step_screenshot_(\d+)\[\]", field)
        if not match:
            return f"unexpected upload field: {field[:80]}"
        step_index = int(match.group(1))
        per_step_counts[step_index] = per_step_counts.get(step_index, 0) + 1
        if per_step_counts[step_index] > DEMO_MAX_UPLOAD_FILES:
            return f"more than {DEMO_MAX_UPLOAD_FILES} screenshots for step {step_index + 1}"

        stream = getattr(upload, "stream", None)
        if stream is None or not hasattr(stream, "seek") or not hasattr(stream, "tell"):
            return "upload stream cannot be inspected"
        try:
            original_position = stream.tell()
            stream.seek(0, 2)
            file_size = stream.tell()
            stream.seek(original_position)
        except (OSError, ValueError):
            return "upload stream size could not be inspected"
        if file_size < 0 or file_size > DEMO_MAX_UPLOAD_FILE_BYTES:
            return f"file exceeds {DEMO_MAX_UPLOAD_FILE_BYTES} byte limit"
        total_size += file_size
        if total_size > DEMO_MAX_UPLOAD_TOTAL_BYTES:
            return f"request exceeds {DEMO_MAX_UPLOAD_TOTAL_BYTES} byte total limit"
    return None


def demo_uploads_are_allowed(files, endpoint):
    """Allow up to five bounded screenshots per step on demo test-run submissions."""
    return demo_upload_rejection_reason(files, endpoint) is None


def demo_request_is_blocked(endpoint, path, method="GET"):
    """Block AI writes while allowing read-only AI feature previews in demo mode."""
    normalized_path = (path or "/").rstrip("/") or "/"
    normalized_method = (method or "GET").upper()
    if endpoint in _BLOCKED_ENDPOINTS:
        return True
    if endpoint in _DEMO_AI_READONLY_ENDPOINTS and normalized_method == "GET":
        return False
    if endpoint and endpoint.startswith(_BLOCKED_ENDPOINT_PREFIXES):
        return True
    return any(
        normalized_path == prefix or normalized_path.startswith(prefix + "/")
        for prefix in _BLOCKED_PATH_PREFIXES
    )
