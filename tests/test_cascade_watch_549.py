"""Offline checks for the separately installed observer. No network or live state."""
from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

ROOT = Path(__file__).resolve().parents[1] / "scripts" / "cascade_watch"
spec = importlib.util.spec_from_file_location("cascade_watch", ROOT / "watch.py")
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)


class CascadeWatchTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.config = Path(folder.name) / "routes.json"
        self.state = Path(folder.name) / "state.json"
        self.raw = json.loads((ROOT / "routes.example.json").read_text(encoding="utf-8"))
        self.raw["admin_id"] = 123
        self.config.write_text(json.dumps(self.raw), encoding="utf-8")
        self.cfg = watch.load_config(self.config)
        self.log = io.StringIO()
        self.enterContext(redirect_stdout(self.log))
        self.enterContext(redirect_stderr(self.log))

    def test_strict_settings(self):
        for field, value in [("admin_id", -1), ("admin_id", [123]), ("admin_id", True),
                             ("endpoint", "http://example.invalid/"), ("endpoint", "https://a@b.invalid/"),
                             ("endpoint", "https://a.invalid/?secret=x"), ("routes", {"by": {}})]:
            self.config.write_text(json.dumps({**self.raw, field: value}), encoding="utf-8")
            with self.assertRaises(ValueError):
                watch.load_config(self.config)
        self.raw["routes"]["lv"]["port"] = self.raw["routes"]["by"]["port"]
        self.config.write_text(json.dumps(self.raw), encoding="utf-8")
        with self.assertRaises(ValueError):
            watch.load_config(self.config)

    @patch.object(watch, "telegram")
    @patch.object(watch.subprocess, "run")
    def test_dry_probes_use_three_remote_dns_ports_without_secrets_or_writes(self, run, telegram):
        run.side_effect = [
            subprocess.CompletedProcess([], 0, (route["expected_ip"] + "\n\n200").encode())
            for route in self.raw["routes"].values()
        ]
        with patch.object(watch, "load_state", side_effect=AssertionError), \
                patch.object(watch, "save_state", side_effect=AssertionError), \
                patch.dict(watch.os.environ, {"NO_PROXY": "*", "HTTPS_PROXY": "unused"}, clear=True), \
                patch.object(watch.sys, "argv", ["watch", "--dry-run", "--config", str(self.config)]):
            self.assertEqual(watch.main(), 0)
        self.assertEqual(run.call_count, 3)
        for call, route in zip(run.call_args_list, self.raw["routes"].values()):
            argv = call.args[0]
            self.assertEqual(argv[:2], ["/usr/bin/curl", "--disable"])
            self.assertEqual(argv[argv.index("--socks5-hostname") + 1], f"127.0.0.1:{route['port']}")
            self.assertEqual(argv[argv.index("--noproxy") + 1], "")
            self.assertEqual(argv[argv.index("--proto") + 1], "=https")
            self.assertEqual(argv[argv.index("--url") + 1], self.cfg["endpoint"])
            self.assertEqual(call.kwargs["env"], {})
            self.assertFalse({"--insecure", "-k", "-L", "--location"} & set(argv))
        telegram.assert_not_called()
        self.assertNotIn("192.0.2.1", self.log.getvalue())

    @patch.object(watch.subprocess, "run")
    def test_invalid_ip_redirect_and_transport_never_fall_back(self, run):
        run.side_effect = [
            subprocess.CompletedProcess([], 0, b"198.51.100.1\n200"),
            subprocess.CompletedProcess([], 0, b"garbage\n200"),
            subprocess.CompletedProcess([], 0, b"192.0.2.1\n302"),
            subprocess.CompletedProcess([], 60, b"192.0.2.1\n200"),
            subprocess.TimeoutExpired("sensitive", 12),
        ]
        for expected in ["mismatch", "response", "response", "transport", "transport"]:
            self.assertEqual(watch.probe(self.cfg["endpoint"], self.cfg["routes"]["by"]), expected)
        self.assertEqual(run.call_count, 5)

    @patch.object(watch, "telegram")
    @patch.object(watch, "probe")
    def test_streak_recovery_and_retry_across_runs(self, probe, telegram):
        telegram.side_effect = [False, True, True]

        def cycle(by):
            probe.side_effect = [by, "ok", "ok"]
            return watch.check(self.cfg, "local-secret", self.state)

        for result in ["transport", "transport", "ok", "transport", "mismatch"]:
            self.assertEqual(cycle(result), 0)
        telegram.assert_not_called()
        self.assertEqual(cycle("transport"), 2)
        self.assertEqual(watch.load_state(self.state, 123)["by"]["pending"], 1)
        self.assertEqual(cycle("transport"), 0)
        self.assertEqual(telegram.call_args_list[0], telegram.call_args_list[1])
        self.assertIn("Беларусь", telegram.call_args.args[2])
        for result in ["transport", "ok", "transport", "ok"]:
            cycle(result)
        self.assertEqual(telegram.call_count, 2)
        cycle("ok")
        cycle("ok")
        self.assertEqual(telegram.call_count, 3)
        self.assertIn("восстановлена", telegram.call_args.args[2])
        for call in telegram.call_args_list:
            self.assertEqual(call.args[1], 123)
            self.log.write(call.args[2])
        text = self.log.getvalue() + self.state.read_text(encoding="utf-8")
        for value in ["local-secret", "192.0.2.1", "11001", self.cfg["endpoint"]]:
            self.assertNotIn(value, text)

    @patch.object(watch, "telegram")
    @patch.object(watch, "probe")
    def test_outage_and_recovery_during_telegram_failure(self, probe, telegram):
        telegram.side_effect = [False, False, False, True]
        for result, code in zip(["transport"] * 3 + ["ok"] * 4, (0, 0, 2, 2, 2, 0, 0)):
            probe.side_effect = ["ok", result, "ok"]
            self.assertEqual(watch.check(self.cfg, "local-secret", self.state), code)
        self.assertEqual(telegram.call_count, 4)
        self.assertEqual(telegram.call_args_list[-1], telegram.call_args_list[-2])
        text = telegram.call_args.args[2]
        self.assertIn("Латвия", text)
        self.assertLess(text.index("проверка не проходила"), text.index("работа восстановлена"))
        self.assertEqual(watch.load_state(self.state, 123)["lv"]["pending"], 0)

    @patch.object(watch, "telegram")
    @patch.object(watch, "probe")
    def test_recipient_change_and_legacy_state_require_fresh_confirmation(self, probe, telegram):
        telegram.side_effect = [False, True]
        for _ in range(watch.FAILURES):
            probe.side_effect = ["transport", "ok", "ok"]
            watch.check(self.cfg, "local-secret", self.state)
        self.cfg["admin_id"] = 9876543210
        probe.side_effect = ["transport", "ok", "ok"]
        self.assertEqual(watch.check(self.cfg, "local-secret", self.state), 0)
        self.assertEqual(telegram.call_count, 1)
        self.assertNotIn("9876543210", self.state.read_text(encoding="utf-8"))
        legacy = {key: {"down": True, "streak": 0, "pending": True} for key in watch.ROUTES}
        self.state.write_text(json.dumps(legacy), encoding="utf-8")
        for _ in range(watch.FAILURES - 1):
            probe.side_effect = ["ok", "ok", "transport"]
            self.assertEqual(watch.check(self.cfg, "local-secret", self.state), 0)
        self.assertEqual(telegram.call_count, 1)
        probe.side_effect = ["ok", "ok", "transport"]
        self.assertEqual(watch.check(self.cfg, "local-secret", self.state), 0)
        self.assertEqual(telegram.call_count, 2)
        self.assertEqual(telegram.call_args.args[1], 9876543210)
        self.assertNotIn("Беларусь", telegram.call_args.args[2])
        self.assertIn("Германия", telegram.call_args.args[2])

    def test_pending_summary_bounded_during_flapping(self):
        item = {"down": False, "streak": 0, "pending": watch.MAX_PENDING - 1}
        for failed in (True, False, True):
            for _ in range(watch.FAILURES if failed else watch.RECOVERIES):
                watch.advance(item, failed)
        self.assertEqual(item["pending"], watch.MAX_PENDING)
        self.assertIn("не менее", watch.describe(item))
        self.assertIn("затем проверка не проходит", watch.describe(item))

    @patch.object(watch, "telegram")
    @patch.object(watch.subprocess, "run")
    def test_systemd_credential_paths_and_curl_replies(self, run, telegram):
        directory = self.config.parent
        (directory / "bot-token").write_text("123:" + "a" * 24 + "\n", encoding="ascii")
        self.raw["routes"]["lv"]["expected_ip"] = "2001:db8::1"
        self.config.write_text(json.dumps(self.raw), encoding="utf-8")
        run.side_effect = [subprocess.CompletedProcess([], 0, data) for data in (
            b"192.0.2.1\n200", b"2001:0db8::1\r\n\n200", b"203.0.113.1\n\n200")]
        check = watch.check
        with patch.dict(watch.os.environ, {"CREDENTIALS_DIRECTORY": str(directory)}, clear=True), \
                patch.object(watch.sys, "argv", ["watch"]), \
                patch.object(watch, "check", side_effect=lambda cfg, token: check(cfg, token, self.state)):
            self.assertEqual(watch.main(), 0)
        for entry in watch.load_state(self.state, 123).values():
            self.assertEqual(entry, {"pending": 0, "streak": 0, "down": False})
        telegram.assert_not_called()
        self.assertEqual(run.call_count, 3)
        self.assertNotIn("a" * 24, self.log.getvalue() + self.state.read_text(encoding="utf-8"))

    @patch.object(watch.http.client, "HTTPSConnection")
    def test_delivery_requires_private_admin_confirmation(self, https):
        conn = https.return_value
        response = conn.getresponse.return_value
        response.status = 200
        response.read.side_effect = [b'{"ok":false}', b'{"ok":true,"result":{"chat":{"id":987}}}',
                                     b'{"ok":true,"result":{"chat":{"id":123}}}']
        for expected in (False, False, True):
            self.assertIs(watch.telegram("local-secret", 123, "test"), expected)
        self.assertEqual(https.call_args.args, ("api.telegram.org",))
        self.assertEqual(parse_qs(conn.request.call_args.kwargs["body"]), {"chat_id": ["123"], "text": ["test"]})
        conn.request.side_effect = OSError("local-secret")
        self.assertFalse(watch.telegram("local-secret", 123, "test"))
        self.assertNotIn("local-secret", self.log.getvalue())


if __name__ == "__main__":
    unittest.main()
