import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import maximo_client as client
from login_guard import MaximoAccessBlockedError, check_login_access, guarded_login_condition


class LoginGuardTests(unittest.TestCase):
    def test_gateway_error_stops_before_credentials_and_without_reload(self):
        driver = Mock(current_url="https://validate.perfdrive.com/?private=not-logged", title="Radware Error Page")
        with patch.object(client, "load_config", return_value=SimpleNamespace(maximo_url="https://eam.indraweb.net/maximo/")), patch.object(client, "get_credentials", return_value=("user", "secret")):
            with self.assertRaisesRegex(MaximoAccessBlockedError, "Radware") as result:
                client.login(driver)
        driver.get.assert_called_once()
        driver.find_element.assert_not_called()
        self.assertNotIn("private", str(result.exception))
        self.assertNotIn("secret", str(result.exception))

    def test_redirect_is_detected_during_polling(self):
        driver = SimpleNamespace(current_url="https://eam.indraweb.net/maximo/", title="Maximo")
        condition = guarded_login_condition(lambda _: False)
        self.assertFalse(condition(driver))
        driver.current_url = "https://validate.perfdrive.com/"
        with self.assertRaises(MaximoAccessBlockedError):
            condition(driver)

    def test_regular_login_condition_is_preserved(self):
        driver = SimpleNamespace(current_url="https://eam.indraweb.net/maximo/", title="Maximo")
        element = object()
        self.assertIs(guarded_login_condition(lambda _: element)(driver), element)

    def test_title_identifies_gateway_error_on_original_host(self):
        with self.assertRaises(MaximoAccessBlockedError):
            check_login_access(SimpleNamespace(current_url="https://eam.indraweb.net/maximo/", title="Radware Error Page"))

    def test_similar_host_is_not_treated_as_known_gateway(self):
        check_login_access(SimpleNamespace(current_url="https://validate.perfdrive.com.example.invalid/", title="Maximo"))

    def test_gateway_after_submit_is_not_reported_as_bad_password(self):
        driver = Mock(current_url="https://eam.indraweb.net/maximo/", title="Maximo")
        def wait(browser, condition, description, *args):
            if description == "inicio de sesión":
                browser.current_url = "https://validate.perfdrive.com/"
                return condition(browser)
            return Mock()
        with patch.object(client, "load_config", return_value=SimpleNamespace(maximo_url="https://eam.indraweb.net/maximo/")), patch.object(client, "get_credentials", return_value=("user", "secret")), patch.object(client, "wait_for", side_effect=wait):
            with self.assertRaises(MaximoAccessBlockedError):
                client.login(driver)


    def test_transient_failure_pauses_all_reads_and_only_list_probe_can_resume(self):
        import login_guard as guard
        health = guard.ConnectionHealth()
        listing = Mock(side_effect=[guard.MaximoNetworkError("Red"), 3])
        detail = Mock()
        probe = guard.monitor_read(probe=True)(listing)
        read_detail = guard.monitor_read()(detail)
        with patch.object(guard, "connection_health", health), patch.object(guard, "monotonic", return_value=100) as clock:
            with self.assertRaises(guard.MaximoNetworkError):
                probe()
            self.assertEqual(health.snapshot().retry_at, 160)
            with self.assertRaises(guard.MaximoConnectionPaused):
                probe()
            clock.return_value = 160
            with self.assertRaises(guard.MaximoConnectionPaused):
                read_detail()
            detail.assert_not_called()
            self.assertEqual(probe(), 3)
            self.assertIsNone(health.snapshot())
            read_detail()
            detail.assert_called_once()

    def test_block_and_bad_credentials_have_no_automatic_probe(self):
        import login_guard as guard
        for error in (guard.MaximoAccessBlockedError("Radware"), guard.MaximoCredentialsError("Login")):
            health = guard.ConnectionHealth()
            operation = Mock()
            health.failed(error)
            with patch.object(guard, "connection_health", health):
                with self.assertRaises(guard.MaximoConnectionPaused):
                    guard.monitor_read(probe=True)(operation)()
            operation.assert_not_called()
            self.assertIsNone(health.snapshot().retry_at)

    def test_remote_network_and_service_errors_are_distinct_from_driver_disconnect(self):
        from selenium.common.exceptions import WebDriverException
        import login_guard as guard
        error = guard.network_error(WebDriverException("net::ERR_NAME_NOT_RESOLVED"))
        self.assertIsInstance(error, guard.MaximoNetworkError)
        self.assertIsNone(guard.network_error(WebDriverException("localhost connection refused")))
        response = SimpleNamespace(current_url="https://eam.indraweb.net/maximo/", title="503 Service Unavailable")
        with self.assertRaises(guard.MaximoServiceError):
            guard.check_login_access(response)


if __name__ == "__main__":
    unittest.main()
