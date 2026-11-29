from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path
from .check_round import current_round

APP_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local"))) / "NetRepairToolkit"
CONFIG_PATH = APP_DIR / "config.json"
LOG_PATH = APP_DIR / "app.log"

DEFAULT_CONFIG = {
    "ssh_host": "",
    "ssh_user": "",
    "codex_remote_port": "",
    "codex_enabled": False,
    "direct_ssh": True,
    "bind_address": "0.0.0.0",
    "ydrive_enabled": False,
    "ydrive_letter": "Y",
    "ydrive_remote_path": "/mnt/local/home/USER",
    "ydrive_probe": "",
    "abc_exe": "",
    "cursor_ssh_enabled": True,
    "profile": "auto",
    "wifi_only": False,
    "campus_direct": False,
    "antigravity_enabled": True,
}

PREFERRED_SSH_ALIASES = ("lf2", "lflab2", "lflab")

SOCKS_CANDIDATES = (51081, 1080, 1086, 1087, 10808, 10809, 6152, 6153, 7891, 7897, 20170, 20171)
HTTP_CANDIDATES = (7890, 7891, 7892, 7893, 7894, 7897, 17890, 17891, 18790)
PROXY_ENV = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)
IE_KEY = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"


def resource_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / "resources"
    return Path(__file__).resolve().parent.parent / "resources"


def tcp_open(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        s = socket.create_connection((host, port), timeout)
        s.close()
        return True
    except OSError:
        return False


def run(
    cmd: list[str],
    timeout: int = 60,
    env: dict | None = None,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    # Binary stdin keeps LF intact; Windows text mode would turn it into CRLF and break remote bash.
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout,
            env=env,
            input=input_text.encode("utf-8") if input_text is not None else None,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired:
        # A hung probe must read as one failed check, not abort the whole diagnostic round.
        return subprocess.CompletedProcess(cmd, 124, "", f"timeout {timeout}s")
    return subprocess.CompletedProcess(
        result.args,
        result.returncode,
        result.stdout.decode("utf-8", errors="replace"),
        result.stderr.decode("utf-8", errors="replace"),
    )


def process_table(timeout: int = 10) -> subprocess.CompletedProcess[str]:
    """Share one read-only tasklist collection inside a diagnostic round."""
    def collect():
        try:
            from .win32_net import get_process_names
            names = get_process_names()
        except Exception:
            pass
        else:
            lines = ['"' + name.replace('"', '""') + '","' + str(pid) + '"'
                     for pid, name in names.items()]
            return subprocess.CompletedProcess(["Toolhelp"], 0, "\n".join(lines), "")
        return run(["tasklist", "/FO", "CSV", "/NH"], timeout=timeout)

    round_state = current_round()
    return collect() if round_state is None else round_state.cached("process_table", collect)


def port_is_auto(value) -> bool:
    if value is None or value is False:
        return True
    if isinstance(value, (int, float)) and int(value) <= 0:
        return True
    text = str(value).strip().lower()
    return text in ("", "auto", "0", "自适应", "automatic")


def parse_optional_port(value) -> int | None:
    if port_is_auto(value):
        return None
    try:
        port = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    if 1024 < port < 65536:
        return port
    return None


def guess_ssh_host() -> str:
    path = Path.home() / ".ssh" / "config"
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    aliases: list[str] = []
    for match in re.finditer(r"(?im)^\s*Host\s+(.+)$", text):
        aliases.extend(match.group(1).split())
    names = [a for a in aliases if a and a != "*" and not a.startswith("!")]
    for preferred in PREFERRED_SSH_ALIASES:
        if preferred in names:
            return preferred
    return ""


def ssh_target(cfg: dict) -> str:
    host = str(cfg.get("ssh_host") or "").strip() or guess_ssh_host()
    user = str(cfg.get("ssh_user") or "").strip()
    if user and host and "@" not in host:
        return f"{user}@{host}"
    return host


def ssh_alias(cfg: dict) -> str:
    host = str(cfg.get("ssh_host") or "").strip() or guess_ssh_host()
    return host.split("@")[-1] if host else ""


def ssh_argv(cfg: dict, extra: list[str] | None = None) -> list[str]:
    args = [
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "ConnectionAttempts=1",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ControlMaster=no",
        "-o",
        "ControlPath=none",
    ]
    if cfg.get("direct_ssh", True):
        args += ["-o", "ProxyCommand=none", "-o", "ProxyJump=none"]
    from .cisco import ssh_bind_ip

    bind = ssh_bind_ip(cfg)
    if bind:
        args += ["-o", f"BindAddress={bind}"]
    if extra:
        args += extra
    args.append(ssh_target(cfg))
    return args


def ssh_run(
    cfg: dict,
    remote: str | list[str],
    timeout: int = 30,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    if isinstance(remote, list):
        cmd = ssh_argv(cfg) + remote
    else:
        cmd = ssh_argv(cfg) + [remote]
    return run(cmd, timeout=timeout, input_text=input_text)


def scp_run(cfg: dict, local: Path, remote_path: str, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    args = [
        "scp",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "StrictHostKeyChecking=accept-new",
    ]
    if cfg.get("direct_ssh", True):
        args += ["-o", "ProxyCommand=none", "-o", "ProxyJump=none"]
    from .cisco import ssh_bind_ip

    bind = ssh_bind_ip(cfg)
    if bind:
        args += ["-o", f"BindAddress={bind}"]
    args += [str(local), f"{ssh_target(cfg)}:{remote_path}"]
    return run(args, timeout=timeout)


def load_config() -> dict:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.is_file():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
    return cfg


def save_config(cfg: dict) -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def append_log(line: str) -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def ssh_configured(cfg: dict) -> bool:
    return bool(ssh_target(cfg))
