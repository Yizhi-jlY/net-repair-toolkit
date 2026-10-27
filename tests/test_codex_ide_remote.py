import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "resources/tools/codex-ide-remote.py"
SPEC = importlib.util.spec_from_file_location("codex_ide_remote", SCRIPT)
ide = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ide)


def make_extension(home, channel="stable", version="1.2.3", *, main=True, webview=False):
    server = ".vscode-server" if channel == "stable" else ".vscode-server-insiders"
    package = home / server / "extensions" / f"openai.chatgpt-{version}"
    package.mkdir(parents=True)
    manifest = {
        "publisher": "openai",
        "name": "chatgpt",
        "version": version,
        "main": "dist/extension",
    }
    (package / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
    if main:
        (package / "dist").mkdir()
        (package / "dist/extension.js").write_text("module.exports = {};", encoding="utf-8")
    if webview:
        (package / "webview").mkdir()
        (package / "webview/index.html").write_text(
            '<script src="./app.js"></script><link href="style.css">', encoding="utf-8"
        )
        (package / "webview/app.js").write_text("", encoding="utf-8")
        (package / "webview/style.css").write_text("", encoding="utf-8")
    return package


def make_cli(home, channel="stable"):
    server = ".vscode-server" if channel == "stable" else ".vscode-server-insiders"
    cli = home / server / "bin/commit123/bin/code-server"
    cli.parent.mkdir(parents=True, exist_ok=True)
    cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    cli.chmod(0o755)
    return cli


class CodexIdeRemoteTests(unittest.TestCase):
    def idle(self):
        return patch.object(ide, "inspect_codex_processes", return_value={"status": "idle", "count": 0})

    def test_check_is_read_only_and_does_not_claim_ui_is_working(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            make_extension(home)
            before = sorted((str(p.relative_to(home)), p.stat().st_mtime_ns) for p in home.rglob("*"))
            with self.idle():
                result = ide.diagnose(home)
            after = sorted((str(p.relative_to(home)), p.stat().st_mtime_ns) for p in home.rglob("*"))
            self.assertEqual(result["status"], "files_ok_ui_unverified")
            self.assertFalse(result["ui_verified"])
            self.assertEqual(result["issues"], [])
            self.assertEqual(before, after)

    def test_missing_main_and_webview_resource_are_reported(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            make_extension(home, main=False)
            package = make_extension(home, version="2.0.0", webview=True)
            (package / "webview/app.js").unlink()
            with self.idle():
                result = ide.diagnose(home)
            kinds = {issue["kind"] for issue in result["issues"]}
            self.assertIn("entrypoint_missing", kinds)
            self.assertIn("webview_asset_missing", kinds)
            self.assertEqual(result["status"], "extension_files_invalid")

    def test_absent_webview_is_not_assumed_broken(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            make_extension(home)
            with self.idle():
                result = ide.diagnose(home)
            self.assertNotIn("webview_index_missing", {item["kind"] for item in result["issues"]})

    def test_inspect_extension_is_a_standalone_package_check(self):
        with tempfile.TemporaryDirectory() as folder:
            package = make_extension(Path(folder), version="26.1007.21434-linux-x64")
            result = ide.inspect_extension(package)
            self.assertEqual(result["name"], "chatgpt")
            self.assertEqual(result["version"], "26.1007.21434-linux-x64")
            self.assertEqual(result["issues"], [])

    def test_generic_could_not_start_text_does_not_prove_ui_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            make_extension(home)
            log = home / ".vscode-server/data/logs/20260101T010101/exthost/openai.chatgpt/user.log"
            log.parent.mkdir(parents=True)
            log.write_text(
                "User prompt: Codex could not start. The extension could not start its user interface.",
                encoding="utf-8",
            )
            with self.idle():
                result = ide.diagnose(home)
            self.assertEqual(result["status"], "files_ok_ui_unverified")
            self.assertEqual(sum(result["log_signals"]["counts"].values()), 0)

    def test_logs_are_classified_without_leaking_contents(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            make_extension(home)
            log = home / ".vscode-server/data/logs/20260101T010101/exthost1/exthost.log"
            log.parent.mkdir(parents=True)
            secret = "very-secret-token-and-prompt"
            log.write_text(
                f"{secret}\nstage=renderer reason=renderer_ready_timeout\n"
                "Webview renderer did not become ready.\n",
                encoding="utf-8",
            )
            with self.idle():
                result = ide.diagnose(home)
            encoded = json.dumps(result)
            self.assertNotIn(secret, encoded)
            self.assertEqual(result["log_signals"]["counts"]["renderer_ready_timeout"], 1)
            self.assertEqual(result["log_signals"]["counts"]["webview_renderer_not_ready"], 1)
            self.assertIn(".vscode-server/data/logs/", result["log_signals"]["files"][0]["path"])
            self.assertEqual(result["status"], "ui_failure_detected")

    def test_repair_refuses_busy_and_unknown_process_state_without_writes(self):
        for state in ({"status": "active", "count": 1}, {"status": "unknown", "count": None}):
            with self.subTest(state=state["status"]), tempfile.TemporaryDirectory() as folder:
                home = Path(folder)
                make_extension(home, main=False)
                make_cli(home)
                with patch.object(ide, "inspect_codex_processes", return_value=state), \
                     patch.object(ide.subprocess, "run") as run:
                    result = ide.repair(home)
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["reason"], "codex_running" if state["status"] == "active" else "process_state_unknown")
                run.assert_not_called()
                self.assertFalse((home / ".local").exists())

    def test_process_filter_excludes_other_uid_and_non_codex(self):
        class FakeFile:
            def __init__(self, text=""):
                self.text = text

            def read_text(self, **_kwargs):
                return self.text

        class FakeProcess:
            name = "123"

            def __init__(self, uid, comm):
                self.uid = uid
                self.comm = comm

            def stat(self):
                return SimpleNamespace(st_uid=self.uid)

            def __truediv__(self, name):
                return FakeFile(self.comm if name == "comm" else "")

        self.assertEqual(ide._read_codex_candidate(FakeProcess(2000, "codex"), 1000), ("skip", None))
        self.assertEqual(ide._read_codex_candidate(FakeProcess(1000, "node"), 1000), ("skip", None))

    def test_live_process_with_missing_exe_is_unknown_not_gone(self):
        with tempfile.TemporaryDirectory() as folder:
            process = Path(folder) / "123"
            process.mkdir()
            (process / "comm").write_text("codex\n", encoding="utf-8")
            (process / "stat").write_text(
                "123 (codex) S " + " ".join(["0"] * 19), encoding="utf-8"
            )
            classification, record = ide._read_codex_candidate(process, process.stat().st_uid)
            self.assertEqual(classification, "unknown")
            self.assertIsNone(record)

    def test_diagnose_advertises_explicit_stop_repair_only_when_safe(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            make_extension(home)
            make_cli(home)
            active = {"status": "active", "count": 1, "stop_safe": True}
            with patch.object(ide, "inspect_codex_processes", return_value=active), \
                 patch.object(ide, "_pidfd_available", return_value=True):
                result = ide.diagnose(home)
            self.assertFalse(result["can_repair"])
            self.assertTrue(result["can_repair_after_stop"])

    def test_default_repair_never_stops_running_codex(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            make_extension(home)
            make_cli(home)
            active = {"status": "active", "count": 1, "stop_safe": True}
            with patch.object(ide, "inspect_codex_processes", return_value=active), \
                 patch.object(ide, "_terminate_codex_records") as terminate:
                result = ide.repair(home)
            self.assertEqual(result["reason"], "codex_running")
            terminate.assert_not_called()

    def test_explicit_stop_mode_stops_then_installs(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            make_extension(home, main=False)
            make_cli(home)
            record = {"pid": 5, "starttime": "10", "uid": 1000, "exe": "/vendor/codex"}
            active_summary = {"status": "active", "count": 1, "stop_safe": True}
            active_scan = {**active_summary, "records": [record]}
            idle_scan = {"status": "idle", "count": 0, "stop_safe": True, "records": []}
            summary = ide._stop_summary("stopped", 1, 1, 0)

            def install(_args, **_kwargs):
                make_extension(home)
                return subprocess.CompletedProcess([], 0, "", "")

            with patch.object(ide, "inspect_codex_processes", return_value=active_summary), \
                 patch.object(ide, "_scan_codex_processes", side_effect=[active_scan, active_scan, idle_scan, idle_scan]), \
                 patch.object(ide, "_pidfd_available", return_value=True), \
                 patch.object(ide, "_terminate_codex_records", return_value=(True, summary)) as terminate, \
                 patch.object(ide.subprocess, "run", side_effect=install), \
                 patch.object(ide.shutil, "copytree") as copytree:
                result = ide.repair(home, stop_codex=True)
            self.assertEqual(result["status"], "needs_reload")
            self.assertEqual(result["stop_summary"], summary)
            self.assertEqual(result["backup_status"], "retained")
            self.assertTrue((Path(result["backup_location"]) / "openai.chatgpt-1.2.3").is_dir())
            copytree.assert_not_called()
            self.assertEqual(terminate.call_args.args, ([record],))
            self.assertIn("deadline", terminate.call_args.kwargs)

    def test_stop_mode_does_not_stop_before_safe_target_and_backup(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            with patch.object(ide, "inspect_codex_processes", return_value={"status": "idle", "count": 0}), \
                 patch.object(ide, "_terminate_codex_records") as terminate:
                result = ide.repair(home, stop_codex=True)
            self.assertEqual(result["status"], "blocked")
            terminate.assert_not_called()

        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            make_extension(home)
            make_cli(home)
            idle = {"status": "idle", "count": 0, "stop_safe": True, "records": []}
            with patch.object(ide, "inspect_codex_processes", return_value=idle), \
                 patch.object(ide, "_scan_codex_processes", return_value=idle), \
                 patch.object(ide, "_prepare_atomic_backup", side_effect=OSError("no backup")), \
                 patch.object(ide, "_terminate_codex_records") as terminate:
                result = ide.repair(home, stop_codex=True)
            self.assertEqual(result["reason"], "backup_failed")
            terminate.assert_not_called()

    def test_atomic_backup_rejects_cross_filesystem(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            extensions = home / ".vscode-server/extensions"
            extensions.mkdir(parents=True)
            state = home / ".local/state/NetRepairToolkit/codex-extension-backups"
            original_stat = Path.stat

            def fake_stat(path, *args, **kwargs):
                value = original_stat(path, *args, **kwargs)
                if path == state:
                    return SimpleNamespace(st_dev=value.st_dev + 1)
                return value

            with patch.object(Path, "stat", fake_stat):
                with self.assertRaises(OSError):
                    ide._prepare_atomic_backup(home, extensions)

    def test_expired_preparation_does_not_stop_codex(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            make_extension(home)
            make_cli(home)
            active = {"status": "active", "count": 1, "stop_safe": True, "records": [{}]}
            with patch.object(ide, "inspect_codex_processes", return_value=active), \
                 patch.object(ide, "_scan_codex_processes", return_value=active), \
                 patch.object(ide, "_pidfd_available", return_value=True), \
                 patch.object(ide.time, "monotonic", side_effect=[100.0, 121.0]), \
                 patch.object(ide, "_terminate_codex_records") as terminate:
                result = ide.repair(home, stop_codex=True)
            self.assertEqual(result["reason"], "preparation_deadline_exceeded")
            self.assertEqual(result["backup_status"], "prepared")
            terminate.assert_not_called()

    def test_partial_atomic_move_is_rolled_back_in_reverse(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            first = make_extension(home, version="1.0.0")
            second = make_extension(home, version="2.0.0")
            make_cli(home)
            active = {"status": "active", "count": 1, "stop_safe": True, "records": [{}]}
            idle = {"status": "idle", "count": 0, "stop_safe": True, "records": []}
            summary = ide._stop_summary("stopped", 1, 1, 0)

            def partial(packages, destination):
                source = Path(packages[0]["path"])
                saved = destination / source.name
                source.rename(saved)
                return False, [(source, saved)]

            with patch.object(ide, "inspect_codex_processes", return_value=active), \
                 patch.object(ide, "_scan_codex_processes", side_effect=[active, active, idle, idle]), \
                 patch.object(ide, "_pidfd_available", return_value=True), \
                 patch.object(ide, "_terminate_codex_records", return_value=(True, summary)), \
                 patch.object(ide, "_atomic_move_packages", side_effect=partial), \
                 patch.object(ide.subprocess, "run") as run:
                result = ide.repair(home, stop_codex=True)
            self.assertEqual(result["reason"], "atomic_backup_failed")
            self.assertEqual(result["rollback_status"], "restored")
            self.assertTrue(first.is_dir())
            self.assertTrue(second.is_dir())
            run.assert_not_called()

    def test_pid_identity_change_and_timeout_are_fail_closed(self):
        record = {"pid": 5, "starttime": "10", "uid": 1000, "exe": "/vendor/codex"}
        with patch.object(ide, "_pidfd_available", return_value=True), \
             patch.object(ide.os, "pidfd_open", return_value=50, create=True), \
             patch.object(ide, "_verify_record", return_value="changed"), \
             patch.object(ide.os, "close"), \
             patch.object(ide.signal, "pidfd_send_signal", create=True) as send:
            ok, summary = ide._terminate_codex_records([record])
        self.assertFalse(ok)
        self.assertEqual(summary["status"], "identity_changed")
        send.assert_not_called()

        with patch.object(ide, "_pidfd_available", return_value=True), \
             patch.object(ide.os, "pidfd_open", return_value=50, create=True), \
             patch.object(ide, "_verify_record", return_value="same"), \
             patch.object(ide, "_wait_for_pidfds", return_value=set()), \
             patch.object(ide.os, "close"), \
             patch.object(ide.signal, "pidfd_send_signal", create=True):
            ok, summary = ide._terminate_codex_records([record])
        self.assertFalse(ok)
        self.assertEqual(summary["status"], "timeout")
        self.assertEqual(summary["remaining_count"], 1)

    def test_stop_mode_blocks_respawn_and_preserves_summary_on_install_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            make_extension(home)
            make_cli(home)
            record = {"pid": 5, "starttime": "10", "uid": 1000, "exe": "/vendor/codex"}
            active = {"status": "active", "count": 1, "stop_safe": True, "records": [record]}
            idle = {"status": "idle", "count": 0, "stop_safe": True, "records": []}
            summary = ide._stop_summary("stopped", 1, 1, 0)
            with patch.object(ide, "inspect_codex_processes", return_value=active), \
                 patch.object(ide, "_scan_codex_processes", side_effect=[active, active, idle, active]), \
                 patch.object(ide, "_pidfd_available", return_value=True), \
                 patch.object(ide, "_terminate_codex_records", return_value=(True, summary)), \
                 patch.object(ide.subprocess, "run") as run:
                result = ide.repair(home, stop_codex=True)
            self.assertEqual(result["reason"], "rollback_pending")
            self.assertEqual(result["stop_summary"]["status"], "respawned")
            run.assert_not_called()

        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            make_extension(home)
            make_cli(home)
            active = {"status": "active", "count": 1, "stop_safe": True, "records": [record]}
            idle = {"status": "idle", "count": 0, "stop_safe": True, "records": []}
            failed = subprocess.CompletedProcess([], 1, "", "")
            with patch.object(ide, "inspect_codex_processes", return_value=active), \
                 patch.object(ide, "_scan_codex_processes", side_effect=[active, active, idle, idle, idle]), \
                 patch.object(ide, "_pidfd_available", return_value=True), \
                 patch.object(ide, "_terminate_codex_records", return_value=(True, summary)), \
                 patch.object(ide.subprocess, "run", return_value=failed):
                result = ide.repair(home, stop_codex=True)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "extension_install_failed")
            self.assertEqual(result["stop_summary"], summary)
            self.assertEqual(result["rollback_status"], "restored")
            self.assertEqual(result["backup_status"], "restored")
            self.assertTrue((home / ".vscode-server/extensions/openai.chatgpt-1.2.3").is_dir())

    def test_installer_timeout_leaves_atomic_backup_pending(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            make_extension(home)
            make_cli(home)
            record = {"pid": 5, "starttime": "10", "uid": 1000, "exe": "/vendor/codex"}
            active = {"status": "active", "count": 1, "stop_safe": True, "records": [record]}
            idle = {"status": "idle", "count": 0, "stop_safe": True, "records": []}
            summary = ide._stop_summary("stopped", 1, 1, 0)
            timeout = subprocess.TimeoutExpired(cmd="code-server", timeout=120)
            with patch.object(ide, "inspect_codex_processes", return_value=active), \
                 patch.object(ide, "_scan_codex_processes", side_effect=[active, active, idle, idle]), \
                 patch.object(ide, "_pidfd_available", return_value=True), \
                 patch.object(ide, "_terminate_codex_records", return_value=(True, summary)), \
                 patch.object(ide.subprocess, "run", side_effect=timeout), \
                 patch.object(ide, "_restore_atomic_backup") as restore:
                result = ide.repair(home, stop_codex=True)
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(result["reason"], "rollback_pending")
            self.assertEqual(result["rollback_status"], "pending")
            self.assertEqual(result["backup_status"], "moved")
            backup = Path(result["backup_location"])
            self.assertTrue((backup / "openai.chatgpt-1.2.3").is_dir())
            self.assertFalse((home / ".vscode-server/extensions/openai.chatgpt-1.2.3").exists())
            restore.assert_not_called()

    def test_no_backup_mode_requires_exact_login_user_before_signals(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            make_extension(home)
            make_cli(home)
            with patch.object(ide, "_current_login_identity", return_value=("jlyao", 2019)), \
                 patch.object(ide, "_scan_codex_processes") as scan, \
                 patch.object(ide, "_terminate_codex_records") as terminate:
                result = ide.repair_without_backup(home, expected_user="jly")
            self.assertEqual(result["reason"], "login_user_mismatch")
            self.assertEqual(result["backup_status"], "disabled")
            scan.assert_not_called()
            terminate.assert_not_called()

    def test_no_backup_mode_stops_confirmed_user_and_uses_exact_cli_args(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            package = make_extension(home, main=False)
            cli = make_cli(home)
            record = {"pid": 5, "starttime": "10", "uid": 2019, "exe": "/vendor/codex"}
            active = {"status": "active", "count": 1, "stop_safe": True, "records": [record]}
            idle = {"status": "idle", "count": 0, "stop_safe": True, "records": []}
            summary = ide._stop_summary("stopped", 1, 1, 0)

            def install(args, **kwargs):
                self.assertEqual(
                    args,
                    [str(cli), "--install-extension", "openai.chatgpt@1.2.3", "--force",
                     "--extensions-dir", str(home / ".vscode-server/extensions")],
                )
                self.assertIs(kwargs["stdout"], subprocess.DEVNULL)
                self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
                (package / "dist").mkdir()
                (package / "dist/extension.js").write_text("fixed", encoding="utf-8")
                return subprocess.CompletedProcess(args, 0, "", "")

            with patch.object(ide, "_current_login_identity", return_value=("jlyao", 2019)), \
                 patch.object(ide, "inspect_codex_processes", return_value=active), \
                 patch.object(ide, "_scan_codex_processes", side_effect=[active, idle]), \
                 patch.object(ide, "_pidfd_available", return_value=True), \
                 patch.object(ide, "_terminate_codex_records", return_value=(True, summary)) as terminate, \
                 patch.object(ide, "_prepare_atomic_backup") as prepare, \
                 patch.object(ide, "_backup_extensions") as backup, \
                 patch.object(ide, "_atomic_move_packages") as move, \
                 patch.object(ide.shutil, "copytree") as copytree, \
                 patch.object(ide.subprocess, "run", side_effect=install):
                result = ide.repair_without_backup(home, expected_user="jlyao")
            self.assertEqual(result["status"], "needs_reload")
            self.assertEqual(result["stop_summary"], summary)
            self.assertEqual(result["backup_status"], "disabled")
            self.assertEqual(result["rollback_status"], "unavailable")
            self.assertEqual(terminate.call_args.args, ([record],))
            prepare.assert_not_called()
            backup.assert_not_called()
            move.assert_not_called()
            copytree.assert_not_called()

    def test_no_backup_install_failure_keeps_stop_count(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            make_extension(home)
            make_cli(home)
            active = {"status": "active", "count": 1, "stop_safe": True, "records": [{}]}
            idle = {"status": "idle", "count": 0, "stop_safe": True, "records": []}
            summary = ide._stop_summary("stopped", 1, 1, 0)
            failed = subprocess.CompletedProcess([], 1, "", "")
            with patch.object(ide, "_current_login_identity", return_value=("jlyao", 2019)), \
                 patch.object(ide, "inspect_codex_processes", return_value=active), \
                 patch.object(ide, "_scan_codex_processes", side_effect=[active, idle]), \
                 patch.object(ide, "_pidfd_available", return_value=True), \
                 patch.object(ide, "_terminate_codex_records", return_value=(True, summary)), \
                 patch.object(ide.subprocess, "run", return_value=failed):
                result = ide.repair_without_backup(home, expected_user="jlyao")
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "extension_install_failed")
            self.assertEqual(result["stop_summary"]["stopped_count"], 1)

    def test_repair_refuses_ambiguous_stable_and_insiders(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            make_extension(home, "stable")
            make_extension(home, "insiders")
            make_cli(home, "stable")
            make_cli(home, "insiders")
            with self.idle(), patch.object(ide.subprocess, "run") as run:
                result = ide.repair(home)
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(result["reason"], "manual_channel_selection")
            run.assert_not_called()

    def test_repair_rechecks_processes_after_backup_before_installer(self):
        idle = {"status": "idle", "count": 0}
        for late_state in (
            {"status": "active", "count": 1},
            {"status": "unknown", "count": None},
        ):
            with self.subTest(state=late_state["status"]), tempfile.TemporaryDirectory() as folder:
                home = Path(folder)
                make_extension(home, main=False)
                make_cli(home)
                with patch.object(
                    ide, "inspect_codex_processes", side_effect=[idle, idle, late_state]
                ), patch.object(ide.subprocess, "run") as run:
                    result = ide.repair(home)
                self.assertEqual(result["status"], "blocked")
                expected = "codex_running" if late_state["status"] == "active" else "process_state_unknown"
                self.assertEqual(result["reason"], expected)
                self.assertTrue(Path(result["backup_location"]).is_dir())
                run.assert_not_called()

    def test_repair_refuses_cli_symlink_escaping_server_root(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            make_extension(home)
            outside = home / "outside-code-server"
            outside.write_text("outside", encoding="utf-8")
            cli = home / ".vscode-server/bin/commit123/bin/code-server"
            cli.parent.mkdir(parents=True)
            try:
                cli.symlink_to(outside)
            except (OSError, NotImplementedError):
                self.assertFalse(ide._is_within(outside, home / ".vscode-server", strict=True))
                return
            with self.idle(), patch.object(ide.subprocess, "run") as run:
                result = ide.repair(home)
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(result["reason"], "server_cli_not_found")
            run.assert_not_called()

    def test_repair_success_uses_fixed_arguments_and_requests_reload(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            package = make_extension(home, main=False)
            cli = make_cli(home)

            def install(args, **kwargs):
                self.assertFalse(kwargs["shell"])
                self.assertLessEqual(kwargs["timeout"], 120)
                self.assertEqual(
                    args,
                    [str(cli), "--install-extension", "openai.chatgpt@1.2.3", "--force",
                     "--extensions-dir", str(home / ".vscode-server/extensions")],
                )
                (package / "dist").mkdir(exist_ok=True)
                (package / "dist/extension.js").write_text("fixed", encoding="utf-8")
                return subprocess.CompletedProcess(args, 0, "", "")

            with self.idle(), patch.object(ide.subprocess, "run", side_effect=install):
                result = ide.repair(home)
            self.assertEqual(result["status"], "needs_reload")
            self.assertTrue(Path(result["backup_location"]).is_dir())
            self.assertIn("reload", result["detail"].lower())

    def test_repair_cli_failure_reports_backup_but_not_success(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            make_extension(home, main=False)
            make_cli(home)
            failed = subprocess.CompletedProcess([], 1, "sensitive output", "secret stderr")
            with self.idle(), patch.object(ide.subprocess, "run", return_value=failed):
                result = ide.repair(home)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "extension_install_failed")
            self.assertTrue(Path(result["backup_location"]).is_dir())
            self.assertNotIn("secret", json.dumps(result))
            self.assertNotIn("sensitive", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
