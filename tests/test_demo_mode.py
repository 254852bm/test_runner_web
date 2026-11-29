import unittest
from io import BytesIO
from werkzeug.datastructures import FileStorage, MultiDict

from app.demo_mode import (
    demo_request_has_uploads,
    demo_request_is_blocked,
    demo_uploads_are_allowed,
)


class DemoModeRouteGuardTests(unittest.TestCase):
    def test_blocks_integrations_and_privileged_routes(self):
        blocked = [
            ("admin.index", "/admin/"),
            ("api.api_run", "/run"),
            ("support.new_ticket", "/support/new"),
            ("support_bot.webhook", "/tg-webhook/secret"),
            ("ai.test_case_draft", "/project/1/ai-draft"),
            ("automation_ai.automation_test_draft", "/project/1/test/1/automation-ai"),
            ("ai_credentials.settings", "/settings/ai-credentials"),
            ("auth.register", "/auth/register"),
            ("auth.change_password", "/auth/change-password"),
            ("main.api_tokens", "/settings/api"),
        ]
        for endpoint, path in blocked:
            with self.subTest(endpoint=endpoint, path=path):
                self.assertTrue(demo_request_is_blocked(endpoint, path))

    def test_keeps_basic_workspace_routes_available(self):
        allowed = [
            ("main.index", "/"),
            ("main.dashboard", "/dashboard"),
            ("main.projects", "/projects"),
            ("main.create_project", "/projects/create"),
            ("main.run_tests", "/project/12/run"),
            ("auth.login", "/auth/login"),
            ("auth.logout", "/auth/logout"),
        ]
        for endpoint, path in allowed:
            with self.subTest(endpoint=endpoint, path=path):
                self.assertFalse(demo_request_is_blocked(endpoint, path))


class DemoMultipartUploadGuardTests(unittest.TestCase):
    def test_allows_empty_file_fields_from_run_form(self):
        files = MultiDict([
            ("step_screenshot_0[]", FileStorage(stream=BytesIO(b""), filename=""))
        ])
        self.assertFalse(demo_request_has_uploads(files))

    def test_detects_a_real_uploaded_file(self):
        files = MultiDict([
            ("step_screenshot_0[]", FileStorage(stream=BytesIO(b"image"), filename="proof.png"))
        ])
        self.assertTrue(demo_request_has_uploads(files))

    def test_allows_small_screenshot_only_for_test_run(self):
        files = MultiDict([
            ("step_screenshot_0[]", FileStorage(stream=BytesIO(b"image"), filename="proof.png"))
        ])
        self.assertTrue(demo_uploads_are_allowed(files, "main.run_tests"))
        self.assertFalse(demo_uploads_are_allowed(files, "main.create_test"))

    def test_rejects_screenshot_over_per_file_limit(self):
        from app.demo_mode import DEMO_MAX_UPLOAD_FILE_BYTES
        files = MultiDict([
            ("step_screenshot_0[]", FileStorage(
                stream=BytesIO(b"x" * (DEMO_MAX_UPLOAD_FILE_BYTES + 1)),
                filename="large.png"
            ))
        ])
        self.assertFalse(demo_uploads_are_allowed(files, "main.run_tests"))

    def test_rejects_more_than_five_screenshots(self):
        files = MultiDict([
            (f"step_screenshot_{i}[]", FileStorage(stream=BytesIO(b"x"), filename=f"{i}.png"))
            for i in range(6)
        ])
        self.assertFalse(demo_uploads_are_allowed(files, "main.run_tests"))


if __name__ == "__main__":
    unittest.main()
