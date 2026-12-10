import tests
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import maximo_client as client
from login_guard import MaximoAccessBlockedError
from selenium.common.exceptions import SessionNotCreatedException
from tests.test_support import temporary_directory


class BackgroundEdgeModeTests(unittest.TestCase):
    def config(self, folder, mode):
        return SimpleNamespace(download_dir=folder, background_edge_mode=mode,
                               repair_extension_enabled=True, repair_print_mode="direct")

    def test_local_headless_start_failure_uses_separate_desktop(self):
        with temporary_directory() as folder, \
             patch.object(client, "_background_edge_status", None), \
             patch.object(client, "load_config", return_value=self.config(folder, "fallback")), \
             patch("desktop_edge.DesktopEdgeService") as service, \
             patch.object(client.webdriver, "Edge", side_effect=[SessionNotCreatedException("Edge stopped"), Mock()]) as launch:
            driver = client.setup_driver(headless=True, profile_dir=folder)
            self.assertEqual(launch.call_count, 2)
            primary, fallback = launch.call_args_list
            self.assertIn("--headless=new", primary.kwargs["options"].arguments)
            self.assertIs(fallback.kwargs["service"], service.return_value)
            self.assertFalse(any(arg.startswith(("--headless", "--load-extension", "--kiosk-printing"))
                                 for arg in fallback.kwargs["options"].arguments))
            self.assertTrue(driver._maximo_separate_desktop)
            self.assertEqual(client.background_edge_status("fallback"), ("Escritorio separado", True))

    def test_access_block_does_not_launch_a_second_driver(self):
        with temporary_directory() as folder, \
             patch.object(client, "_background_edge_status", None), \
             patch.object(client, "load_config", return_value=self.config(folder, "fallback")), \
             patch.object(client, "create_edge_profile", return_value=folder), \
             patch.object(client, "cleanup_edge_profile"), \
             patch("desktop_edge.DesktopEdgeService") as service, \
             patch.object(client.webdriver, "Edge", return_value=Mock()) as launch, \
             patch.object(client, "login", side_effect=MaximoAccessBlockedError("Radware")):
            with self.assertRaises(MaximoAccessBlockedError):
                client.verify_credentials("user", "secret")
            launch.assert_called_once()
            launch.return_value.quit.assert_called_once()
            service.assert_not_called()

    def test_configured_desktop_starts_directly(self):
        with temporary_directory() as folder, \
             patch.object(client, "_background_edge_status", None), \
             patch.object(client, "load_config", return_value=self.config(folder, "desktop")), \
             patch("desktop_edge.DesktopEdgeService") as service, \
             patch.object(client.webdriver, "Edge") as launch:
            client.setup_driver(headless=True, profile_dir=folder)
            launch.assert_called_once()
            self.assertIs(launch.call_args.kwargs["service"], service.return_value)
            self.assertEqual(client.background_edge_status("desktop"), ("Escritorio separado", False))
