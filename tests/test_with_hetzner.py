import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import requests

SCRIPT = Path(__file__).resolve().parents[1] / "with-hetzner.py"
spec = importlib.util.spec_from_file_location("with_hetzner", SCRIPT)
cloud = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cloud)
RUN = "a" * 32


def server(run=RUN, expires=100, server_id=123):
    return {"id": server_id, "name": "pr-proxy-" + run, "status": "running",
            "labels": {"managed-by": cloud.OWNER, "run-id": run, "expires-at": str(expires)},
            "public_net": {"ipv4": {"id": 77, "ip": "8.8.8.8"}}}


class FakeAPI:
    def __init__(self, create_error=None):
        self.items = []
        self.calls = []
        self.create_error = create_error
        self.payload = None
        self.auto_delete = True

    def request(self, method, path, **kwargs):
        self.calls.append((method, path))
        if method == "POST":
            self.payload = kwargs["json"]
            entry = server(self.payload["labels"]["run-id"])
            entry.update(name=self.payload["name"], labels=self.payload["labels"])
            self.items.append(entry)
            if self.create_error:
                raise self.create_error
            return {"server": entry}
        if path.startswith("/primary_ips/"):
            if method == "PUT":
                self.auto_delete = kwargs["json"]["auto_delete"]
            return {"primary_ip": {"id": 77, "type": "ipv4", "assignee_type": "server", "assignee_id": 123, "auto_delete": self.auto_delete}}
        if method == "DELETE":
            self.items = [s for s in self.items if s["id"] != int(path.rsplit("/", 1)[1])]
            return {}
        raise AssertionError((method, path))

    def server(self, server_id):
        return next((s for s in self.items if s["id"] == server_id), None)

    def servers(self, run_id=None):
        return [s for s in self.items if run_id is None or s["labels"]["run-id"] == run_id]


def fake_keys(directory):
    for name in ("client", "host"):
        (directory / name).write_text(name.upper() + "-PRIVATE-KEY")
        (directory / (name + ".pub")).write_text("ssh-ed25519 " + name + "-PUBLIC-KEY")
    return directory / "client", directory / "host"


class HetznerTests(unittest.TestCase):
    def run_job(self, api, runner=None):
        with patch.object(cloud, "create_keys", side_effect=fake_keys), patch.object(cloud, "wait_for_ssh") as ready, patch.object(cloud.proxy, "run_command", runner or MagicMock(return_value=7)) as run, contextlib.redirect_stdout(io.StringIO()):
            result = cloud.run_ephemeral(api, ["python", "download-pages.py"], server_type="cx23", location="hel1")
        return result, ready, run

    def test_success_preserves_command_status_pins_host_and_deletes_vm(self):
        api = FakeAPI()
        with patch.dict(os.environ, {"HCLOUD_TOKEN": "API-SECRET", "GOOGLE_MAPS_API_KEY": "GOOGLE-SECRET"}):
            result, ready, run = self.run_job(api)
        self.assertEqual(result, 7)
        self.assertEqual(api.items, [])
        self.assertEqual(api.calls.count(("POST", "/servers")), 1)
        self.assertIn(("DELETE", "/servers/123"), api.calls)
        self.assertNotIn("API-SECRET", api.payload["user_data"])
        self.assertNotIn("GOOGLE-SECRET", api.payload["user_data"])
        self.assertNotIn("CLIENT-PRIVATE-KEY", api.payload["user_data"])
        self.assertIn("HOST-PRIVATE-KEY", api.payload["user_data"])
        self.assertNotIn("HCLOUD_TOKEN", run.call_args.kwargs["environment"])
        self.assertEqual(run.call_args.kwargs["environment"]["GOOGLE_MAPS_API_KEY"], "GOOGLE-SECRET")
        self.assertIsNotNone(run.call_args.kwargs["known_hosts_file"])
        self.assertFalse(run.call_args.kwargs["identity_file"].parent.exists())
        self.assertEqual(run.call_args.kwargs["max_runtime"], 21600)
        ready.assert_called_once()

    def test_command_errors_and_interruptions_still_delete_vm(self):
        for error in (RuntimeError("command failed"), KeyboardInterrupt()):
            api = FakeAPI()
            with self.subTest(error=type(error).__name__), self.assertRaises(type(error)):
                self.run_job(api, MagicMock(side_effect=error))
            self.assertEqual(api.items, [])

    def test_ambiguous_create_failure_discovers_own_vm_and_never_retries_post(self):
        api = FakeAPI(cloud.CloudError("POST timeout"))
        with self.assertRaisesRegex(cloud.CloudError, "POST timeout"):
            self.run_job(api)
        self.assertEqual(api.items, [])
        self.assertEqual(api.calls.count(("POST", "/servers")), 1)

    def test_readiness_failure_deletes_vm_without_running_command(self):
        api = FakeAPI()
        with patch.object(cloud, "create_keys", side_effect=fake_keys), patch.object(cloud, "wait_for_ssh", side_effect=cloud.CloudError("not ready")), patch.object(cloud.proxy, "run_command") as run, contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(cloud.CloudError, "not ready"):
                cloud.run_ephemeral(api, ["command"], server_type="cx23", location="hel1")
            run.assert_not_called()
        self.assertEqual(api.items, [])

    def test_cleanup_failure_is_reported_even_after_successful_command(self):
        api = FakeAPI()
        with patch.object(cloud, "cleanup_run", side_effect=cloud.CloudError("API unavailable")):
            with self.assertRaisesRegex(cloud.CloudError, "Cleanup failed.*check the Hetzner console"):
                self.run_job(api)
        self.assertEqual(len(api.items), 1)

    def test_cleanup_is_dry_run_by_default_and_only_deletes_expired_owned_servers(self):
        api = FakeAPI()
        api.items = [server(expires=99), server("b" * 32, expires=101, server_id=124)]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cloud.cleanup_expired(api, now=100), 1)
            self.assertEqual(len(api.items), 2)
            self.assertEqual(cloud.cleanup_expired(api, now=100, apply=True), 1)
        self.assertEqual([s["id"] for s in api.items], [124])

    def test_ownership_mismatch_is_never_deleted(self):
        for change in ({"name": "unrelated"}, {"id": True}, {"labels": {}}, {"labels": None}):
            entry = server() | change
            api = FakeAPI(); api.items = [entry]
            with self.subTest(change=change), self.assertRaises(cloud.CloudError):
                cloud.delete_server(api, entry)
            self.assertEqual(api.calls, [])
        with self.assertRaises(cloud.CloudError):
            cloud.owned_server(server(), "b" * 32)

    def test_auto_allocated_ip_is_configured_for_deletion_with_vm(self):
        api = FakeAPI(); api.auto_delete = False
        self.run_job(api)
        self.assertTrue(api.auto_delete)
        self.assertIn(("PUT", "/primary_ips/77"), api.calls)

    def test_orphan_cleanup_also_guards_ip_auto_deletion(self):
        api = FakeAPI(); api.items = [server()]; api.auto_delete = False
        with contextlib.redirect_stdout(io.StringIO()):
            cloud.cleanup_expired(api, now=101, apply=True)
        self.assertTrue(api.auto_delete)
        self.assertLess(api.calls.index(("PUT", "/primary_ips/77")), api.calls.index(("DELETE", "/servers/123")))

    def test_cleanup_keeps_vm_if_ip_auto_deletion_cannot_be_confirmed(self):
        api = FakeAPI(); api.items = [server()]
        with patch.object(cloud, "require_auto_delete_ip", side_effect=cloud.CloudError("IP status unknown")):
            with self.assertRaisesRegex(cloud.CloudError, "IP status unknown"):
                cloud.delete_server(api, api.items[0])
        self.assertEqual(len(api.items), 1)
        self.assertNotIn(("DELETE", "/servers/123"), api.calls)

    def test_expiry_is_rechecked_at_the_delete_boundary(self):
        api = FakeAPI(); old = server(expires=99); api.items = [server(expires=200)]
        self.assertFalse(cloud.delete_server(api, old, expired_before=100))
        self.assertEqual(api.calls, [])

    def test_non_public_vm_address_is_rejected(self):
        api = FakeAPI()
        entry = server(); entry["public_net"]["ipv4"]["ip"] = "127.0.0.1"
        api.items = [entry]
        with self.assertRaisesRegex(cloud.CloudError, "public IPv4"):
            cloud.wait_for_server(api, 123, RUN, time.monotonic() + 1)

    def test_control_plane_ignores_proxy_env_does_not_retry_or_follow_redirects_and_redacts(self):
        with cloud.requests.Session() as session, patch.object(cloud.requests, "Session", return_value=session):
            api = cloud.Hetzner("API-SECRET")
            self.assertFalse(session.trust_env)
            with patch.object(session, "request", side_effect=requests.ConnectionError("API-SECRET PRIVATE-KEY")) as request:
                with self.assertRaises(cloud.CloudError) as raised:
                    api.request("POST", "/servers", json={"user_data": "PRIVATE-KEY"})
                self.assertNotIn("SECRET", str(raised.exception))
                self.assertNotIn("PRIVATE-KEY", str(raised.exception))
                self.assertFalse(request.call_args.kwargs["allow_redirects"])
                request.assert_called_once()

    def test_api_pagination_and_404(self):
        api = cloud.Hetzner("token")
        self.addCleanup(api.close)
        with patch.object(api, "request", side_effect=[{"servers": [server()], "meta": {"pagination": {"next_page": 2}}}, {"servers": [], "meta": {"pagination": {"next_page": None}}}]):
            self.assertEqual(len(list(api.servers())), 1)
        with patch.object(api, "request", return_value=None):
            self.assertIsNone(api.server(123))

    def test_key_generation_and_cloud_config_contain_no_long_lived_client_secret(self):
        with tempfile.TemporaryDirectory() as temporary:
            client, host = cloud.create_keys(Path(temporary))
            config = json.loads(cloud.cloud_config(client, host).split("\n", 1)[1])
            self.assertFalse(config["ssh_pwauth"])
            self.assertEqual(config["chpasswd"], {"expire": False})
            bootstrap = config["runcmd"][0]
            self.assertEqual(bootstrap[:2], ["sh", "-c"])
            self.assertIn('chage -d "$(date +%Y-%m-%d)" -M -1 -E -1 root && ', bootstrap[2])
            self.assertIn("install -d -o root -g root -m 0755 /run/sshd && /usr/sbin/sshd -t && "
                          "systemctl restart ssh && touch /run/running-proxy-ready", bootstrap[2])
            self.assertLess(bootstrap[2].index("chage"), bootstrap[2].index("touch /run/running-proxy-ready"))
            self.assertEqual(config["ssh_genkeytypes"], [])
            self.assertEqual(config["ssh_keys"]["ed25519_public"], host.with_suffix(".pub").read_text().strip())
            self.assertNotIn(client.read_text(), json.dumps(config))
            self.assertEqual(client.stat().st_mode & 0o777, 0o600)

    def test_invalid_timeouts_and_missing_command_do_not_allocate(self):
        api = FakeAPI()
        for duration in (0, -1, 86401, float("inf"), float("nan")):
            with self.subTest(duration=duration), self.assertRaises(ValueError):
                cloud.run_ephemeral(api, ["command"], server_type="cx23", location="hel1", max_runtime=duration)
        with self.assertRaises(ValueError):
            cloud.run_ephemeral(api, [], server_type="cx23", location="hel1")
        self.assertEqual(api.calls, [])


if __name__ == "__main__":
    unittest.main()
