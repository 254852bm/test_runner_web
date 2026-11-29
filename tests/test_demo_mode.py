import unittest

from app.demo_mode import demo_request_is_blocked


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


if __name__ == "__main__":
    unittest.main()
