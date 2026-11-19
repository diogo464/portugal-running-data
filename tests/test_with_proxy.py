import contextlib
import importlib.util
import io
import os
from pathlib import Path
import signal
import subprocess
import unittest
from unittest.mock import MagicMock, patch


SCRIPT = Path(__file__).resolve().parents[1] / "with-proxy.py"
spec = importlib.util.spec_from_file_location("with_proxy", SCRIPT)
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)


class ProxyTests(unittest.TestCase):
    def test_tunnel_is_loopback_only_pins_host_keys_and_always_closes(self):
        process = MagicMock()
        with patch.object(proxy.subprocess, "Popen", return_value=process) as spawn, patch.object(proxy, "wait_for_proxy"), patch.object(proxy, "stop_process") as stop:
            with self.assertRaisesRegex(ValueError, "child failed"):
                with proxy.ssh_proxy("root@example.com", port=1080) as (url, tunnel):
                    self.assertEqual(url, "socks5h://127.0.0.1:1080")
                    self.assertIs(tunnel, process)
                    raise ValueError("child failed")
            command = spawn.call_args.args[0]
            self.assertIn("127.0.0.1:1080", command)
            self.assertIn("StrictHostKeyChecking=yes", command)
            self.assertIn("ExitOnForwardFailure=yes", command)
            self.assertIn("ForwardAgent=no", command)
            self.assertIn("ControlPath=none", command)
            self.assertTrue(spawn.call_args.kwargs["start_new_session"])
            stop.assert_called_once_with(process)

    def test_startup_failure_closes_tunnel_and_never_runs_command(self):
        process = MagicMock()
        with patch.object(proxy.subprocess, "Popen", return_value=process) as spawn, patch.object(proxy, "wait_for_proxy", side_effect=RuntimeError("not ready")), patch.object(proxy, "stop_process") as stop:
            with self.assertRaisesRegex(RuntimeError, "not ready"):
                proxy.run_command(["command"], "root@example.com", port=1080)
            spawn.assert_called_once()
            stop.assert_called_once_with(process)

    def test_command_inherits_proxy_and_exit_code_and_clears_bypasses(self):
        tunnel = MagicMock()
        child = MagicMock()
        child.poll.return_value = 7
        with patch.object(proxy, "ssh_proxy") as context, patch.object(proxy.subprocess, "Popen", return_value=child) as spawn, patch.object(proxy, "stop_process") as stop, patch.dict(os.environ, {"NO_PROXY": "*", "HTTP_PROXY": "old", "GOOGLE_MAPS_API_KEY": "test-key"}), contextlib.redirect_stdout(io.StringIO()):
            context.return_value.__enter__.return_value = ("socks5h://127.0.0.1:1080", tunnel)
            self.assertEqual(proxy.run_command(["python", "download-pages.py"], "root@example.com"), 7)
            environment = spawn.call_args.kwargs["env"]
            for name in (proxy.PROXY_ENV, "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
                self.assertEqual(environment[name], "socks5h://127.0.0.1:1080")
            self.assertEqual(environment["NO_PROXY"], "")
            self.assertEqual(environment["no_proxy"], "")
            self.assertEqual(environment["GOOGLE_MAPS_API_KEY"], "test-key")
            stop.assert_called_once_with(child)
            context.return_value.__exit__.assert_called_once()

    def test_tunnel_death_stops_child_without_direct_fallback(self):
        tunnel = MagicMock(); tunnel.poll.return_value = 1
        child = MagicMock(); child.poll.return_value = None
        with patch.object(proxy, "ssh_proxy") as context, patch.object(proxy.subprocess, "Popen", return_value=child) as spawn, patch.object(proxy, "stop_process") as stop, contextlib.redirect_stdout(io.StringIO()):
            context.return_value.__enter__.return_value = ("socks5h://127.0.0.1:1080", tunnel)
            with self.assertRaisesRegex(RuntimeError, "not falling back"):
                proxy.run_command(["command"], "root@example.com")
            spawn.assert_called_once()
            stop.assert_called_once_with(child)

    def test_stop_terminates_owned_process_group_and_escalates_if_needed(self):
        process = MagicMock(pid=12345)
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("command", 5), 0]
        with patch.object(proxy.os, "killpg") as kill:
            proxy.stop_process(process)
        self.assertEqual([call.args for call in kill.call_args_list], [(12345, signal.SIGTERM), (12345, signal.SIGKILL)])

    def test_proxy_readiness_checks_a_socks_handshake(self):
        process = MagicMock(); process.poll.return_value = None
        connection = MagicMock(); connection.recv.side_effect = [b"\x05", b"\x00"]
        with patch.object(proxy.socket, "create_connection") as connect:
            connect.return_value.__enter__.return_value = connection
            proxy.wait_for_proxy(process, 1080, 1)
        connection.sendall.assert_called_once_with(b"\x05\x01\x00")
        self.assertEqual(connect.call_args.args[0], ("127.0.0.1", 1080))

    def test_ephemeral_keys_use_only_the_supplied_known_hosts(self):
        options = proxy.ssh_options(identity_file="/tmp/key", known_hosts_file="/tmp/pinned")
        self.assertIn("/dev/null", options)
        self.assertIn("UserKnownHostsFile=/tmp/pinned", options)
        self.assertIn("GlobalKnownHostsFile=/dev/null", options)
        self.assertIn("IdentitiesOnly=yes", options)
        self.assertIn("IdentityAgent=none", options)
        self.assertIn("StrictHostKeyChecking=yes", options)

    def test_runtime_limit_terminates_command_and_closes_tunnel(self):
        tunnel = MagicMock(); tunnel.poll.return_value = None
        child = MagicMock(); child.poll.return_value = None
        with patch.object(proxy, "ssh_proxy") as context, patch.object(proxy.subprocess, "Popen", return_value=child), patch.object(proxy, "stop_process") as stop, patch.object(proxy.time, "monotonic", side_effect=[0, 2]), contextlib.redirect_stdout(io.StringIO()):
            context.return_value.__enter__.return_value = ("socks5h://127.0.0.1:1080", tunnel)
            with self.assertRaisesRegex(RuntimeError, "Maximum command runtime"):
                proxy.run_command(["command"], "root@example.com", max_runtime=1)
            stop.assert_called_once_with(child)
            context.return_value.__exit__.assert_called_once()

    def test_dead_tunnel_and_invalid_arguments_fail_before_running_command(self):
        process = MagicMock(); process.poll.return_value = 255
        with self.assertRaises(RuntimeError):
            proxy.wait_for_proxy(process, 1080, 1)
        for host in ("", "-oProxyCommand=bad", "user@host extra"):
            with self.subTest(host=host), patch.object(proxy.subprocess, "Popen") as spawn:
                with self.assertRaises(ValueError):
                    with proxy.ssh_proxy(host):
                        pass
                spawn.assert_not_called()
        with self.assertRaises(ValueError):
            proxy.run_command([], "root@example.com")


if __name__ == "__main__":
    unittest.main()
