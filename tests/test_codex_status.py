from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from engine import codex_wrap, diagnose, problems


class CodexStatusTests(unittest.TestCase):
    def test_runtime_config_keeps_ssh_user_and_login_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(codex_wrap, "APP_DIR", Path(tmp)),
                mock.patch.object(codex_wrap, "ssh_bind_ip", return_value="0.0.0.0"),
                mock.patch.object(codex_wrap, "_extra_proxy_ports", return_value=[]),
            ):
                path = codex_wrap.write_runtime_config(
                    {"ssh_host": "lab", "ssh_user": "alice", "direct_ssh": True},
                    17991,
                )
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["ssh_user"], "alice")
            self.assertIn("deviceauth/usercode", data["probe_urls"]["login"])

    def test_status_file_prefers_discovered_then_latest_actual_port(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "CodexNetwork"
            old = root / "lab-17990" / "status.json"
            new = root / "lab-17991" / "status.json"
            old.parent.mkdir(parents=True)
            new.parent.mkdir(parents=True)
            old.write_text("{}", encoding="utf-8")
            new.write_text("{}", encoding="utf-8")
            new.touch()
            cfg = {"ssh_host": "lab", "codex_discovered_port": 17990}
            with mock.patch.dict(codex_wrap.os.environ, {"LOCALAPPDATA": tmp}):
                self.assertEqual(codex_wrap.local_codex_status_file(cfg), old)
                old.unlink()
                self.assertIsNone(codex_wrap.local_codex_status_file(cfg, 17990))

    def test_live_watchdog_beats_discovered_stopped_port(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'CodexNetwork'
            for port in (17990, 17991):
                folder = root / f'lab-{port}'
                folder.mkdir(parents=True)
                (folder / 'status.json').write_text('{}')
            cfg = {'ssh_host': 'lab', 'codex_discovered_port': 17990}
            with mock.patch.dict(codex_wrap.os.environ, {'LOCALAPPDATA': tmp}), \
                 mock.patch.object(codex_wrap, '_watch_lock_held', side_effect=lambda p: p.parent.name == 'lab-17991'):
                self.assertEqual(codex_wrap.local_codex_status_file(cfg), root / 'lab-17991/status.json')

    def test_record_rejects_stale_health_and_uses_os_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "CodexNetwork" / "lab-17991"
            folder.mkdir(parents=True)
            checked = dt.datetime(2026, 10, 20, 10, 0, tzinfo=dt.timezone.utc)
            (folder / "status.json").write_text(
                json.dumps({"status": "healthy", "checked_at": checked.isoformat()}),
                encoding="utf-8",
            )
            (folder / "watch.lock").write_bytes(b"0")
            cfg = {"ssh_host": "lab", "codex_discovered_port": 17991}
            with (
                mock.patch.dict(codex_wrap.os.environ, {"LOCALAPPDATA": tmp}),
                mock.patch.object(codex_wrap, "_watch_lock_held", return_value=True) as lock_check,
            ):
                record = codex_wrap.codex_status_record(
                    cfg, now=checked + dt.timedelta(seconds=121)
                )
            self.assertFalse(record["_fresh"])
            self.assertTrue(record["_running"])
            lock_check.assert_called_with(folder / "watch.lock")

    def test_healthy_transport_is_ok_without_claiming_account_login(self) -> None:
        record = {
            "status": "healthy",
            "remote_probes": {"login": {"usable": True}},
            "_port": 17991,
            "_path": "x/status.json",
            "_fresh": True,
            "_running": True,
        }
        with mock.patch.object(codex_wrap, "codex_status_record", return_value=record):
            item = diagnose._codex_status({})
        self.assertEqual(item["status"], "ok")
        self.assertTrue(item["transport_only"])
        self.assertIn("网络链路", item["detail"])
        self.assertNotIn("重新登录", item["detail"])
        self.assertNotIn("重启", item["detail"])
        self.assertFalse(item['login_verified'])

    def test_old_healthy_watchdog_is_not_a_fault_or_upgrade_requirement(self) -> None:
        record = {'status': 'healthy', '_port': 17991, '_fresh': True, '_running': True,
                  'remote_probes': {'chatgpt': {'usable': True}}}
        with mock.patch.object(codex_wrap, 'codex_status_record', return_value=record):
            item = diagnose._codex_status({})
        self.assertEqual(item['status'], 'ok')
        self.assertTrue(item.get('transport_only'))
        self.assertIn('未提供', item['monitor_note'])
        self.assertNotIn('请修复', item['detail'])
        self.assertFalse(diagnose._broken(item))

    def test_status_array_is_handled_as_unreadable(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'lab-17991/status.json'
            path.parent.mkdir()
            path.write_text('[]')
            with mock.patch.object(codex_wrap, 'local_codex_status_file', return_value=path):
                self.assertTrue(codex_wrap.codex_status_record({})['_read_error'])

    def test_runtime_config_keeps_user_embedded_in_host(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            with mock.patch.object(codex_wrap, 'APP_DIR', Path(folder)), \
                 mock.patch.object(codex_wrap, 'ssh_bind_ip', return_value='0.0.0.0'), \
                 mock.patch.object(codex_wrap, '_extra_proxy_ports', return_value=[]):
                path = codex_wrap.write_runtime_config({'ssh_host': 'alice@lab'}, 17991)
            self.assertEqual(json.loads(path.read_text())['ssh_user'], 'alice')

    @unittest.skipUnless(codex_wrap.os.name == 'nt', 'Windows lock semantics')
    def test_live_os_lock_is_detected_and_probe_releases_its_lock(self) -> None:
        import msvcrt
        with tempfile.TemporaryDirectory() as folder:
            lock = Path(folder) / 'watch.lock'
            lock.write_bytes(b'0')
            with lock.open('r+b') as stream:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                try:
                    self.assertTrue(codex_wrap._watch_lock_held(lock))
                finally:
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            self.assertFalse(codex_wrap._watch_lock_held(lock))
            self.assertFalse(codex_wrap._watch_lock_held(lock))

    def test_degraded_repair_exit_is_not_ok(self) -> None:
        self.assertEqual(diagnose._codex_repair_result(2)["status"], "warn")

    def test_transport_only_with_stale_session_offers_targeted_restart(self) -> None:
        scope = {
            "lab_services": True,
            "need_campus_with_chatgpt": False,
            "cursor": False,
            "codex": True,
            "ydrive": False,
        }
        snap = {
            "lab": True,
            "captive": {"status": "ok"},
            "network_summary": {"kind": "online"},
            "ssh": {"status": "ok"},
            "cursor": {"status": "na"},
            "codex": {
                "status": "ok",
                "transport_only": True,
                "detail": "HTTPS 隧道探测通过；尚未验证登录",
                "runtime": {"needs_restart": 2},
            },
        }
        cfg = {"ssh_host": "lab", "codex_enabled": True}
        with mock.patch.object(problems.roles, "effective_scope", return_value=scope):
            rows = problems.from_snapshot(cfg, snap)
        item = next(row for row in rows if row["key"] == "codex")
        self.assertTrue(item["actionable"])
        self.assertEqual(item["button"], "刷新过期会话")
        self.assertTrue(item["confirm"])
        self.assertEqual(item['extra_button'], '登录帮助')
        self.assertEqual(item['user_status'], 'need_action')
        self.assertIn('codex', problems.actionable_keys(rows))
        self.assertIn('任务会中断', item['next_action'])
        self.assertIn('代理设置过期', item['repair_plan'][0])

    def test_unverified_health_does_not_hide_actual_failures(self) -> None:
        cases = [
            ({'status': 'error', '_running': True, '_fresh': True, 'error': 'connection refused'}, 'err'),
            ({'status': 'healthy', '_running': True, '_fresh': False}, 'warn'),
            ({'status': 'healthy', '_running': False, '_fresh': True}, 'off'),
        ]
        for state, expected in cases:
            with self.subTest(expected=expected), mock.patch.object(
                    codex_wrap, 'codex_status_record', return_value={**state, '_port': 17991}):
                self.assertEqual(diagnose._codex_status({})['status'], expected)

    def test_healthy_codex_manual_repair_is_skipped_without_touching_tunnel(self) -> None:
        cfg = {'ssh_host': 'lab', 'codex_enabled': True}
        previous = {
            'problems': [{'key': 'codex'}], 'lab': True,
            'captive': {'status': 'ok'}, 'captive_info': {},
            'network_summary': {'kind': 'online'},
            'codex': {'status': 'ok', 'transport_only': True, 'detail': 'network healthy'},
        }
        with mock.patch.object(codex_wrap, 'run_codex') as repair, \
             mock.patch.object(diagnose.cisco, 'sync_lab_bind') as bind, \
             mock.patch.object(diagnose, 'snapshot') as check:
            result = diagnose.repair_one(cfg, 'codex', lambda _: None, current_snap=previous)
        self.assertTrue(result['repair']['skipped'])
        repair.assert_not_called()
        bind.assert_not_called()
        check.assert_not_called()


if __name__ == "__main__":
    unittest.main()
