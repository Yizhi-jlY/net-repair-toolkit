from pathlib import Path
import json
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from engine import codex_ide


class LocalUiRepairTests(unittest.TestCase):
    def make_profile(self, folder):
        root = Path(folder) / 'Code'
        (root / 'Cache').mkdir(parents=True)
        (root / 'Cache/data').write_text('old-cache')
        (root / 'User').mkdir()
        (root / 'User/settings.json').write_text('keep-settings')
        return root

    def test_running_vscode_blocks_mutation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = self.make_profile(folder)
            with patch.object(codex_ide, '_code_running', return_value=True):
                result = codex_ide.repair_local_cache(root)
            self.assertEqual(result['status'], 'blocked')
            self.assertEqual((root / 'Cache/data').read_text(), 'old-cache')
            self.assertFalse(list(root.glob('*.nrt-backup-*')))

    def test_unknown_process_state_blocks_mutation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = self.make_profile(folder)
            with patch.object(codex_ide, '_code_running', side_effect=OSError('unknown')):
                result = codex_ide.repair_local_cache(root)
            self.assertEqual(result['status'], 'blocked')
            self.assertTrue((root / 'Cache/data').is_file())

    def test_empty_process_inventory_cannot_authorize_cache_repair(self):
        with patch.object(codex_ide, 'process_table', return_value=subprocess.CompletedProcess([], 0, '', '')):
            with self.assertRaises(OSError):
                codex_ide._code_running()

    def test_idle_cache_repair_preserves_backup_and_all_user_state(self):
        with tempfile.TemporaryDirectory() as folder:
            root = self.make_profile(folder)
            with patch.object(codex_ide, '_code_running', return_value=False):
                result = codex_ide.repair_local_cache(root)
            self.assertEqual(result['status'], 'needs_reload')
            self.assertFalse((root / 'Cache').exists())
            self.assertEqual((Path(result['backups'][0]) / 'data').read_text(), 'old-cache')
            self.assertEqual((root / 'User/settings.json').read_text(), 'keep-settings')

    def test_timeout_after_first_move_rolls_back(self):
        with tempfile.TemporaryDirectory() as folder:
            root = self.make_profile(folder)
            (root / 'Code Cache').mkdir()
            with patch.object(codex_ide, '_code_running', side_effect=[False, False, subprocess.TimeoutExpired('tasklist', 10)]):
                result = codex_ide.repair_local_cache(root)
            self.assertEqual(result['status'], 'failed')
            self.assertEqual((root / 'Cache/data').read_text(), 'old-cache')
            self.assertFalse(list(root.glob('*.nrt-backup-*')))

    def test_cache_path_escape_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = self.make_profile(folder)
            with self.assertRaises(ValueError):
                codex_ide._plain_path(Path(folder) / 'outside', root)

    def test_history_log_summary_never_exports_prompts_or_tokens(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'Code'
            log = root / 'logs/20261020/window1/renderer.log'
            log.parent.mkdir(parents=True)
            log.write_text('renderer_ready_timeout prompt=PRIVATE_PROMPT token=SECRET_TOKEN', encoding='utf-8')
            result = codex_ide._log_summary(root)
            self.assertEqual(result[0]['signals']['renderer_ready_timeout'], 1)
            self.assertNotIn('PRIVATE_PROMPT', json.dumps(result))
            self.assertNotIn('SECRET_TOKEN', json.dumps(result))

    def test_remote_check_uses_only_check_action(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'tools').mkdir()
            (root / 'tools/codex-ide-remote.py').write_text('# fixture', encoding='utf-8')
            completed = subprocess.CompletedProcess([], 0, 'banner\nNRT_IDE {"status":"inspected"}\n', '')
            with patch.object(codex_ide, 'resource_dir', return_value=root), \
                 patch.object(codex_ide, 'ssh_run', return_value=completed) as ssh:
                report = codex_ide.remote_action({'ssh_host': 'lab'}, 'check', lambda _: None)
            self.assertEqual(report['status'], 'inspected')
            self.assertEqual(ssh.call_args.args[1], ['python3', '-', 'check'])
            self.assertEqual(ssh.call_args.kwargs['timeout'], 35)

    def test_remote_repair_timeout_is_unknown_outcome(self):
        with patch.object(codex_ide, 'resource_dir', return_value=Path(__file__).resolve().parents[1] / 'resources'), \
             patch.object(codex_ide, 'ssh_run', side_effect=subprocess.TimeoutExpired('ssh', 150)):
            result = codex_ide.remote_action({'ssh_host': 'lab'}, 'repair', lambda _: None)
        self.assertEqual(result['status'], 'unknown')

    def test_stop_and_repair_is_a_distinct_explicit_action(self):
        completed = subprocess.CompletedProcess([], 0, 'NRT_IDE {"status":"needs_reload","stop_summary":{"stopped_count":2}}', '')
        with patch.object(codex_ide, 'ssh_run', return_value=completed) as ssh:
            result = codex_ide.remote_action({'ssh_host': 'lab'}, 'repair-stop-codex', lambda _: None)
        self.assertEqual(ssh.call_args.args[1], ['python3', '-', 'repair-stop-codex'])
        self.assertEqual(ssh.call_args.kwargs['timeout'], 150)
        self.assertEqual(result['stop_summary']['stopped_count'], 2)

    def test_no_backup_mode_requires_and_passes_exact_confirmed_username(self):
        completed = subprocess.CompletedProcess([], 0, 'NRT_IDE {"status":"needs_reload","backup_status":"disabled"}', '')
        with patch.object(codex_ide, 'ssh_run', return_value=completed) as ssh:
            report = codex_ide.remote_action({'ssh_host': 'lab'}, 'repair-stop-codex-no-backup', lambda _: None, expected_user='jlyao')
        self.assertEqual(ssh.call_args.args[1], ['python3', '-', 'repair-stop-codex-no-backup', 'jlyao'])
        self.assertEqual(report['backup_status'], 'disabled')
        with patch.object(codex_ide, 'ssh_run') as ssh:
            result = codex_ide.remote_action({'ssh_host': 'lab'}, 'repair-stop-codex-no-backup', lambda _: None)
            self.assertEqual(result['status'], 'blocked')
            ssh.assert_not_called()
            with self.assertRaises(ValueError):
                codex_ide.remote_action({'ssh_host': 'lab'}, 'repair-stop-codex-no-backup', lambda _: None, expected_user='jlyao; rm -rf ~')

    def test_unsupported_remote_action_cannot_be_injected(self):
        with self.assertRaises(ValueError):
            codex_ide.remote_action({}, 'repair;rm -rf ~', lambda _: None)


if __name__ == '__main__':
    unittest.main()
