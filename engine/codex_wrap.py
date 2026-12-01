from __future__ import annotations

import json
import os
import re
import subprocess
import datetime as dt
from pathlib import Path

from .cisco import ssh_bind_ip
from .common import (
    APP_DIR,
    load_config,
    parse_optional_port,
    port_is_auto,
    resource_dir,
    run,
    save_config,
    ssh_alias,
    ssh_configured,
    ssh_run,
    ssh_target,
)

STATUS_FRESH_SECONDS = 120

REMOTE_DISCOVER_PY = r"""
import json, re, socket, subprocess
from pathlib import Path
home = Path.home()
hook, listen = [], []
for path in (home / '.config/codex-network/env.sh', home / '.bashrc', home / '.profile'):
    if path.is_file():
        for m in re.finditer(r'127\.0\.0\.1:(\d+)', path.read_text(errors='replace')):
            p = int(m.group(1))
            if 1024 < p < 65536 and p not in hook:
                hook.append(p)
try:
    out = subprocess.check_output(
        "ss -H -ltn 2>/dev/null || netstat -ltn 2>/dev/null",
        shell=True, text=True, errors='replace')
except Exception:
    out = ''
for m in re.finditer(r'127\.0\.0\.1:(\d+)', out):
    p = int(m.group(1))
    if 1024 < p < 65536 and p not in listen:
        listen.append(p)
# Prefer typical reverse-tunnel windows, but keep other loopback listeners as fallback.
dedicated = [p for p in listen if 17000 <= p <= 19000 or 7800 <= p <= 7999]
if not dedicated:
    dedicated = [p for p in listen if p not in (22, 80, 443, 3306, 5432, 6379, 8080)]
free = []
for p in list(range(17990, 18021)) + list(range(18790, 18811)):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(('127.0.0.1', p))
        free.append(p)
    except OSError:
        pass
    finally:
        s.close()
# If the preferred ranges are occupied, let the remote OS pick an ephemeral
# loopback port instead of guessing a hard-coded fallback.
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
try:
    s.bind(('127.0.0.1', 0))
    ephemeral = s.getsockname()[1]
    if ephemeral not in listen and ephemeral not in free:
        free.append(ephemeral)
finally:
    s.close()
print('NRT_PORT ' + json.dumps(
    {'hook': hook, 'listen_dedicated': dedicated,
     'free': free[:11] + ([free[-1]] if free else []), 'listen_all': listen[:40]},
    separators=(',', ':')))
"""

REMOTE_DISCOVER_SH = r"""
hook=""
if [ -r "$HOME/.config/codex-network/env.sh" ]; then
  hook=$(grep -oE '127\.0\.0\.1:[0-9]+' "$HOME/.config/codex-network/env.sh" | head -1 | awk -F: '{print $2}')
fi
listen=""
if command -v ss >/dev/null 2>&1; then
  listen=$(ss -H -ltn 2>/dev/null | awk '{print $4}' | grep -E '127\.0\.0\.1:17[89][0-9]{2}' | awk -F: '{print $NF}' | tr '\n' ',')
fi
free=""
for p in $(seq 17990 18020); do
  if command -v ss >/dev/null 2>&1 && ss -H -ltn 2>/dev/null | grep -q "127.0.0.1:$p"; then
    continue
  fi
  free=$p
  break
done
if [ -z "$free" ] && command -v python3 >/dev/null 2>&1; then
  free=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()' 2>/dev/null)
fi
echo "NRT_PORT {\"hook\":[${hook:-}],\"listen_dedicated\":[],\"free\":[${free:-}]}"
"""


def _codex_script() -> Path:
    return resource_dir() / "codex-network.py"


def _local_known_ports(host: str) -> list[int]:
    root = Path(os.environ.get("LOCALAPPDATA", "")) / "CodexNetwork"
    if not host or not root.is_dir():
        return []
    ports: list[int] = []
    for path in root.glob(f"{host}-*"):
        try:
            ports.append(int(path.name.rsplit("-", 1)[-1]))
        except ValueError:
            continue
    return ports


def _parse_discover_output(text: str) -> dict:
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("NRT_PORT "):
            try:
                return json.loads(line[9:])
            except ValueError:
                continue
        match = re.search(r"NRT_PORT\s+(\{.*\})", line)
        if match:
            try:
                return json.loads(match.group(1))
            except ValueError:
                continue
    return {}


def _ints(values) -> list[int]:
    ports: list[int] = []
    for value in values or []:
        try:
            port = int(value)
        except (TypeError, ValueError):
            continue
        if 1024 < port < 65536 and port not in ports:
            ports.append(port)
    return ports


def discover_remote_port(cfg: dict, log) -> tuple[int, str]:
    """Find a remote loopback port that a NEW reverse tunnel can bind.

    A port already listening on lf2 cannot be reused with ssh -R; that is what
    produced "remote port forwarding failed for listen port 17990".
    """
    wanted = parse_optional_port(cfg.get("codex_remote_port"))
    host = ssh_alias(cfg)
    local_known = _local_known_ports(host)
    info: dict = {}
    if ssh_configured(cfg):
        result = ssh_run(cfg, ["python3", "-"], timeout=25, input_text=REMOTE_DISCOVER_PY)
        info = _parse_discover_output((result.stdout or "") + "\n" + (result.stderr or ""))
        if not info:
            result = ssh_run(cfg, ["bash", "-s"], timeout=25, input_text=REMOTE_DISCOVER_SH)
            info = _parse_discover_output((result.stdout or "") + "\n" + (result.stderr or ""))
        if not info and result.returncode != 0:
            log(f"远端端口探测失败，改用本机记录: {(result.stderr or result.stdout or '')[-160:]}")
    hook = _ints(info.get("hook"))
    dedicated = _ints(info.get("listen_dedicated"))
    listen_all = _ints(info.get("listen_all"))
    free = _ints(info.get("free"))
    occupied = set(dedicated) | set(listen_all)
    last = int(cfg.get("codex_discovered_port") or 0) or (local_known[0] if local_known else 0)

    def first_free(prefer: int | None = None) -> int | None:
        for port in ([prefer] if prefer else []) + free:
            if port and port not in occupied:
                return port
        return None

    if hook and hook[0] not in occupied:
        port, why = hook[0], f"沿用服务器 Codex 钩子端口 {hook[0]}"
    elif hook and hook[0] in occupied:
        alt = first_free()
        if alt:
            port, why = alt, f"钩子端口 {hook[0]} 已被占用，无法再建反向隧道，改用空闲 {alt}"
        else:
            port, why = hook[0], f"钩子端口 {hook[0]} 占用中且未探到空闲端口，仍尝试"
    elif wanted and wanted not in occupied:
        port, why = wanted, f"使用设置中的端口 {wanted}"
    elif wanted and wanted in occupied:
        alt = first_free()
        if alt:
            port, why = alt, f"指定端口 {wanted} 已被占用，改用空闲 {alt}"
        else:
            port, why = wanted, f"指定端口 {wanted} 占用中，仍尝试"
    elif last and last not in occupied:
        port, why = last, f"沿用上次自动发现的 {last}"
    else:
        alt = first_free()
        if alt:
            port, why = alt, f"自动选择空闲端口 {alt}"
        else:
            raise RuntimeError("服务器上没有找到可用的 Codex 隧道端口；请确认远端 SSH 与端口探测正常后重试")

    stored = load_config()
    stored["codex_discovered_port"] = port
    save_config(stored)
    log(f"Codex 远端端口：{why}" + ("（自适应，无需手填）" if port_is_auto(cfg.get("codex_remote_port")) else ""))
    return port, why


def _extra_proxy_ports() -> list[int]:
    from .ports import discover

    found = discover()
    return list(dict.fromkeys([*found.extra_ports(), 7890, 7891, 7892, 7893, 17890, 51081]))


def write_runtime_config(cfg: dict, remote_port: int | None = None) -> Path:
    if remote_port is None:
        remote_port = parse_optional_port(cfg.get("codex_remote_port")) or int(
            cfg.get("codex_discovered_port") or 17990
        )
    target = ssh_target(cfg)
    login_user = target.rsplit("@", 1)[0] if "@" in target else ""
    configured_bind = str(cfg.get("bind_address") or "auto").strip()
    bind = (
        "auto"
        if configured_bind.lower() in ("", "0.0.0.0", "auto", "自适应")
        else ssh_bind_ip(cfg)
    )
    data = {
        "ssh_host": ssh_alias(cfg) or str(cfg.get("ssh_host") or "").strip(),
        "ssh_user": login_user,
        "remote_port": int(remote_port),
        "proxy_url": "auto",
        "bind_address": bind,
        "direct_ssh": bool(cfg.get("direct_ssh", True)),
        "primary_probe": "chatgpt",
        "probe_urls": {
            "chatgpt": "https://chatgpt.com/backend-api/codex/models",
            "api": "https://api.openai.com/v1/models",
            "login": "https://auth.openai.com/api/accounts/deviceauth/usercode",
        },
        "interval_seconds": 30,
        "probe_timeout_seconds": 8,
        "extra_proxy_ports": _extra_proxy_ports(),
    }
    path = APP_DIR / "codex-network.json"
    APP_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _codex_cmd(mode: str, conf: Path) -> list[str]:
    sys = __import__("sys")
    if getattr(sys, "frozen", False):
        return [sys.executable, "--codex", mode, "--config", str(conf)]
    exe = os.environ.get("PYTHON") or sys.executable
    return [exe, str(_codex_script()), mode, "--config", str(conf)]


def _force_kill_store(host: str, port: int, log) -> None:
    root = Path(os.environ.get("LOCALAPPDATA", "")) / "CodexNetwork" / f"{host}-{port}"
    watcher_pid = 0
    tunnel_pid = 0
    try:
        data = json.loads((root / "status.json").read_text(encoding="utf-8"))
        watcher_pid = int(data.get("watcher_pid") or 0)
        tunnel_pid = int(data.get("tunnel_pid") or 0)
    except (OSError, ValueError, TypeError):
        watcher_pid = 0
        tunnel_pid = 0
    # A dead watcher can leave its ssh tunnel orphaned; that orphan keeps the
    # remote listen port bound and blocks later reverse tunnels on the same port.
    for pid in (watcher_pid, tunnel_pid):
        if pid:
            run(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=10)
    if watcher_pid:
        log(f"已强制结束 Codex 监控 PID {watcher_pid}（{host}-{port}）")
    if tunnel_pid:
        log(f"已强制结束遗留 SSH 隧道 PID {tunnel_pid}（{host}-{port}）")
    try:
        (root / "stop.request").touch()
    except OSError:
        pass


def _stop_known_watchdogs(cfg: dict, log, timeout: int = 25) -> None:
    host = ssh_alias(cfg)
    ports = list(_local_known_ports(host))
    extra = parse_optional_port(cfg.get("codex_remote_port")) or int(cfg.get("codex_discovered_port") or 0)
    if extra:
        ports.append(extra)
    seen: list[int] = []
    for port in ports:
        if port in seen:
            continue
        seen.append(port)
        conf = write_runtime_config(cfg, port)
        try:
            result = run(_codex_cmd("stop", conf), timeout=timeout)
        except subprocess.TimeoutExpired:
            log(f"停止 Codex 监控 {host}-{port} 超时，改强制结束")
            _force_kill_store(host, port, log)
            continue
        out = ((result.stdout or "") + "\n" + (result.stderr or "")).strip()
        if out:
            log(out.splitlines()[-1][:200])
        if watchdog_still_running(host, port):
            _force_kill_store(host, port, log)


def watchdog_still_running(host: str, port: int) -> bool:
    lock = Path(os.environ.get("LOCALAPPDATA", "")) / "CodexNetwork" / f"{host}-{port}" / "watch.lock"
    if not lock.is_file():
        return False
    return _watch_lock_held(lock)


def _watch_lock_held(lock: Path) -> bool:
    """Return whether a live watchdog owns its OS lock without creating files."""
    try:
        with lock.open("r+b") as stream:
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    return True
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    return True
                fcntl.flock(stream, fcntl.LOCK_UN)
    except OSError:
        return False
    return False


def run_codex(mode: str, cfg: dict, log, timeout: int = 180) -> tuple[int, str]:
    if not ssh_configured(cfg):
        log("未填写 SSH 主机，已跳过 Codex 隧道（可在设置里选填）")
        return 0, "skipped"
    script = _codex_script()
    if not script.is_file() and not getattr(__import__("sys"), "frozen", False):
        log("未找到 bundled codex-network.py")
        return 1, "missing"
    if mode in ("repair", "stop", "install"):
        log("先停掉已有 Codex 监控，避免占用旧端口或沿用过期绑定地址")
        _stop_known_watchdogs(cfg, log, timeout=min(30, timeout))
        if mode == "stop":
            return 0, "stopped"
    port, _ = discover_remote_port(cfg, log)
    conf = write_runtime_config(cfg, port)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        r = run(_codex_cmd(mode, conf), timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        log(f"Codex 修复超过 {timeout} 秒仍未结束。若卡片已是绿色可忽略；不要反复点一键修复。")
        return 124, "timeout"
    out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
    for line in out.splitlines()[-12:]:
        log(line)
    if "No module named" in out:
        log("打包缺失模块，请换用最新 exe（网络检修工具.exe）")
    return r.returncode, out


def restart_stale_codex_sessions(cfg: dict, log) -> dict:
    """Stop only same-user Codex processes using an obsolete tunnel proxy."""
    state = codex_status_record(cfg)
    if not state or state.get("status") not in ("healthy", "ok") or not state.get("_running") or not state.get("_fresh"):
        return {"status": "blocked", "detail": "Codex 隧道未处于近期健康状态；先修复并确认网络后再刷新会话。"}
    remote_proxy = str(state.get("remote_proxy") or "").strip()
    runtime = state.get("runtime") or {}
    if not runtime.get("needs_restart"):
        return {"status": "no_changes", "detail": "没有发现需要刷新的 Codex 会话。"}

    from . import codex_ide

    try:
        user_result = ssh_run(cfg, ["id", "-un"], timeout=12)
        expected_user = (user_result.stdout or "").strip().splitlines()[-1]
    except (OSError, IndexError, subprocess.TimeoutExpired):
        return {"status": "blocked", "detail": "无法确认当前 SSH 用户，没有停止 Codex 会话。"}
    report = codex_ide.remote_action(
        cfg, "restart-stale-network", log, expected_user=expected_user,
        expected_proxy=remote_proxy,
    )
    fresh_runtime = report.get("runtime") if isinstance(report, dict) else None
    if fresh_runtime:
        path = local_codex_status_file(cfg)
        if path:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data["runtime"] = fresh_runtime
                    temp = path.with_name(path.name + ".session.tmp")
                    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                    temp.replace(path)
            except (OSError, ValueError, TypeError):
                pass
    if report.get("detail"):
        log(str(report["detail"]))
    return report


def diagnose_ssh(cfg: dict, log) -> dict:
    if not ssh_configured(cfg):
        return {"status": "na", "detail": "未配置 SSH（选填）"}
    host = ssh_target(cfg)
    r = ssh_run(cfg, ["echo", "SSH_OK"], timeout=20)
    ok = r.returncode == 0 and "SSH_OK" in (r.stdout or "")
    detail = (r.stdout or r.stderr or "").strip()[:200]
    source = "设置" if str(cfg.get("ssh_host") or "").strip() else "自动识别 ~/.ssh/config"
    log(f"SSH 连接{'成功' if ok else '失败'}：{host}（来自{source}）" + ("" if ok else f"，{detail}"))
    if ok:
        return {"status": "ok", "detail": f"{host} 可登录"}
    return {"status": "err", "detail": detail or host}


def local_codex_status_file(cfg: dict, port: int | None = None) -> Path | None:
    host = ssh_alias(cfg)
    if not host:
        return None
    root = Path(os.environ.get("LOCALAPPDATA", "")) / "CodexNetwork"
    candidates = [path for path in root.glob(f"{host}-*/status.json") if path.is_file()]
    if not candidates:
        return None
    if port is not None:
        return next((path for path in candidates if path.parent.name == f"{host}-{port}"), None)
    running = [path for path in candidates if _watch_lock_held(path.parent / "watch.lock")]
    if running:
        return max(running, key=lambda path: path.stat().st_mtime)
    discovered = parse_optional_port(cfg.get("codex_discovered_port"))
    if discovered:
        path = root / f"{host}-{discovered}" / "status.json"
        if path.is_file():
            return path
    return max(candidates, key=lambda path: path.stat().st_mtime)


def codex_status_record(cfg: dict, port: int | None = None, *, now: dt.datetime | None = None) -> dict | None:
    """Read a status record and attach verified freshness, lock and actual-port facts."""
    path = local_codex_status_file(cfg, port)
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Status must be an object")
    except (OSError, ValueError, TypeError):
        return {"_path": str(path), "_port": path.parent.name.rsplit("-", 1)[-1], "_read_error": True}
    try:
        actual_port: int | str = int(path.parent.name.rsplit("-", 1)[-1])
    except ValueError:
        actual_port = path.parent.name
    checked = str(data.get("checked_at") or "")
    fresh = False
    try:
        checked_at = dt.datetime.fromisoformat(checked)
        if checked_at.tzinfo is None:
            checked_at = checked_at.astimezone()
        current = now or dt.datetime.now().astimezone()
        age = (current - checked_at).total_seconds()
        fresh = -30 <= age <= STATUS_FRESH_SECONDS
    except (TypeError, ValueError):
        pass
    return {
        **data,
        "_path": str(path),
        "_port": actual_port,
        "_fresh": fresh,
        "_running": _watch_lock_held(path.parent / "watch.lock"),
    }
