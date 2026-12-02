"""Adaptive Windows -> SSH -> Linux proxy, using only Python's standard library.

No DNS, firewall, system proxy, SSH config, model or authentication changes.
The server shell hooks are backed up and use a dedicated loopback port.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit
import uuid

ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / 'codex-network.json'
COMMON_PORTS = (7890, 7897, 7891, 10809, 10808, 1080, 20171, 8080, 8888)
CREATE_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
_SSH_ENDPOINTS = {}


def run(args, *, timeout=20, input_text=None):
    # Binary stdin prevents Windows text streams changing bash's LF to CRLF.
    result = subprocess.run(args, input=input_text.encode('utf-8') if input_text is not None else None,
                            capture_output=True, timeout=timeout, creationflags=CREATE_FLAGS)
    return subprocess.CompletedProcess(result.args, result.returncode,
                                       result.stdout.decode('utf-8', errors='replace'),
                                       result.stderr.decode('utf-8', errors='replace'))


def load_config(path):
    cfg = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', cfg['ssh_host']):
        raise ValueError('ssh_host must be an existing SSH alias or hostname')
    cfg.setdefault('ssh_user', '')
    if not isinstance(cfg['ssh_user'], str) or (cfg['ssh_user'] and not re.fullmatch(
            r'[A-Za-z0-9_][A-Za-z0-9_.@-]*\$?', cfg['ssh_user'])):
        raise ValueError('ssh_user must be a valid SSH login name')
    port = cfg['remote_port']
    if type(port) is not int or not 1024 < port < 65536:
        raise ValueError('remote_port must be between 1025 and 65535')
    if not 10 <= cfg['interval_seconds'] <= 3600:
        raise ValueError('interval_seconds must be between 10 and 3600')
    if not 2 <= cfg['probe_timeout_seconds'] <= 30:
        raise ValueError('probe_timeout_seconds must be between 2 and 30')
    if cfg['primary_probe'] not in cfg['probe_urls']:
        raise ValueError('primary_probe must name an entry in probe_urls')
    for url in cfg['probe_urls'].values():
        parsed = urlsplit(url)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError('probe_urls must be HTTPS URLs without credentials')
    if cfg['bind_address'] != 'auto' and not re.fullmatch(r'[A-Fa-f0-9:.]+', cfg['bind_address']):
        raise ValueError('bind_address must be auto or an IP address')
    for port in cfg.get('extra_proxy_ports', []):
        if type(port) is not int or not 0 < port < 65536:
            raise ValueError('extra_proxy_ports must contain valid TCP ports')
    if cfg['proxy_url'] != 'auto' and not normalize_proxy(cfg['proxy_url']):
        raise ValueError('proxy_url must be auto or a loopback HTTP/SOCKS proxy without credentials')
    return cfg


def normalize_proxy(value, default_scheme='http'):
    """Only local proxies are forwarded; never log or persist URL credentials."""
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value if '://' in value else default_scheme + '://' + value)
        scheme = {'socks': 'socks5h', 'socks5': 'socks5h', 'socks4': 'socks4a'}.get(parsed.scheme, parsed.scheme)
        if scheme not in ('http', 'https', 'socks5h', 'socks4a'):
            return None
        if parsed.hostname not in ('localhost', '127.0.0.1', '::1'):
            return None
        if parsed.username or parsed.password or parsed.path not in ('', '/') or parsed.query or parsed.fragment:
            return None
        if not parsed.port:
            return None
        host = '[::1]' if parsed.hostname == '::1' else '127.0.0.1'
        return f'{scheme}://{host}:{parsed.port}'
    except (ValueError, TypeError):
        return None


def parse_windows_proxy(value):
    if '=' not in value:
        candidate = normalize_proxy(value)
        return [candidate] if candidate else []
    values = dict(part.split('=', 1) for part in value.split(';') if '=' in part)
    result = []
    for key in ('https', 'http', 'socks'):
        candidate = normalize_proxy(values.get(key), 'socks5h' if key == 'socks' else 'http')
        if candidate and candidate not in result:
            result.append(candidate)
    return result


def windows_proxies():
    if os.name != 'nt':
        return []
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r'Software\Microsoft\Windows\CurrentVersion\Internet Settings') as key:
            if not winreg.QueryValueEx(key, 'ProxyEnable')[0]:
                return []
            return parse_windows_proxy(winreg.QueryValueEx(key, 'ProxyServer')[0])
    except OSError:
        return []


def open_port(host, port):
    try:
        with socket.create_connection((host, port), timeout=0.3):
            return True
    except OSError:
        return False


def discover_proxies(cfg, previous=None):
    if cfg['proxy_url'] != 'auto':
        return [normalize_proxy(cfg['proxy_url'])]
    candidates = windows_proxies()
    for name in ('HTTPS_PROXY', 'https_proxy', 'ALL_PROXY', 'all_proxy', 'HTTP_PROXY', 'http_proxy'):
        candidate = normalize_proxy(os.environ.get(name))
        if candidate:
            candidates.append(candidate)
    if previous and normalize_proxy(previous):
        candidates.append(normalize_proxy(previous))
    dynamic_ports = []
    if os.name == 'nt':
        try:
            from engine.ports import discover
            dynamic_ports = discover(force=True).extra_ports()
        except (ImportError, OSError, RuntimeError, subprocess.SubprocessError):
            pass
    for port in (*dynamic_ports, *cfg.get('extra_proxy_ports', []), *COMMON_PORTS):
        if open_port('127.0.0.1', port):
            candidates.extend((f'http://127.0.0.1:{port}', f'socks5h://127.0.0.1:{port}'))
    return list(dict.fromkeys(candidates))


def curl_args(proxy, url, timeout, output_file):
    # --disable MUST be first; ignore .curlrc, inherited proxies and NO_PROXY.
    return ['--disable', '--noproxy', '', '--proxy', proxy, '--silent', '--show-error',
            '--connect-timeout', str(min(4, timeout)), '--max-time', str(timeout),
            '--output', output_file, '--write-out', '%{http_code}', url]


def probe_result(code, status):
    status = int(status) if str(status).isdigit() else 0
    connected = code == 0 and 100 <= status < 600
    usable = connected and (200 <= status < 400 or status in (401, 404, 405))
    return {'curl_exit': code, 'http_status': status, 'connected': connected, 'usable': usable}


def probe_local(cfg, proxy):
    curl = shutil.which('curl.exe') or shutil.which('curl')
    if not curl:
        raise RuntimeError('curl.exe is required (included in modern Windows)')
    results = {}
    for name, url in cfg['probe_urls'].items():
        try:
            response = run([curl, *curl_args(proxy, url, cfg['probe_timeout_seconds'], os.devnull)],
                           timeout=cfg['probe_timeout_seconds'] + 3)
            results[name] = probe_result(response.returncode, response.stdout.strip())
        except subprocess.TimeoutExpired:
            results[name] = probe_result(28, 0)
    return results


def rank_probes(cfg, results):
    primary = results[cfg['primary_probe']]
    return (primary['usable'], sum(p['usable'] for p in results.values()), primary['connected'])


def select_proxy(cfg, previous=None):
    best = None
    for proxy in discover_proxies(cfg, previous):
        parsed = urlsplit(proxy)
        if not open_port(parsed.hostname, parsed.port):
            continue
        results = probe_local(cfg, proxy)
        if any(item['usable'] for item in results.values()):
            if best is None or rank_probes(cfg, results) > rank_probes(cfg, best[1]):
                best = (proxy, results)
            if all(item['usable'] for item in results.values()):
                break
    if not best:
        raise RuntimeError('No usable local proxy. Start your proxy client; check its node/port. '
                           'For PAC/custom ports, set proxy_url or extra_proxy_ports in the JSON config.')
    return best


def ssh_args(cfg, *, tunnel=False):
    ssh = shutil.which('ssh.exe') or shutil.which('ssh')
    if not ssh:
        raise RuntimeError('OpenSSH client is required')
    bind_address = effective_bind_address(cfg)
    args = [ssh, '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
            '-o', 'ConnectionAttempts=1', '-o', 'StrictHostKeyChecking=yes',
            '-o', 'ServerAliveInterval=10', '-o', 'ServerAliveCountMax=2',
            '-o', 'ControlMaster=no', '-o', 'ControlPath=none',
            '-o', 'BindAddress=' + bind_address]
    if cfg.get('direct_ssh', True):
        args += ['-o', 'ProxyCommand=none', '-o', 'ProxyJump=none']
    if cfg.get('ssh_user'):
        args += ['-l', cfg['ssh_user']]
    if tunnel:
        args += ['-N', '-o', 'ClearAllForwardings=no', '-o', 'ExitOnForwardFailure=yes']
    else:
        args += ['-o', 'ClearAllForwardings=yes']
    return args


def ssh_endpoint(cfg):
    """Resolve an SSH alias to its configured host/port without connecting."""
    alias = cfg['ssh_host']
    if alias in _SSH_ENDPOINTS:
        return _SSH_ENDPOINTS[alias]
    ssh = shutil.which('ssh.exe') or shutil.which('ssh')
    if not ssh:
        return alias, 22
    try:
        result = run([ssh, '-G', alias], timeout=8)
        fields = {}
        for line in result.stdout.splitlines():
            key, _, value = line.partition(' ')
            if key in ('hostname', 'port') and value:
                fields[key] = value.strip()
        endpoint = (fields.get('hostname', alias), int(fields.get('port', '22')))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        endpoint = (alias, 22)
    _SSH_ENDPOINTS[alias] = endpoint
    return endpoint


def effective_bind_address(cfg):
    """Follow the current OS route for SSH when the user selected auto binding."""
    configured = str(cfg.get('bind_address') or 'auto').strip()
    if configured.lower() not in ('', '0.0.0.0', 'auto', '自适应'):
        return configured
    host, port = ssh_endpoint(cfg)
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_DGRAM)
        for family, socktype, proto, _, sockaddr in addresses:
            sock = socket.socket(family, socktype, proto)
            try:
                sock.connect(sockaddr)
                address = sock.getsockname()[0]
                if address and address not in ('0.0.0.0', '::'):
                    return address
            finally:
                sock.close()
    except OSError:
        pass
    return '0.0.0.0'


def ssh_command(cfg, command, *, input_text=None, timeout=30):
    result = run([*ssh_args(cfg), cfg['ssh_host'], command], timeout=timeout, input_text=input_text)
    if result.returncode:
        # SSH/curl diagnostic output has no auth file contents or response bodies.
        raise RuntimeError('SSH operation failed: ' + result.stderr.strip()[-1200:])
    return result.stdout.strip()


def install_remote(cfg, proxy, mode='install'):
    script = (ROOT / 'tools/codex-network-remote.sh').read_text(encoding='utf-8')
    command = shlex.join(['bash', '-s', '--', mode, str(cfg['remote_port']), urlsplit(proxy).scheme])
    return ssh_command(cfg, command, input_text=script, timeout=35)


def probe_remote(cfg, proxy):
    remote_proxy = f'{urlsplit(proxy).scheme}://127.0.0.1:{cfg["remote_port"]}'
    results = {}
    # One SSH connection, bounded curl calls; tagged records exclude banner noise.
    lines = ['set +e', f"ss -H -ltn 'sport = :{cfg['remote_port']}' | awk '{{print \"CNLISTEN \" $4}}'"]
    for index, url in enumerate(cfg['probe_urls'].values()):
        command = shlex.join(['curl', *curl_args(remote_proxy, url, cfg['probe_timeout_seconds'], '/dev/null')])
        lines.append(f'code=$({command} 2>/dev/null); rc=$?; printf "CNPROBE {index} %s %s\\n" "$rc" "$code"')
    output = ssh_command(cfg, 'bash -s', input_text='\n'.join(lines) + '\n',
                         timeout=15 + len(cfg['probe_urls']) * cfg['probe_timeout_seconds'])
    listeners = re.findall(r'^CNLISTEN (\S+)$', output, re.MULTILINE)
    expected = {f'127.0.0.1:{cfg["remote_port"]}', f'[::1]:{cfg["remote_port"]}', f'::1:{cfg["remote_port"]}'}
    if not listeners or any(address not in expected for address in listeners):
        raise RuntimeError('Remote listener is missing or not loopback-only; check ss/sshd GatewayPorts')
    records = {int(i): probe_result(int(rc), status) for i, rc, status in
               re.findall(r'^CNPROBE (\d+) (\d+) (\d{3})$', output, re.MULTILINE)}
    for index, name in enumerate(cfg['probe_urls']):
        results[name] = records.get(index, probe_result(1, 0))
    return results


def remote_runtime(cfg, proxy):
    """Only aggregate process counts are returned; authentication files are never read."""
    script = (ROOT / 'tools/codex-network-diagnose.py').read_text(encoding='utf-8')
    remote_proxy = f'{urlsplit(proxy).scheme}://127.0.0.1:{cfg["remote_port"]}'
    try:
        output = ssh_command(cfg, shlex.join(['python3', '-', remote_proxy]), input_text=script, timeout=15)
        for line in output.splitlines():
            if line.startswith('CNRUNTIME '):
                data = json.loads(line[len('CNRUNTIME '):])
                fields = ('codex_processes', 'matching_proxy', 'needs_restart', 'unreadable')
                if all(type(data.get(key)) is int and data[key] >= 0 for key in fields):
                    return {key: data[key] for key in fields}
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
        pass
    return {'unavailable': True}


class Store:
    def __init__(self, cfg):
        base = Path(os.environ.get('LOCALAPPDATA', str(ROOT))) / 'CodexNetwork'
        self.path = base / f'{cfg["ssh_host"]}-{cfg["remote_port"]}'
        self.state = self.path / 'status.json'
        self.stop = self.path / 'stop.request'

    def read(self):
        try:
            return json.loads(self.state.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}

    def write(self, **values):
        values['checked_at'] = dt.datetime.now().astimezone().isoformat(timespec='seconds')
        self.path.mkdir(parents=True, exist_ok=True)
        temp = self.state.with_suffix('.tmp')
        temp.write_text(json.dumps(values, indent=2, ensure_ascii=False), encoding='utf-8')
        temp.replace(self.state)

    def log(self, message):
        self.path.mkdir(parents=True, exist_ok=True)
        path = self.path / 'network.log'
        if path.exists() and path.stat().st_size > 2_000_000:
            path.replace(self.path / 'network.previous.log')
        with path.open('a', encoding='utf-8') as stream:
            stream.write(dt.datetime.now().astimezone().isoformat(timespec='seconds') + ' ' + message + '\n')


@contextlib.contextmanager
def watch_lock(store):
    store.path.mkdir(parents=True, exist_ok=True)
    with (store.path / 'watch.lock').open('a+b') as stream:
        if os.fstat(stream.fileno()).st_size == 0:
            stream.write(b'0')
            stream.flush()
        stream.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError('The watchdog is already running for this host and port') from None
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == 'nt':
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def terminate_owned(tunnel):
    if tunnel is not None and tunnel.poll() is None:
        tunnel.terminate()
        try:
            tunnel.wait(timeout=5)
        except subprocess.TimeoutExpired:
            tunnel.kill()
            tunnel.wait(timeout=5)


def describe(results):
    return ', '.join(f'{name}: HTTP {item["http_status"]} / curl {item["curl_exit"]}'
                     for name, item in results.items())


def watch(cfg, store):
    with watch_lock(store):
        token = os.environ.pop('CODEX_NETWORK_LAUNCH_TOKEN', '') or uuid.uuid4().hex
        store.stop.unlink(missing_ok=True)
        tunnel = None
        selected = None
        installed_scheme = None
        failures = 0
        fingerprint = None
        next_retry = 0.0
        store.write(status='starting', watcher_pid=os.getpid(), token=token)
        try:
            while not store.stop.exists():
                try:
                    # Registry is read every cycle, even while the current proxy works.
                    current_fingerprint = tuple(windows_proxies())
                    if time.monotonic() < next_retry and current_fingerprint == fingerprint:
                        time.sleep(1)
                        continue
                    old = store.read()
                    local = probe_local(cfg, selected) if selected else {}
                    changed = fingerprint is not None and current_fingerprint != fingerprint
                    fingerprint = current_fingerprint
                    if not selected or changed or not any(p['usable'] for p in local.values()):
                        selected, local = select_proxy(cfg, selected)
                    parsed = urlsplit(selected)
                    cycle_cfg = {**cfg, 'bind_address': effective_bind_address(cfg)}
                    wanted = (selected, cfg['remote_port'], cycle_cfg['bind_address'])
                    if tunnel is None or tunnel.poll() is not None or wanted != getattr(tunnel, 'network_target', None):
                        terminate_owned(tunnel)
                        tunnel = None
                        # Check SSH access first, then establish a dedicated forward.
                        ssh_command(cycle_cfg, 'true')
                        target_host = '[::1]' if parsed.hostname == '::1' else '127.0.0.1'
                        forward = f'127.0.0.1:{cfg["remote_port"]}:{target_host}:{parsed.port}'
                        error_file = store.path / 'ssh-error.log'
                        with error_file.open('w', encoding='utf-8') as stream:
                            tunnel = subprocess.Popen([*ssh_args(cycle_cfg, tunnel=True), '-R', forward, cfg['ssh_host']],
                                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                      stderr=stream, creationflags=CREATE_FLAGS)
                        tunnel.network_target = wanted
                        # ExitOnForwardFailure only checks the listener, so verify end to end below.
                        for _ in range(20):
                            time.sleep(0.25)
                            if tunnel.poll() is not None:
                                err = ''
                                try:
                                    lines = error_file.read_text(encoding='utf-8', errors='replace').strip().splitlines()
                                    err = lines[-1] if lines else ''
                                except OSError:
                                    err = ''
                                raise RuntimeError(
                                    err or 'Tunnel failed; check ssh-error.log (port conflict/SSH permission)')
                        store.log('Tunnel connected: ' + selected)
                    remote = probe_remote(cycle_cfg, selected)
                    if not any(p['usable'] for p in remote.values()):
                        raise RuntimeError('Remote proxy check failed: ' + describe(remote))
                    if installed_scheme != parsed.scheme:
                        install_remote(cycle_cfg, selected)
                        installed_scheme = parsed.scheme
                    runtime = remote_runtime(cycle_cfg, selected)
                    usable_count = sum(1 for p in remote.values() if p['usable'])
                    # A single endpoint timing out is common on flaky nodes; keep the
                    # tunnel healthy unless most probes fail.
                    status = 'healthy' if usable_count * 2 >= len(remote) else 'degraded'
                    all_401 = all(p['http_status'] == 401 for p in remote.values())
                    note = ('HTTPS transport probes passed; these checks do not run Codex inference.'
                            if status == 'healthy' else
                            'Some anonymous probes failed (403/407/429/5xx); this does not alone prove signed-in Codex fails.')
                    if all_401:
                        note += (' All probes returned 401: transport only. If Codex itself reports '
                                 '401 Unauthorized / invalid_api_key, the server credential expired; '
                                 're-login on the server with ". ~/.config/codex-network/env.sh && '
                                 'codex login --device-auth". Tunnel repair cannot fix account auth.')
                    store.write(status=status, watcher_pid=os.getpid(), token=token, tunnel_pid=tunnel.pid,
                                proxy=selected, remote_proxy=f'{parsed.scheme}://127.0.0.1:{cfg["remote_port"]}',
                                local_probes=local, remote_probes=remote, runtime=runtime,
                                note=note)
                    if old.get('status') != status or old.get('proxy') != selected:
                        store.log(status + ': ' + describe(remote))
                    failures = 0
                    next_retry = time.monotonic() + cfg['interval_seconds']
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                    # A probe or proxy blip does not invalidate an established
                    # tunnel. Keep it so Codex sessions keep their listener and
                    # recover as soon as the local proxy returns; the next
                    # healthy cycle reuses it unless the target changed. A
                    # genuinely broken tunnel is rebuilt after repeated failures.
                    failures += 1
                    if failures >= 3 and tunnel is not None:
                        terminate_owned(tunnel)
                        tunnel = None
                        store.log('连续探测失败，已停止旧隧道；下次循环将重新建立')
                    message = str(exc)
                    store.write(status='error', watcher_pid=os.getpid(), token=token, proxy=selected, error=message)
                    store.log(message)
                    next_retry = time.monotonic() + min(30, 5 * 2 ** min(failures - 1, 3))
                time.sleep(1)
        finally:
            terminate_owned(tunnel)
            store.write(status='stopped', watcher_pid=0, token=token)
            store.stop.unlink(missing_ok=True)


def watchdog_running(store):
    """The OS lock, rather than a cached PID, is authoritative."""
    try:
        with watch_lock(store):
            return False
    except RuntimeError:
        return True


def watchdog_command(config_path):
    exe = Path(sys.executable)
    if getattr(sys, 'frozen', False):
        return [str(exe), '--codex', 'watch', '--config', str(config_path)]
    hidden = exe.with_name('pythonw.exe') if os.name == 'nt' else exe
    if not hidden.exists():
        hidden = exe
    return [str(hidden), str(Path(__file__).resolve()), 'watch', '--config', str(config_path)]


def _kill_pid(pid):
    try:
        pid = int(pid or 0)
    except (TypeError, ValueError):
        return
    if pid <= 0:
        return
    if os.name == 'nt':
        run(['taskkill', '/PID', str(pid), '/T', '/F'], timeout=10)
    else:
        try:
            os.kill(pid, 15)
        except OSError:
            pass


def start_background(cfg, config_path, store, *, restart=False):
    if watchdog_running(store):
        state = store.read()
        unhealthy = str(state.get('status') or '') not in ('healthy', 'degraded')
        if restart or unhealthy:
            print('Watchdog is running but unhealthy or needs reload; stopping first...')
            try:
                stop_watchdog(store)
            except RuntimeError as exc:
                print(str(exc))
                _kill_pid(state.get('tunnel_pid'))
                _kill_pid(state.get('watcher_pid'))
                time.sleep(1)
        if watchdog_running(store):
            state = store.read()
            print('Watchdog already running. Use status, or stop then repair to reload config.')
            print(json.dumps(state, ensure_ascii=False, indent=2))
            return state_exit(state.get('status'))
    cmd = watchdog_command(config_path)
    env = os.environ.copy()
    launch_token = uuid.uuid4().hex
    env['CODEX_NETWORK_LAUNCH_TOKEN'] = launch_token
    if getattr(sys, 'frozen', False):
        # A onefile child must own its extraction directory after the GUI exits.
        env['PYINSTALLER_RESET_ENVIRONMENT'] = '1'
    child = subprocess.Popen(cmd,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=CREATE_FLAGS, env=env)
    print(f'Watchdog started (PID {child.pid}). Status/logs: {store.path}')
    # Give the first cycle time to produce a concrete health result.
    for _ in range(55):
        time.sleep(1)
        state = store.read()
        # In a fresh onefile instance Popen.pid is the bootloader, not Python's PID.
        if state.get('token') == launch_token and state.get('status') in ('healthy', 'degraded', 'error'):
            print(json.dumps(state, ensure_ascii=False, indent=2))
            return state_exit(state['status'])
        if child.poll() is not None:
            raise RuntimeError('Watchdog exited. Run watch in a terminal for the error.')
    print('Initial checks still running; use status to view the result.')
    return 3


def stop_watchdog(store):
    if not watchdog_running(store):
        print('Watchdog is stopped.')
        return
    store.stop.touch()
    state = store.read()
    for _ in range(8):
        time.sleep(1)
        if not watchdog_running(store):
            print('Watchdog and its owned SSH tunnel stopped.')
            return
    _kill_pid(state.get('tunnel_pid'))
    _kill_pid(state.get('watcher_pid'))
    for _ in range(5):
        time.sleep(1)
        if not watchdog_running(store):
            print('Watchdog force-stopped.')
            return
    raise RuntimeError('Stop requested; an in-flight network check is still finishing. Check status shortly.')


def startup_name(cfg):
    if os.name != 'nt':
        raise RuntimeError('Login startup installation is supported on Windows only')
    return f'Codex Network {cfg["ssh_host"]}-{cfg["remote_port"]}'


def powershell_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def install_startup(cfg, config_path):
    name = startup_name(cfg)
    args = watchdog_command(config_path)
    python = Path(args[0])
    argument = subprocess.list2cmdline(args[1:])
    description = 'Managed by codex-network.py; config=' + str(config_path)
    script = f"""$ErrorActionPreference='Stop'
$cnName={powershell_quote(name)}
$cnDescription={powershell_quote(description)}
$cnExisting=Get-ScheduledTask -TaskName $cnName -ErrorAction SilentlyContinue
if ($cnExisting -and $cnExisting.Description -ne $cnDescription) {{ throw 'Task belongs to another configuration/program' }}
$cnUser=[Security.Principal.WindowsIdentity]::GetCurrent().Name
$cnAction=New-ScheduledTaskAction -Execute {powershell_quote(python)} -Argument {powershell_quote(argument)}
$cnTrigger=New-ScheduledTaskTrigger -AtLogOn -User $cnUser
$cnPrincipal=New-ScheduledTaskPrincipal -UserId $cnUser -LogonType Interactive -RunLevel Limited
$cnSettings=New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero)
Register-ScheduledTask -TaskName $cnName -Action $cnAction -Trigger $cnTrigger -Principal $cnPrincipal -Settings $cnSettings -Description $cnDescription -Force | Out-Null
"""
    result = run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script], timeout=25)
    if result.returncode:
        raise RuntimeError('Login task installation failed: ' + result.stderr.strip()[-1000:])
    print('Login task installed: ' + name)


def state_exit(status):
    return {'healthy': 0, 'degraded': 2, 'error': 1}.get(status, 3)


def tracking_path(config_path):
    base = Path(os.environ.get('LOCALAPPDATA', str(ROOT))) / 'CodexNetwork/configs'
    tag = hashlib.sha256(os.path.normcase(str(config_path)).encode('utf-8')).hexdigest()[:20]
    return base / (tag + '.json')


def tracked_config(cfg, config_path):
    path = tracking_path(config_path)
    if not path.exists():
        return cfg
    saved = json.loads(path.read_text(encoding='utf-8'))
    # Index only transport identity; never copy arbitrary fields or credentials.
    if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', saved['ssh_host']):
        raise ValueError('Invalid host in network identity index')
    if type(saved['remote_port']) is not int or not 1024 < saved['remote_port'] < 65536:
        raise ValueError('Invalid port in network identity index')
    if saved['bind_address'] != 'auto' and not re.fullmatch(r'[A-Fa-f0-9:.]+', saved['bind_address']):
        raise ValueError('Invalid bind address in network identity index')
    user = saved.get('ssh_user', cfg.get('ssh_user', ''))
    if not isinstance(user, str) or (user and not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.@-]*\$?', user)):
        raise ValueError('Invalid SSH user in network identity index')
    return {**cfg, **{key: saved[key] for key in ('ssh_host', 'remote_port', 'bind_address', 'direct_ssh')},
            'ssh_user': user}


def remember_config(cfg, config_path):
    path = tracking_path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    values = {key: cfg[key] for key in ('ssh_host', 'remote_port', 'bind_address', 'direct_ssh')}
    values['ssh_user'] = cfg.get('ssh_user', '')
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(values), encoding='utf-8')
    temp.replace(path)


def remove_startup(cfg):
    if os.name == 'nt':
        name = startup_name(cfg)
        script = f"""$ErrorActionPreference='Stop'
$cnTask=Get-ScheduledTask -TaskName {powershell_quote(name)} -ErrorAction SilentlyContinue
$cnRemoved='ABSENT'
if ($cnTask -and $cnTask.Description.StartsWith('Managed by codex-network.py;')) {{
    Unregister-ScheduledTask -TaskName {powershell_quote(name)} -Confirm:$false
    $cnRemoved='REMOVED'
}}
Write-Output $cnRemoved
exit 0
"""
        result = run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script], timeout=25)
        if result.returncode:
            raise RuntimeError('Login task removal failed: ' + result.stderr.strip()[-1000:])
        return 'REMOVED' in result.stdout
    return False


def migrate_identity(cfg, config_path, previous):
    if (cfg['ssh_host'], cfg['remote_port']) == (previous['ssh_host'], previous['remote_port']):
        return False
    old_store = Store(previous)
    stop_watchdog(old_store)
    had_startup = remove_startup(previous)
    try:
        install_remote(previous, 'http://127.0.0.1:1', mode='uninstall')
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        # The old host may be offline. Its old listener is stopped; keep exact recovery details.
        old_store.log('Remote hook cleanup pending: ' + str(error))
        print('Old remote host unavailable; its shell hooks can be removed later. Details: ' + str(old_store.path))
    remember_config(cfg, config_path)
    return had_startup


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('diagnose', 'repair', 'watch', 'status', 'stop', 'install', 'uninstall'))
    parser.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args(argv)
    config_path = args.config.resolve()
    cfg = load_config(config_path)
    previous = tracked_config(cfg, config_path)
    store = Store(previous if args.mode in ('status', 'uninstall') else cfg)
    if args.mode == 'diagnose':
        proxy, results = select_proxy(cfg, store.read().get('proxy'))
        print('Selected local proxy: ' + proxy)
        print('Local ' + describe(results))
        print('SSH: ' + (ssh_command(cfg, 'printf SSH_OK') or 'no result'))
        print('Remote dedicated port: ' + str(cfg['remote_port']))
        print('Remote process environment: ' + json.dumps(remote_runtime(cfg, proxy)))
        print('Sign-in on the server: . ~/.config/codex-network/env.sh; codex login --device-auth')
        print('Browser sign-in requires a separate local callback forward: ssh -L 1455:localhost:1455 <host>')
        if watchdog_running(store):
            state = store.read()
            active = normalize_proxy(state.get('proxy'))
            if not active:
                raise RuntimeError('Watchdog has not recorded an active proxy yet; use status shortly')
            remote = probe_remote(cfg, active)
            print('Remote ' + describe(remote))
            if not all(item['usable'] for item in remote.values()):
                return 2 if any(item['usable'] for item in remote.values()) else 1
        print('Diagnostics did not change network settings or server files.')
        return 0 if all(item['usable'] for item in results.values()) else 2
    elif args.mode == 'status':
        running = watchdog_running(store)
        state = store.read()
        if not running:
            state = {**state, 'last_status': state.get('status'), 'status': 'stopped'}
        print(json.dumps({'watchdog_running': running, **state}, ensure_ascii=False, indent=2))
        print('Logs: ' + str(store.path))
        return state_exit(state.get('status')) if running else 3
    elif args.mode in ('repair', 'install'):
        migrated_startup = migrate_identity(cfg, config_path, previous)
        remember_config(cfg, config_path)
        if args.mode == 'install' or migrated_startup:
            install_startup(cfg, config_path)
        return start_background(cfg, config_path, store, restart=True)
    elif args.mode == 'watch':
        migrated_startup = migrate_identity(cfg, config_path, previous)
        remember_config(cfg, config_path)
        if migrated_startup:
            install_startup(cfg, config_path)
        watch(cfg, store)
    elif args.mode == 'stop':
        stop_watchdog(store)
        if (cfg['ssh_host'], cfg['remote_port']) != (previous['ssh_host'], previous['remote_port']):
            stop_watchdog(Store(previous))
    elif args.mode == 'uninstall':
        stop_watchdog(store)
        remove_startup(previous)
        print(install_remote(previous, 'http://127.0.0.1:1', mode='uninstall'))
        tracking_path(config_path).unlink(missing_ok=True)
    return 0


if __name__ == '__main__':
    # A --windowed frozen exe has no console: sys.stdout/stderr are None and
    # print() would raise AttributeError, aborting repair/status flows right
    # after the watchdog child is spawned.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, 'w', encoding='utf-8')
    if sys.stderr is None:
        sys.stderr = open(os.devnull, 'w', encoding='utf-8')
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.TimeoutExpired) as error:
        print('ERROR: ' + str(error), file=sys.stderr)
        raise SystemExit(1)
    except KeyboardInterrupt:
        raise SystemExit(130)
