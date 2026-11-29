from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
import os
import unittest
import subprocess
from unittest.mock import Mock, patch

from engine import abc_local, antigravity_diag, common, diagnose, ports, win32_net
from engine.check_round import current_round, diagnostic_round

REAL_DISCOVER = ports.discover


CFG = {
    'ssh_host': 'lab', 'ssh_user': 'alice', 'lab_services_enabled': True,
    'codex_enabled': True, 'cursor_ssh_enabled': True, 'ydrive_enabled': False,
    'antigravity_enabled': False,
}
CAP = {
    'status': 'ok', 'detail': 'online', 'online': True, 'https_ok': True,
    'needs_release': False, 'awaiting_user_login': False, 'uncertain': False,
    'link': {'present': True, 'has_ip': True, 'ssid': 'test', 'dns': []},
}


class DiagnosticFixtures(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.calls = {}
        self.log = []
        values = {
            'roles.resolve_profile': 'campus',
            'captive.diagnose': deepcopy(CAP),
            'portscan.discover': ports.Discovery(
                best_http=7890, best_socks=51081,
                socks=[ports.PortHit(51081, kind='socks', usable=True)],
                http_ok=[ports.PortHit(7890, kind='http', usable=True)],
            ),
            'abc_local.tap_up': False,
            'cisco.cisco_status': {'status': 'ok', 'up': True, 'ip': '10.0.0.1'},
            'cisco.bind_needs_repair': (False, '10.0.0.1'),
            'abc_local.find_abc_exe': Path('FastABC.exe'),
            'abc_local.abc_running': True,
            'abc_local.chatgpt_client_status': {'status': 'ok', 'detail': 'proxy ready'},
            'codex_wrap.diagnose_ssh': {'status': 'ok', 'detail': 'SSH ready'},
            'cursor_ssh.diagnose_cursor': {'status': 'ok', 'detail': 'Cursor ready'},
            '_codex_status': {'status': 'warn', 'detail': 'HTTPS ready', 'transport_only': True},
            'probe_sites': {
                key: {'status': 'ok', 'title': title, 'detail': 'ready', 'code': 200, 'sec': 0.1, 'err': ''}
                for key, title, _ in diagnose.SITE_PROBES
            },
            'antigravity_diag.diagnose_antigravity': {'status': 'na', 'installed': False},
            'check_ecnu_portal': {'status': 'na', 'is_ecnu_env': False},
        }
        for name, value in values.items():
            self.calls[name] = self.stack.enter_context(
                patch('engine.diagnose.' + name, return_value=value))


class ExistingDiagnosticBehavior(DiagnosticFixtures):
    def test_full_snapshot_keeps_ui_contract_and_proxy_route(self):
        result = diagnose.snapshot(CFG, self.log.append)
        required = {'abc', 'proxy', 'campus', 'ssh', 'cursor', 'codex', 'ydrive', 'sites',
                    'problems', 'network_summary', 'captive_info', 'ecnu_portal', 'profile', 'light'}
        self.assertTrue(required <= result.keys())
        self.assertEqual(result['ssh']['status'], 'ok')
        self.assertTrue(result['codex']['transport_only'])
        self.calls['probe_sites'].assert_called_once_with('http://127.0.0.1:7890', self.log.append)

    def test_portal_gate_skips_remote_checks_and_foreign_endpoints(self):
        self.calls['captive.diagnose'].return_value = {
            **deepcopy(CAP), 'needs_release': True, 'online': False, 'status': 'err',
            'portal': True, 'blockers': ['old proxy'],
        }
        result = diagnose.snapshot(CFG, self.log.append)
        self.assertEqual(result['codex']['status'], 'na')
        self.assertEqual(result['flow'], 'login')
        for name in ('codex_wrap.diagnose_ssh', 'cursor_ssh.diagnose_cursor',
                     'probe_sites', 'antigravity_diag.diagnose_antigravity', 'check_ecnu_portal', 'portscan.discover'):
            self.calls[name].assert_not_called()

    def test_single_codex_repair_keeps_existing_repair_command(self):
        before = diagnose.snapshot(CFG, self.log.append)
        before['codex'] = {'status': 'err', 'detail': 'tunnel stopped'}
        with patch.object(diagnose.cisco, 'sync_lab_bind') as bind, \
             patch.object(diagnose.codex_wrap, 'run_codex', return_value=(0, 'ready')) as repair:
            result = diagnose.repair_one(CFG, 'codex', self.log.append, current_snap=before)
        repair.assert_called_once_with('repair', CFG, self.log.append, timeout=180)
        bind.assert_called_once_with(CFG, self.log.append)
        self.assertEqual(result['repair']['key'], 'codex')

    def test_portal_release_does_not_enter_codex_repair(self):
        before = diagnose.snapshot(CFG, self.log.append)
        before['network_summary'] = {'kind': 'need_login'}
        before['captive_info']['needs_release'] = True
        with patch.object(diagnose.captive, 'release_portal') as release, \
             patch.object(diagnose.codex_wrap, 'run_codex') as repair:
            diagnose.repair_one(CFG, 'abc_gpt', self.log.append, current_snap=before)
        release.assert_called_once()
        repair.assert_not_called()


class WifiOnlyDiagnostics(DiagnosticFixtures):
    def test_wifi_only_skips_vpn_proxy_and_lab_checks(self):
        cfg = {
            **CFG, 'wifi_only': True,
            'lab_services_enabled': True, 'need_campus_with_chatgpt': True,
        }
        result = diagnose.snapshot(cfg, self.log.append)
        self.assertFalse(result['lab'])
        self.assertEqual(result['campus']['status'], 'na')
        self.assertEqual(result['ssh']['status'], 'na')
        self.assertEqual(result['ecnu_portal']['status'], 'na')
        self.assertTrue(all(item['status'] == 'na' for item in result['sites'].values()))
        visible = [item['key'] for item in result['problems'] if item['visible']]
        self.assertEqual(visible, ['cafe'])
        for name in ('portscan.discover', 'probe_sites', 'antigravity_diag.diagnose_antigravity',
                     'check_ecnu_portal', 'codex_wrap.diagnose_ssh', 'cisco.cisco_status'):
            self.calls[name].assert_not_called()


class FocusedRecheckTests(DiagnosticFixtures):
    def previous(self):
        result = diagnose.snapshot(CFG, self.log.append)
        for call in self.calls.values():
            call.reset_mock()
        return result

    def test_codex_recheck_only_checks_dependencies_and_preserves_input(self):
        previous = self.previous()
        saved = deepcopy(previous)
        result = diagnose.recheck(CFG, self.log.append, 'codex', previous)
        self.assertEqual(previous, saved)
        self.assertEqual(result['verification']['kind'], 'partial')
        for name in ('captive.diagnose', 'portscan.discover', 'codex_wrap.diagnose_ssh', '_codex_status'):
            self.calls[name].assert_called_once()
        for name in ('cursor_ssh.diagnose_cursor', 'probe_sites',
                     'antigravity_diag.diagnose_antigravity', 'check_ecnu_portal'):
            self.calls[name].assert_not_called()
        self.assertEqual(result['sites'], saved['sites'])
        cursor = next(p for p in result['problems'] if p['key'] == 'cursor_ssh')
        self.assertTrue(cursor['retained'])
        self.assertIn('上次检查', cursor['reason_short'])
        self.assertTrue(any('本次未复查' in line for line in cursor['evidence']))
        self.assertEqual(result['verification']['card_checked_at']['cursor'],
                         saved['verification']['card_checked_at']['cursor'])
        self.assertGreaterEqual(result['timings']['total'], 0)
        self.assertIn('SSH 连通性', result['timings'])
        self.assertNotIn('常用网站', result['timings'])

    def test_new_portal_blocks_all_remote_and_external_checks(self):
        previous = self.previous()
        self.calls['captive.diagnose'].return_value = {
            **deepcopy(CAP), 'needs_release': True, 'online': False, 'status': 'err',
            'portal': True, 'blockers': ['proxy'],
        }
        result = diagnose.recheck(CFG, self.log.append, 'codex', previous)
        self.assertEqual(result['flow'], 'login')
        self.assertEqual(result['ssh']['status'], 'na')
        self.assertEqual(result['codex']['status'], 'na')
        for name in ('codex_wrap.diagnose_ssh', '_codex_status', 'cursor_ssh.diagnose_cursor',
                     'probe_sites', 'antigravity_diag.diagnose_antigravity', 'check_ecnu_portal', 'portscan.discover'):
            self.calls[name].assert_not_called()

    def test_waiting_for_login_also_blocks_remote_checks(self):
        previous = self.previous()
        self.calls['captive.diagnose'].return_value = {**deepcopy(CAP), 'awaiting_user_login': True}
        result = diagnose.recheck(CFG, self.log.append, 'codex', previous)
        self.assertEqual(result['codex']['status'], 'na')
        self.calls['codex_wrap.diagnose_ssh'].assert_not_called()

    def test_failed_ssh_replaces_old_healthy_dependencies(self):
        previous = self.previous()
        previous['ydrive'] = {'status': 'ok', 'detail': 'previously mounted'}
        self.calls['codex_wrap.diagnose_ssh'].return_value = {'status': 'err', 'detail': 'unreachable'}
        result = diagnose.recheck(CFG, self.log.append, 'codex', previous)
        for key in ('ssh', 'codex', 'cursor', 'ydrive'):
            self.assertEqual(result[key]['status'], 'err')
        self.calls['_codex_status'].assert_not_called()

    def test_new_network_escalates_to_full_without_repeating_preflight(self):
        previous = self.previous()
        cap = deepcopy(CAP)
        cap['link']['ip'] = '192.168.1.20'
        self.calls['captive.diagnose'].return_value = cap
        result = diagnose.recheck(CFG, self.log.append, 'codex', previous)
        self.assertEqual(result['verification']['kind'], 'full')
        self.calls['portscan.discover'].assert_called_once()
        self.calls['captive.diagnose'].assert_called_once()
        self.calls['probe_sites'].assert_called_once()
        self.calls['cursor_ssh.diagnose_cursor'].assert_called_once()

    def test_unknown_previous_network_requires_full_verification(self):
        previous = self.previous()
        previous.pop('verification')
        result = diagnose.recheck(CFG, self.log.append, 'codex', previous)
        self.assertEqual(result['verification']['kind'], 'full')
        self.calls['probe_sites'].assert_called_once()

    def test_dns_order_alone_does_not_trigger_full_recheck(self):
        cap = deepcopy(CAP)
        cap['link']['dns'] = ['1.1.1.1', '8.8.8.8']
        self.calls['captive.diagnose'].return_value = cap
        previous = self.previous()
        cap['link']['dns'].reverse()
        result = diagnose.recheck(CFG, self.log.append, 'codex', previous)
        self.assertEqual(result['verification']['kind'], 'partial')
        self.calls['probe_sites'].assert_not_called()

    def test_global_network_repairs_keep_full_verification(self):
        for key in ('proxy', 'abc_gpt', 'antigravity', 'campus', 'dorm_vpn', 'cafe', 'ecnu_portal'):
            with self.subTest(key=key):
                previous = self.previous()
                result = diagnose.recheck(CFG, self.log.append, key, previous)
                self.assertEqual(result['verification']['kind'], 'full')
                self.calls['probe_sites'].assert_called_once()

    def test_codex_status_is_freshly_read_instead_of_retaining_health(self):
        previous = self.previous()
        for status in ('off', 'err', 'warn'):
            with self.subTest(status=status):
                self.calls['_codex_status'].return_value = {'status': status, 'detail': 'new result'}
                result = diagnose.recheck(CFG, self.log.append, 'codex', previous)
                self.assertEqual(result['codex']['status'], status)

    def test_skipped_repair_does_not_mutate_current_ui_snapshot(self):
        previous = self.previous()
        previous['codex'] = {'status': 'ok', 'detail': 'healthy transport'}
        saved = deepcopy(previous)
        diagnose.repair_one(CFG, 'codex', self.log.append, current_snap=previous)
        self.assertEqual(previous, saved)

    def test_repair_and_postcheck_use_separate_cache_scopes(self):
        seen = []
        discovery = self.calls['portscan.discover'].return_value

        def run_repair(*args, **kwargs):
            self.assertIsNone(current_round())
            seen.append(ports.discover())
            return 0, 'ready'

        with patch.object(ports, 'discover', REAL_DISCOVER), \
             patch.object(ports, '_discover', side_effect=lambda **kw: deepcopy(discovery)) as collect:
            previous = self.previous()
            previous['codex'] = {'status': 'err', 'detail': 'stopped'}
            with patch.object(diagnose.cisco, 'sync_lab_bind'), \
                 patch.object(diagnose.codex_wrap, 'run_codex', side_effect=run_repair):
                result = diagnose.repair_one(CFG, 'codex', self.log.append, current_snap=previous)
            self.assertEqual(collect.call_count, 3)
            self.assertEqual([call.kwargs['force'] for call in collect.call_args_list], [True, False, True])
            self.assertEqual(result['verification']['kind'], 'partial')
            self.assertGreaterEqual(result['operation_elapsed_seconds'], result['timings']['total'])
            self.assertEqual(result['repair_timings']['verification'], result['timings']['total'])
            self.assertGreaterEqual(result['repair_timings']['execution'], 0)

    def test_repair_discards_real_port_ttl_before_collecting_runtime_ports(self):
        def repair(*args, **kwargs):
            ports.discover()
            return 0, 'ready'

        with patch.object(ports, 'discover', REAL_DISCOVER), \
             patch.object(ports, 'listening_loopback', return_value={}) as collect, \
             patch.object(ports, '_configured_ports', return_value=[]), \
             patch.object(ports, 'HINT_PORTS', ()), \
             patch.object(ports.time, 'monotonic', return_value=100):
            previous = self.previous()
            previous['codex'] = {'status': 'err', 'detail': 'stopped'}
            with patch.object(diagnose.cisco, 'sync_lab_bind'), \
                 patch.object(diagnose.codex_wrap, 'run_codex', side_effect=repair):
                diagnose.repair_one(CFG, 'codex', self.log.append, current_snap=previous)
        self.assertEqual(collect.call_count, 3)


class PortRoundReuseTests(unittest.TestCase):
    def test_slow_round_reuses_ports_but_each_new_round_forces_fresh_data(self):
        @diagnostic_round('test')
        def run(cfg, log):
            first = ports.discover()
            with patch.object(ports.time, 'monotonic', return_value=99999):
                second = ports.discover()
            self.assertIs(first, second)
            return {}

        with patch.object(ports, '_discover', side_effect=lambda **kw: ports.Discovery()) as collect:
            run({}, lambda _: None)
            run({}, lambda _: None)
        self.assertEqual(collect.call_count, 2)
        self.assertTrue(all(call.kwargs['force'] for call in collect.call_args_list))

    def test_http_modes_force_and_invalidate_are_respected(self):
        @diagnostic_round('test')
        def run(cfg, log):
            ports.discover(probe_http=False)
            ports.discover(probe_http=True)
            ports.discover(probe_http=True)
            ports.discover(force=True)
            ports.invalidate()
            ports.discover()
            return {}

        with patch.object(ports, '_discover', return_value=ports.Discovery()) as collect:
            run({}, lambda _: None)
        self.assertEqual(collect.call_count, 4)
        self.assertEqual([call.kwargs['probe_http'] for call in collect.call_args_list], [False, True, True, True])


class ProcessCollectionReuseTests(unittest.TestCase):
    def test_repair_process_queries_are_fresh_outside_diagnostic_rounds(self):
        with patch.object(win32_net, 'get_process_names', side_effect=[{10: 'abcfast.exe'}, {}]) as collect:
            self.assertTrue(abc_local.abc_running())
            self.assertFalse(abc_local.abc_running())
        self.assertEqual(collect.call_count, 2)

    def test_native_binding_failure_falls_back_to_tasklist(self):
        import ctypes
        response = subprocess.CompletedProcess([], 0, '"abcfast.exe","10"', '')
        with patch.object(win32_net, 'get_process_names', side_effect=ctypes.ArgumentError('binding')), \
             patch.object(common, 'run', return_value=response) as collect:
            self.assertTrue(abc_local.abc_running())
        collect.assert_called_once_with(['tasklist', '/FO', 'CSV', '/NH'], timeout=10)

    def test_ports_abc_chatgpt_and_antigravity_share_one_process_table(self):
        output = ('"abcfast.exe","10","Console","1","10 K"\n'
                  '"ChatGPT.exe","11","Console","1","10 K"\n'
                  '"Antigravity.exe","12","Console","1","10 K"\n')
        response = subprocess.CompletedProcess([], 0, output, '')

        @diagnostic_round('test')
        def run(cfg, log):
            self.assertEqual(ports._pid_names({10}), {10: 'abcfast.exe'})
            self.assertTrue(abc_local.abc_running())
            self.assertTrue(abc_local.chatgpt_app_running())
            self.assertTrue(antigravity_diag.find_antigravity()['running_exe'])
            return {}

        with patch('engine.win32_net.get_process_names', side_effect=OSError('fallback')), \
             patch.object(common, 'run', return_value=response) as collect, \
             patch.object(ports, 'run', side_effect=AssertionError('duplicate tasklist')), \
             patch.object(abc_local, 'run', side_effect=AssertionError('duplicate tasklist')), \
             patch.object(antigravity_diag, 'run', side_effect=AssertionError('duplicate tasklist'), create=True):
            run({}, lambda _: None)
            self.assertEqual(collect.call_count, 1)
            run({}, lambda _: None)
            self.assertEqual(collect.call_count, 2)

    def test_native_process_collection_is_shared_and_tasklist_is_fallback_only(self):
        @diagnostic_round('test')
        def run(cfg, log):
            self.assertTrue(abc_local.abc_running())
            self.assertFalse(abc_local.chatgpt_app_running())
            self.assertEqual(ports._pid_names({10}), {10: 'abcfast.exe'})
            return {}

        with patch.object(win32_net, 'get_process_names', return_value={10: 'abcfast.exe', 11: 'fakeChatGPT.exe'}) as native, \
             patch.object(common, 'run', side_effect=AssertionError('unexpected tasklist')):
            run({}, lambda _: None)
        native.assert_called_once()


class NativeNetworkRoundTests(unittest.TestCase):
    def test_native_adapter_failure_cannot_return_an_old_rounds_cache(self):
        import ctypes

        @diagnostic_round('test')
        def run(cfg, log):
            return {'adapters': win32_net.get_all_adapters()}

        with patch.object(win32_net, '_ADAPTER_CACHE', [{'old': 'adapter'}]), \
             patch.object(ctypes, 'windll', create=True) as dll:
            dll.iphlpapi.GetAdaptersAddresses.return_value = 5
            with self.assertRaises(OSError):
                run({}, lambda _: None)
    def test_adapter_and_ssid_ttls_cannot_cross_rounds(self):
        @diagnostic_round('test')
        def run(cfg, log):
            first = win32_net.get_all_adapters()
            self.assertIs(first, win32_net.get_all_adapters())
            ssid = win32_net.get_wifi_ssid()
            self.assertEqual(ssid, win32_net.get_wifi_ssid())
            return {'adapters': first, 'ssid': ssid}

        with patch.object(win32_net, '_get_all_adapters', side_effect=[[{'ip': 'old'}], [{'ip': 'new'}]]) as adapters, \
             patch.object(win32_net, '_get_wifi_ssid', side_effect=['old-wifi', 'new-wifi']) as wifi:
            first = run({}, lambda _: None)
            second = run({}, lambda _: None)
        self.assertNotEqual(first['adapters'], second['adapters'])
        self.assertNotEqual(first['ssid'], second['ssid'])
        self.assertEqual(adapters.call_count, 2)
        self.assertTrue(all(call.kwargs['force'] for call in adapters.call_args_list))
        self.assertEqual(wifi.call_count, 2)
        self.assertTrue(all(call.kwargs['force'] for call in wifi.call_args_list))

    @unittest.skipUnless(os.name == 'nt', 'Windows Toolhelp')
    def test_native_process_snapshot_contains_current_process(self):
        names = win32_net.get_process_names()
        self.assertIn(os.getpid(), names)
        self.assertTrue(names[os.getpid()].lower().endswith('.exe'))

    @unittest.skipUnless(os.name == 'nt', 'Windows Toolhelp')
    def test_process_snapshot_handle_is_closed_on_enumeration_failure(self):
        import ctypes
        kernel = Mock()
        kernel.CreateToolhelp32Snapshot.return_value = 123
        kernel.Process32FirstW.return_value = False
        with patch.object(ctypes, 'WinDLL', return_value=kernel), \
             patch.object(ctypes, 'get_last_error', return_value=5):
            with self.assertRaises(OSError):
                win32_net.get_process_names()
        kernel.CloseHandle.assert_called_once_with(123)

    @unittest.skipUnless(os.name == 'nt', 'Windows Toolhelp')
    def test_failed_snapshot_creation_does_not_close_invalid_handle(self):
        import ctypes
        kernel = Mock()
        kernel.CreateToolhelp32Snapshot.return_value = ctypes.c_void_p(-1).value
        with patch.object(ctypes, 'WinDLL', return_value=kernel), \
             patch.object(ctypes, 'get_last_error', return_value=5):
            with self.assertRaises(OSError):
                win32_net.get_process_names()
        kernel.CloseHandle.assert_not_called()


if __name__ == '__main__':
    unittest.main()
