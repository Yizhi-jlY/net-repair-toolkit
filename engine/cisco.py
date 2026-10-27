"""Detect Cisco AnyConnect / Secure Client and pick an SSH source address."""
from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
from pathlib import Path

from .common import run
from .check_round import round_cached

LAB_BIND_PATH = Path.home() / ".ssh" / "lab_bind.conf"
CURSOR_SSH_CONFIG = Path.home() / ".ssh" / "cursor_nrt.conf"
LAB_MATCH_HOSTS = "lflab,lflab2,lf2,ai1,ai2,ai3,mathai3"
LAB_HOST_ALIASES = "lflab lflab2 lf2 ai1 ai2 ai3 mathai3"
SSH_CONFIG_PATH = Path.home() / ".ssh" / "config"

_PS = r"""
$a = Get-NetAdapter | Where-Object {
  $_.InterfaceDescription -match 'Cisco AnyConnect|Cisco Secure Client'
} | Select-Object -First 1
if (-not $a) { Write-Output 'NONE'; exit 0 }
$ip = (
  Get-NetIPAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 -EA SilentlyContinue |
  Where-Object { $_.IPAddress -notlike '169.254*' } |
  Select-Object -First 1
).IPAddress
Write-Output ('STATUS={0}|NAME={1}|IP={2}|DESC={3}' -f $a.Status, $a.Name, $ip, $a.InterfaceDescription)
"""


VPNCLI_CANDIDATES = (
    Path(r"C:\Program Files\Cisco\Cisco Secure Client\vpncli.exe"),
    Path(r"C:\Program Files (x86)\Cisco\Cisco Secure Client\vpncli.exe"),
    Path(r"C:\Program Files (x86)\Cisco\Cisco AnyConnect Secure Mobility Client\vpncli.exe"),
    Path(r"C:\Program Files\Cisco\Cisco AnyConnect Secure Mobility Client\vpncli.exe"),
)
VPNUI_CANDIDATES = (
    Path(r"C:\Program Files\Cisco\Cisco Secure Client\csc_ui.exe"),
    Path(r"C:\Program Files\Cisco\Cisco Secure Client\UI\csc_ui.exe"),
    Path(r"C:\Program Files (x86)\Cisco\Cisco Secure Client\csc_ui.exe"),
    Path(r"C:\Program Files (x86)\Cisco\Cisco Secure Client\UI\csc_ui.exe"),
    Path(r"C:\Program Files (x86)\Cisco\Cisco AnyConnect Secure Mobility Client\vpnui.exe"),
    Path(r"C:\Program Files\Cisco\Cisco AnyConnect Secure Mobility Client\vpnui.exe"),
)


@round_cached
def cisco_status() -> dict:
    try:
        from .win32_net import get_cisco_status
        return get_cisco_status()
    except Exception:
        pass
    result = run(["powershell", "-NoProfile", "-Command", _PS], timeout=15)
    text = (result.stdout or "").strip()
    if not text or text == "NONE" or "STATUS=" not in text:
        return {
            "present": False,
            "up": False,
            "ip": "",
            "name": "",
            "status": "na",
            "detail": "未安装或未连接 Cisco Secure Client",
        }
    fields = dict(part.split("=", 1) for part in text.split("|") if "=" in part)
    adapter_status = (fields.get("STATUS") or "").strip()
    ip = (fields.get("IP") or "").strip()
    name = (fields.get("NAME") or "").strip()
    desc = (fields.get("DESC") or "").strip()
    up = adapter_status.lower() == "up" and bool(re.match(r"\d+\.\d+\.\d+\.\d+", ip))
    present = True
    if up:
        st, detail = "ok", f"AnyConnect 已连接 {ip}"
    elif adapter_status.lower() in ("disconnected", "not present", "disabled"):
        st, detail = "na", "Cisco 已安装但未连接。宿舍热点请先开 Secure Client"
    else:
        st, detail = "na", f"Cisco 网卡状态 {adapter_status or '未知'}"
    return {
        "present": present,
        "up": up,
        "ip": ip,
        "name": name,
        "desc": desc,
        "adapter_status": adapter_status,
        "status": st,
        "detail": detail,
    }


def disconnect_cisco(log=None) -> bool:
    """Drop leftover AnyConnect so cafe Wi-Fi captive portals can load."""
    info = cisco_status()
    if not info.get("up"):
        return True
    exe = next((p for p in VPNCLI_CANDIDATES if p.is_file()), None)
    if exe is None:
        if log:
            log("校园 VPN 仍连着，但没找到 vpncli。请在 Cisco Secure Client 里手动断开，否则打不开咖啡厅登录页")
        return False
    result = run([str(exe), "disconnect"], timeout=25)
    import time

    time.sleep(1.2)
    now = cisco_status()
    ok = not now.get("up")
    if log:
        if ok:
            log("已断开校园 VPN。登录页完成后若要连实验室，再手动打开 Secure Client")
        else:
            detail = ((result.stdout or "") + " " + (result.stderr or "")).strip().replace("\n", " ")[:160]
            log("未能自动断开校园 VPN，请在 Cisco Secure Client 点 Disconnect。" + (f" {detail}" if detail else ""))
    return ok


def launch_cisco(log=None) -> bool:
    """Open Cisco Secure Client so the user can log in. Cannot submit credentials."""
    info = cisco_status()
    if info.get("up"):
        if log:
            log("校园 VPN 已经连上，不必再开客户端")
        return True
    exe = next((p for p in VPNUI_CANDIDATES if p.is_file()), None)
    if exe is None:
        if log:
            log("请手动打开 Cisco Secure Client 并登录。软件不能代填账号密码。")
        return False
    try:
        os.startfile(str(exe))
    except OSError:
        subprocess.Popen([str(exe)], cwd=str(exe.parent))
    if log:
        log("已打开 Cisco Secure Client。请在窗口里登录校园 VPN。"
            "FastABC 保持代理/规则模式，ChatGPT 继续走 ABC，校园网走 VPN。")
    return True


def ssh_bind_ip(cfg: dict | None = None) -> str:
    """Prefer the Cisco tunnel address in the dorm; otherwise leave source unbound."""
    configured = str((cfg or {}).get("bind_address") or "").strip()
    adaptive = configured.lower() in ("", "0.0.0.0", "auto", "自适应")
    if not adaptive:
        return configured
    info = cisco_status()
    if info.get("up") and info.get("ip"):
        return str(info["ip"])
    return "0.0.0.0"


def is_hotspot_ip(ip: str) -> bool:
    text = (ip or "").strip()
    return text.startswith(("192.168.43.", "192.168.137.", "172.20.10."))


def current_lab_bind() -> str:
    if not LAB_BIND_PATH.is_file():
        return ""
    try:
        text = LAB_BIND_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    match = re.search(r"(?im)^\s*BindAddress\s+(\S+)", text)
    return match.group(1) if match else ""


def sync_lab_bind(cfg: dict | None = None, log=None) -> dict:
    """Keep ~/.ssh/lab_bind.conf off the phone-hotspot address.

    PowerShell `ssh lf2` can still work because an earlier Host block sets
    BindAddress 0.0.0.0 (first-wins). Cursor Remote-SSH and SSHFS often apply
    the later Match block, so a hotspot BindAddress makes the GUI fail.
    """
    bind = ssh_bind_ip(cfg)
    if is_hotspot_ip(bind):
        bind = "0.0.0.0"
    LAB_BIND_PATH.parent.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    text = (
        f"# auto-generated {stamp} by 网络检修工具 BindAddress {bind}\n"
        "# AnyConnect 在线时必须绑 Cisco 地址；不要绑手机热点/Wi-Fi。\n"
        f"Match host {LAB_MATCH_HOSTS}\n"
        f"    BindAddress {bind}\n"
        "    ProxyCommand none\n"
        "    ProxyJump none\n"
    )
    old = current_lab_bind()
    if old != bind or "网络检修工具" not in (LAB_BIND_PATH.read_text(encoding="utf-8", errors="replace") if LAB_BIND_PATH.is_file() else ""):
        LAB_BIND_PATH.write_text(text, encoding="utf-8")
        if log:
            if old and old != bind:
                log(f"已改 SSH 绑定 {old} → {bind}（Cursor/SSHFS 与 PowerShell 共用）")
            else:
                log(f"已写入 SSH 绑定 {bind} → {LAB_BIND_PATH}")
    neutralize_lab_bind_include(log)
    return {"path": str(LAB_BIND_PATH), "bind": bind, "previous": old}


def neutralize_lab_bind_include(log=None) -> bool:
    """Stop the Wi-Fi bind watchdog from affecting Cursor/SSHFS.

    A separate startup script rewrites lab_bind.conf to the hotspot IP. OpenSSH
    first-wins still lets PowerShell work, but Cursor applies the later Match.
    """
    if not SSH_CONFIG_PATH.is_file():
        return False
    original = SSH_CONFIG_PATH.read_text(encoding="utf-8", errors="replace")
    lines = []
    changed = False
    for line in original.splitlines():
        stripped = line.strip()
        if (
            stripped.lower().startswith("include ")
            and "lab_bind" in stripped.lower()
            and not stripped.startswith("#")
        ):
            indent = line[: len(line) - len(line.lstrip())]
            lines.append(f"{indent}# {stripped}  # 已停用：看门狗会写成热点 IP，导致 Cursor 连不上 lf2")
            changed = True
        else:
            lines.append(line)
    if changed:
        SSH_CONFIG_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
        if log:
            log("已停用 ~/.ssh/config 中的 lab_bind.conf（看门狗会把绑定写成手机热点）")
    return changed


def write_cursor_ssh_config(cfg: dict | None = None, log=None) -> Path:
    """Cursor Remote-SSH config without lab_bind Match, with a Cisco BindAddress."""
    bind = ssh_bind_ip(cfg)
    if is_hotspot_ip(bind):
        bind = "0.0.0.0"
    raw = ""
    if SSH_CONFIG_PATH.is_file():
        raw = SSH_CONFIG_PATH.read_text(encoding="utf-8", errors="replace")
    kept: list[str] = []
    skipping_match = False
    for line in raw.splitlines():
        stripped = line.strip()
        lower = stripped.lower()
        if lower.startswith("include ") and "lab_bind" in lower:
            continue
        if lower.startswith("match "):
            skipping_match = True
            continue
        if skipping_match:
            if not stripped:
                skipping_match = False
            elif lower.startswith(("host ", "match ", "include ")):
                skipping_match = False
            else:
                continue
        if skipping_match:
            continue
        if lower.startswith("bindaddress"):
            continue
        kept.append(line)
    header = (
        f"# generated {dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} by 网络检修工具 for Cursor Remote-SSH\n"
        "# Do not Include lab_bind.conf here; Cursor would pick a stale hotspot BindAddress.\n"
        f"Host {LAB_HOST_ALIASES}\n"
        f"    BindAddress {bind}\n"
        "    ProxyCommand none\n"
        "    ProxyJump none\n"
        "    ControlMaster no\n"
        "    ControlPath none\n"
    )
    CURSOR_SSH_CONFIG.write_text(header + "\n" + "\n".join(kept) + "\n", encoding="utf-8")
    if log:
        log(f"已生成 Cursor SSH 配置 BindAddress={bind} → {CURSOR_SSH_CONFIG}")
    return CURSOR_SSH_CONFIG


def lab_bind_include_active() -> bool:
    if not SSH_CONFIG_PATH.is_file():
        return False
    try:
        text = SSH_CONFIG_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for line in text.splitlines():
        stripped = line.strip()
        if (
            stripped.lower().startswith("include ")
            and "lab_bind" in stripped.lower()
            and not stripped.startswith("#")
        ):
            return True
    return False


def bind_needs_repair(cfg: dict | None = None) -> tuple[bool, str]:
    want = ssh_bind_ip(cfg)
    have = current_lab_bind()
    if lab_bind_include_active() and is_hotspot_ip(have):
        return True, f"lab_bind 绑在热点地址 {have}，Cursor 远程文件夹会连不上"
    if lab_bind_include_active() and want not in ("", "0.0.0.0") and have and have != want:
        return True, f"lab_bind 仍是 {have}，当前应绑 {want}"
    return False, have or want or "0.0.0.0"
