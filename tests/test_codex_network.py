import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).resolve().parents[1] / 'resources/codex-network.py'
spec = importlib.util.spec_from_file_location('codex_network', SCRIPT)
network = importlib.util.module_from_spec(spec)
spec.loader.exec_module(network)


class CodexNetworkTests(unittest.TestCase):
    def test_auto_binding_survives_saved_identity_reload(self):
        cfg = json.loads((SCRIPT.parent / 'codex-network.default.json').read_text())
        cfg['bind_address'] = 'auto'
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'LOCALAPPDATA': folder}):
            path = Path(folder) / 'network.json'
            path.write_text(json.dumps(cfg), encoding='utf-8')
            network.remember_config(cfg, path)
            self.assertEqual(network.tracked_config(cfg, path)['bind_address'], 'auto')

    def test_frozen_watchdog_has_independent_resources_and_startup_token(self):
        store = Mock()
        store.read.side_effect = lambda: {
            'status': 'healthy', 'watcher_pid': 222,
            'token': 'launch-test',
        }
        child = Mock(pid=111)
        child.poll.return_value = None
        with patch.object(network.sys, 'frozen', True, create=True), \
             patch.object(network, 'watchdog_running', return_value=False), \
             patch.object(network, 'watchdog_command', return_value=['app.exe', '--codex', 'watch']), \
             patch.object(network.uuid, 'uuid4', return_value=Mock(hex='launch-test')), \
             patch.object(network.subprocess, 'Popen', return_value=child) as spawn, \
             patch.object(network.time, 'sleep'):
            self.assertEqual(network.start_background({}, SCRIPT, store), 0)
        env = spawn.call_args.kwargs['env']
        self.assertEqual(env['PYINSTALLER_RESET_ENVIRONMENT'], '1')
        self.assertEqual(env['CODEX_NETWORK_LAUNCH_TOKEN'], 'launch-test')
        self.assertEqual(store.read.call_count, 1)

    def test_explicit_ssh_user_is_passed_to_openssh(self):
        cfg = {'ssh_host': 'lab', 'ssh_user': 'test-user', 'bind_address': '10.0.0.1'}
        with patch.object(network.shutil, 'which', return_value='ssh'):
            args = network.ssh_args(cfg)
        index = args.index('-l')
        self.assertEqual(args[index + 1], 'test-user')

    def test_config_rejects_invalid_ssh_user(self):
        cfg = json.loads((SCRIPT.parent / 'codex-network.default.json').read_text())
        cfg['ssh_user'] = '-oProxyCommand=bad'
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'config.json'
            path.write_text(json.dumps(cfg), encoding='utf-8')
            with self.assertRaises(ValueError):
                network.load_config(path)

    def test_anonymous_login_reachability_is_not_authentication(self):
        for code in (401, 405):
            self.assertTrue(network.probe_result(0, code)['usable'])
        for code in (403, 407, 429, 502):
            self.assertFalse(network.probe_result(0, code)['usable'])
        self.assertFalse(network.probe_result(28, 401)['connected'])

    def test_runtime_reports_counts_without_exporting_process_secrets(self):
        diag_spec = importlib.util.spec_from_file_location(
            'remote_diag', SCRIPT.parent / 'tools/codex-network-diagnose.py')
        diag = importlib.util.module_from_spec(diag_spec)
        diag_spec.loader.exec_module(diag)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            samples = [b'HTTPS_PROXY=http://127.0.0.1:17991\0TOKEN=secret-value',
                       b'HTTPS_PROXY=http://127.0.0.1:17990',
                       b'TOKEN=secret-value',
                       b'HTTPS_PROXY=http://127.0.0.1:17991\0NO_PROXY=.openai.com']
            for pid, env in enumerate(samples, 100):
                process = root / str(pid)
                process.mkdir()
                (process / 'comm').write_text('codex\n')
                (process / 'environ').write_bytes(env)
            with patch.object(os, 'getuid', return_value=root.stat().st_uid, create=True):
                data = diag.inspect_processes('http://127.0.0.1:17991', root)
            self.assertEqual(data['matching_proxy'], 1)
            self.assertEqual(data['needs_restart'], 3)
            self.assertEqual(data['codex_processes'], 4)
            self.assertNotIn('secret-value', json.dumps(data))

    def test_installer_covers_existing_bash_login_and_uninstall_preserves_content(self):
        source = (SCRIPT.parent / 'tools/codex-network-remote.sh').read_text(encoding='utf-8')
        body = source.split("<<'PY'\n", 1)[1].rsplit('\nPY', 1)[0]
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            profile = home / '.bash_profile'
            original = '#!/bin/bash\nexport MY_SETTING=kept\n'
            profile.write_text(original, encoding='utf-8')
            with patch.object(Path, 'home', return_value=home), \
                 patch.object(network.sys, 'argv', ['installer', 'install', '17991', 'http']):
                exec(compile(body, 'remote_installer', 'exec'), {})
            self.assertIn('codex-network/env.sh', profile.read_text())
            env = (home / '.config/codex-network/env.sh').read_text()
            self.assertIn('WSS_PROXY=', env)
            self.assertFalse((home / '.bash_login').exists())
            with patch.object(Path, 'home', return_value=home), \
                 patch.object(network.sys, 'argv', ['installer', 'uninstall', '17991', 'http']):
                exec(compile(body, 'remote_installer', 'exec'), {})
            self.assertEqual(profile.read_text(), original)
            self.assertFalse((home / '.bashrc').exists())


    def test_installer_sanitizes_stale_env_proxy_pins(self):
        source = (SCRIPT.parent / 'tools/codex-network-remote.sh').read_text(encoding='utf-8')
        body = source.split("<<'PY'\n", 1)[1].rsplit('\nPY', 1)[0]
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            codex_env = home / 'local' / 'codex-home-mathlf2-online'
            codex_env.mkdir(parents=True)
            stale = codex_env / '.env'
            original = (
                'HTTP_PROXY=http://127.0.0.1:17990\n'
                'https_proxy="socks5h://127.0.0.1:17990"\n'
                'all_proxy=http://127.0.0.1:17992\n'
                '# all_proxy=http://127.0.0.1:17000\n'
                'NO_PROXY=localhost,127.0.0.1,::1\n'
                'MODEL=gpt-6-luna\n'
            )
            stale.write_text(original, encoding='utf-8')
            with patch.object(Path, 'home', return_value=home), \
                 patch.object(os, 'environ', {}), \
                 patch.object(network.sys, 'argv', ['installer', 'install', '17992', 'http']):
                exec(compile(body, 'remote_installer', 'exec'), {})
            text = stale.read_text(encoding='utf-8')
            active = [line for line in text.splitlines() if not line.lstrip().startswith('#')]
            self.assertFalse([line for line in active if '17990' in line])
            self.assertTrue([line for line in text.splitlines() if 'stale pinned proxy port 17990' in line])
            # Pins matching the current tunnel port stay untouched.
            self.assertIn('all_proxy=http://127.0.0.1:17992', active)
            # Pre-commented lines and unrelated settings are preserved.
            self.assertIn('# all_proxy=http://127.0.0.1:17000', text)
            self.assertIn('NO_PROXY=localhost,127.0.0.1,::1', active)
            self.assertIn('MODEL=gpt-6-luna', active)
            backups = list((home / '.config/codex-network').glob('backup-.env-*'))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(encoding='utf-8'), original)


if __name__ == '__main__':
    unittest.main()
