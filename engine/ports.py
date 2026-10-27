"""Adaptive local port discovery: scan listeners, classify SOCKS/HTTP, skip dead proxies."""
from __future__ import annotations

import os
import re
import socket
import time
from dataclasses import dataclass, field

from .common import HTTP_CANDIDATES, IE_KEY, PROXY_ENV, SOCKS_CANDIDATES, process_table, run, tcp_open
from .check_round import current_round

SYSTEM_PORTS = {
    135, 139, 445, 2179, 2869, 3389, 5040, 5353, 5357, 5358, 5432, 5985, 7680,
    27015, 27036, 47001,
}
HINT_PORTS = tuple(dict.fromkeys((
    *SOCKS_CANDIDATES, *HTTP_CANDIDATES,
    1086, 1087, 1160, 3128, 6152, 6153, 7897, 8080, 8118, 8888, 9050, 10808, 20171,
)))
ABC_NAMES = ("abcfast", "abc-fast", "fastabc")
PROXY_NAMES = ("clash", "v2ray", "xray", "sing-box", "hysteria", "ss-local", "verge", "mihomo", "clash-meta", "clash-verge")
FORWARDER_NAMES = ("netrepair", "http_to_socks")
SKIP_PROCS = (
    "svchost", "lsaiso", "lsass", "services", "csrss", "smss", "wininit", "dwm",
    "spoolsv", "fontdrvhost", "dllhost", "conhost", "runtimebroker", "searchhost",
    "searchindexer", "msmpeng", "securityhealth", "jhi_service", "nvcontainer",
    "officeclicktorun", "wudfhost", "dashost", "unsecapp", "igfx", "memory compression",
)
PROXY_RANGES = (
    (1080, 1090),
    (1160, 1162),
    (2080, 2081),
    (3118, 3130),
    (6150, 6160),
    (7880, 7900),
    (8078, 8090),
    (8118, 8120),
    (8888, 8890),
    (9048, 9052),
    (10790, 10820),
    (17880, 17920),
    (20170, 20182),
    (51080, 51120),
)

_cache: "Discovery | None" = None
_cache_at = 0.0
_CACHE_TTL = 3.0


@dataclass
class PortHit:
    port: int
    pid: int = 0
    proc: str = ""
    kind: str = "unknown"  # socks / http / dead-http / unknown
    usable: bool = False
    note: str = ""


@dataclass
class Discovery:
    hits: list[PortHit] = field(default_factory=list)
    socks: list[PortHit] = field(default_factory=list)
    http_ok: list[PortHit] = field(default_factory=list)
    http_dead: list[PortHit] = field(default_factory=list)
    best_socks: int | None = None
    best_http: int | None = None

    def extra_ports(self) -> list[int]:
        ports = [h.port for h in (*self.http_ok, *self.socks)]
        return list(dict.fromkeys(ports))


def listening_loopback() -> dict[int, int]:
    """port -> pid for TCP listeners on loopback / all interfaces."""
    result = run(["netstat", "-ano", "-p", "tcp"], timeout=8)
    text = (result.stdout or "") + "\n" + (result.stderr or "")
    found: dict[int, int] = {}
    for line in text.splitlines():
        if "LISTENING" not in line.upper() and "侦听" not in line:
            continue
        match = re.search(
            r"TCP\s+(\S+):(\d+)\s+\S+\s+\S+\s+(\d+)",
            line,
            re.I,
        )
        if not match:
            continue
        host, port_s, pid_s = match.group(1).strip("[]"), match.group(2), match.group(3)
        if host not in ("127.0.0.1", "0.0.0.0", "::", "::1", "*"):
            continue
        port, pid = int(port_s), int(pid_s)
        if 1024 < port < 65536 and port not in SYSTEM_PORTS:
            found[port] = pid
    return found


def _pid_names(pids: set[int]) -> dict[int, str]:
    if not pids:
        return {}
    result = process_table(timeout=10)
    names: dict[int, str] = {}
    for line in (result.stdout or "").splitlines():
        parts = [p.strip().strip('"') for p in line.split(",")]
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[1])
        except ValueError:
            continue
        if pid in pids:
            names[pid] = parts[0]
    return names


def _configured_ports() -> list[int]:
    ports: list[int] = []
    for name in PROXY_ENV:
        raw = os.environ.get(name) or ""
        match = re.search(r"127\.0\.0\.1:(\d+)", raw) or re.search(r"localhost:(\d+)", raw, re.I)
        if match:
            ports.append(int(match.group(1)))
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, IE_KEY) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if enabled:
                server, _ = winreg.QueryValueEx(key, "ProxyServer")
                for match in re.finditer(r":(\d+)", str(server)):
                    ports.append(int(match.group(1)))
    except OSError:
        pass
    return ports


def _handshake_socks(port: int, timeout: float = 0.15) -> bool:
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout)
        sock.settimeout(timeout)
        sock.sendall(b"\x05\x01\x00")
        reply = sock.recv(2)
        sock.close()
        return len(reply) >= 2 and reply[0] == 5
    except OSError:
        return False


def _handshake_http(port: int, timeout: float = 0.2) -> str | None:
    """Return 'ok', 'maybe' (looks like HTTP proxy), or None."""
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout)
        sock.settimeout(timeout)
        sock.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
        reply = sock.recv(96)
        sock.close()
    except OSError:
        return None
    if b"HTTP/" not in reply:
        return None
    if b" 400 " in reply or b" 404 " in reply or b" 405 " in reply:
        return None
    low = reply.lower()
    if b" 200 " in reply or b"connection established" in low:
        return "ok"
    if b" 502 " in reply or b" 503 " in reply or b" 407 " in reply or b"proxy" in low:
        return "maybe"
    return None


def _looks_like_proxy(port: int, proc: str) -> bool:
    low = (proc or "").lower()
    if any(name in low for name in SKIP_PROCS):
        return False
    if any(name in low for name in (*ABC_NAMES, *PROXY_NAMES, *FORWARDER_NAMES, "python")):
        return True
    if port in HINT_PORTS:
        return True
    return any(lo <= port <= hi for lo, hi in PROXY_RANGES)


def _curl_via(proxy: str, url: str = "https://www.baidu.com", timeout: int = 3) -> bool:
    result = run(
        [
            "curl.exe",
            "-sS",
            "-o",
            "NUL",
            "-w",
            "%{http_code}",
            "--connect-timeout",
            "1.5",
            "--max-time",
            str(timeout),
            "-x",
            proxy,
            url,
        ],
        timeout=timeout + 2,
    )
    if result.returncode != 0:
        return False
    try:
        code = int((result.stdout or "0").strip() or "0")
    except ValueError:
        return False
    return 200 <= code < 400 or code in (401, 403, 404, 405)


def _prefer_socks(hits: list[PortHit]) -> int | None:
    if not hits:
        return None
    for hit in hits:
        if any(name in hit.proc.lower() for name in ABC_NAMES):
            return hit.port
    for hit in hits:
        if any(name in hit.proc.lower() for name in PROXY_NAMES):
            return hit.port
    for hit in hits:
        if "ssh" not in hit.proc.lower():
            return hit.port
    return hits[0].port


def _prefer_http(hits: list[PortHit]) -> int | None:
    if not hits:
        return None
    for hit in hits:
        if any(name in hit.proc.lower() for name in FORWARDER_NAMES):
            return hit.port
    for hit in hits:
        if any(name in hit.proc.lower() for name in ABC_NAMES + PROXY_NAMES):
            return hit.port
    for hit in hits:
        if "python" in hit.proc.lower():
            return hit.port
    return hits[0].port


def discover(*, force: bool = False, probe_http: bool = True) -> Discovery:
    round_state = current_round()
    if round_state is not None:
        if force:
            for mode in (False, True):
                round_state.invalidate(("proxy_ports", mode))
        return round_state.cached(
            ("proxy_ports", probe_http), lambda: _discover(force=True, probe_http=probe_http)
        )
    return _discover(force=force, probe_http=probe_http)


def _discover(*, force: bool = False, probe_http: bool = True) -> Discovery:
    global _cache, _cache_at
    now = time.monotonic()
    if not force and _cache and now - _cache_at < _CACHE_TTL:
        return _cache

    listeners = listening_loopback()
    ports = set(listeners) | set(HINT_PORTS) | set(_configured_ports())
    names = _pid_names(set(listeners.values()))
    hits: list[PortHit] = []
    need_probe: list[PortHit] = []

    for port in sorted(p for p in ports if 1024 < p < 65536 and p not in SYSTEM_PORTS):
        pid = listeners.get(port, 0)
        proc = names.get(pid, "")
        if port not in listeners and not tcp_open("127.0.0.1", port, 0.05):
            continue
        if not _looks_like_proxy(port, proc):
            continue
        hit = PortHit(port=port, pid=pid, proc=proc)
        if _handshake_socks(port):
            hit.kind = "socks"
            hit.usable = True
            hit.note = f"SOCKS5 {proc or 'unknown'}".strip()
            hits.append(hit)
        else:
            http_state = _handshake_http(port)
            if not http_state:
                continue
            hit.kind = "http"
            hit.note = f"HTTP {proc or 'unknown'}".strip()
            if http_state == "ok":
                hit.usable = True
                hits.append(hit)
            elif probe_http:
                need_probe.append(hit)
            else:
                hit.usable = False
                hit.kind = "dead-http"
                hits.append(hit)

    if need_probe:
        from concurrent.futures import ThreadPoolExecutor
        def _test_hit(h: PortHit) -> PortHit:
            u = _curl_via(f"http://127.0.0.1:{h.port}")
            if u:
                h.usable = True
            else:
                h.usable = False
                h.kind = "dead-http"
                h.note += "（端口开着但代理不可用）"
            return h
        with ThreadPoolExecutor(max_workers=min(4, len(need_probe))) as executor:
            tested = list(executor.map(_test_hit, need_probe))
            hits.extend(tested)

    socks = [h for h in hits if h.kind == "socks"]
    http_ok = [h for h in hits if h.kind == "http" and h.usable]
    http_dead = [h for h in hits if h.kind == "dead-http"]
    found = Discovery(
        hits=hits,
        socks=socks,
        http_ok=http_ok,
        http_dead=http_dead,
        best_socks=_prefer_socks(socks),
        best_http=_prefer_http(http_ok),
    )
    _cache, _cache_at = found, time.monotonic()
    return found


def invalidate() -> None:
    global _cache, _cache_at
    _cache, _cache_at = None, 0.0
    round_state = current_round()
    if round_state is not None:
        for mode in (False, True):
            round_state.invalidate(("proxy_ports", mode))


def find_socks_port() -> int | None:
    return discover(probe_http=False).best_socks


def find_http_port() -> int | None:
    return discover(probe_http=True).best_http


def pick_free_http_port() -> int:
    busy = set(listening_loopback())
    for port in (*HTTP_CANDIDATES, *range(17890, 17900), *range(18790, 18800)):
        if port not in busy and not tcp_open("127.0.0.1", port, 0.1):
            return port
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def summarize(found: Discovery) -> str:
    parts = []
    if found.best_socks:
        hit = next(h for h in found.socks if h.port == found.best_socks)
        parts.append(f"SOCKS {found.best_socks}（{hit.proc or '握手确认'}）")
    else:
        parts.append("无 SOCKS")
    if found.best_http:
        hit = next(h for h in found.http_ok if h.port == found.best_http)
        parts.append(f"HTTP {found.best_http} 可用（{hit.proc or '探测通过'}）")
    else:
        parts.append("无可用 HTTP")
    if found.http_dead:
        parts.append("失效 HTTP " + "、".join(str(h.port) for h in found.http_dead))
    return "；".join(parts)
