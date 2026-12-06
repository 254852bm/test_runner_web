import unittest
from io import BytesIO
from werkzeug.datastructures import FileStorage, MultiDict

from app.demo_mode import (
    demo_request_has_uploads,
    demo_request_is_blocked,
    demo_uploads_are_allowed,
    demo_upload_rejection_reason,
)


class DemoModeRouteGuardTests(unittest.TestCase):
    def test_blocks_integrations_and_privileged_routes(self):
        blocked = [
            ("admin.index", "/admin/"),
            ("api.api_run", "/run"),
            ("support.new_ticket", "/support/new"),
            ("support_bot.webhook", "/tg-webhook/secret"),
            ("ai.save_ai_test_case_draft", "/project/1/ai-draft/save"),
            ("ai_credentials.settings", "/settings/ai-credentials"),
            ("auth.register", "/auth/register"),
            ("auth.change_password", "/auth/change-password"),
            ("main.api_tokens", "/settings/api"),
            ("ai_credentials.settings", "/settings/ai-credentials"),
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
            ("demo.feature_info", "/demo/feature-info/api-tokens"),
            ("ai.test_case_draft", "/project/12/ai-draft"),
            ("automation_ai.automation_test_draft", "/project/12/test/34/automation-draft"),
        ]
        for endpoint, path in allowed:
            with self.subTest(endpoint=endpoint, path=path):
                self.assertFalse(demo_request_is_blocked(endpoint, path, "GET"))

    def test_blocks_ai_generation_and_saving_posts(self):
        blocked_posts = [
            ("main.api_token_create", "/settings/api/create"),
            ("ai_credentials.settings", "/settings/ai-credentials"),
            ("ai.test_case_draft", "/project/12/ai-draft"),
            ("ai.save_ai_test_case_draft", "/project/12/ai-draft/save"),
            ("automation_ai.automation_test_draft", "/project/12/test/34/automation-draft"),
        ]
        for endpoint, path in blocked_posts:
            with self.subTest(endpoint=endpoint, path=path):
                self.assertTrue(demo_request_is_blocked(endpoint, path, "POST"))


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

    def test_rejects_more_than_five_screenshots_for_one_step(self):
        files = MultiDict([
            ("step_screenshot_0[]", FileStorage(stream=BytesIO(b"x"), filename=f"{i}.png"))
            for i in range(6)
        ])
        self.assertFalse(demo_uploads_are_allowed(files, "main.run_tests"))

    def test_allows_screenshots_across_multiple_steps(self):
        files = MultiDict([
            (f"step_screenshot_{i}[]", FileStorage(stream=BytesIO(b"x"), filename=f"{i}.png"))
            for i in range(6)
        ])
        self.assertTrue(demo_uploads_are_allowed(files, "main.run_tests"))

    def test_rejects_unexpected_upload_field(self):
        files = MultiDict([
            ("avatar", FileStorage(stream=BytesIO(b"x"), filename="avatar.png"))
        ])
        self.assertIn("unexpected upload field", demo_upload_rejection_reason(files, "main.run_tests"))

    def test_rejects_total_upload_size_over_limit(self):
        from app.demo_mode import DEMO_MAX_UPLOAD_TOTAL_BYTES
        files = MultiDict([
            ("step_screenshot_0[]", FileStorage(
                stream=BytesIO(b"x" * (DEMO_MAX_UPLOAD_TOTAL_BYTES // 2 + 1)),
                filename="first.png"
            )),
            ("step_screenshot_1[]", FileStorage(
                stream=BytesIO(b"x" * (DEMO_MAX_UPLOAD_TOTAL_BYTES // 2 + 1)),
                filename="second.png"
            )),
        ])
        self.assertFalse(demo_uploads_are_allowed(files, "main.run_tests"))

    def test_normal_upload_validator_uses_two_mib_limit(self):
        from app.routes import save_uploaded_screenshots
        from flask import Flask
        from unittest.mock import patch
        app = Flask(__name__)
        app.instance_path = "/tmp/testrun-upload-limit-test"
        oversized = FileStorage(
            stream=BytesIO(b"x" * (2 * 1024 * 1024 + 1)),
            filename="large.png"
        )
        with app.app_context(), patch("app.routes.Path.mkdir"), patch("app.routes.Path.write_bytes"):
            with self.assertRaisesRegex(ValueError, "2 МБ"):
                save_uploaded_screenshots([oversized], user_id=1, step_run_id=1)


if __name__ == "__main__":
    unittest.main()
