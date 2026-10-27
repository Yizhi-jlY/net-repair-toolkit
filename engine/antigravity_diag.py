from __future__ import annotations

import os
import re
from pathlib import Path

from .common import process_table, tcp_open
from . import abc_local
from . import ports as portscan
from .win32_net import get_user_env_fast, is_tap_up

ANTIGRAVITY_APP_CANDIDATES = (
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "antigravity" / "Antigravity.exe",
    Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "antigravity" / "Antigravity.exe",
    Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "antigravity" / "Antigravity.exe",
)
ANTIGRAVITY_DATA_DIR = Path.home() / ".gemini" / "antigravity"
ANTIGRAVITY_ROAMING = Path(os.environ.get("APPDATA", "")) / "Antigravity"

GOOGLE_AI_URL = "https://generativelanguage.googleapis.com/"


def find_antigravity() -> dict:
    """Detect Antigravity installation and running processes."""
    exe_path: Path | None = None
    for p in ANTIGRAVITY_APP_CANDIDATES:
        if p.is_file():
            exe_path = p
            break

    data_dir = ANTIGRAVITY_DATA_DIR if ANTIGRAVITY_DATA_DIR.is_dir() else None
    roaming = ANTIGRAVITY_ROAMING if ANTIGRAVITY_ROAMING.is_dir() else None

    # Check running processes
    running_exe = False
    running_server = False
    tasklist = process_table(timeout=5)
    out = (tasklist.stdout or "").lower()
    if "antigravity.exe" in out:
        running_exe = True
    if "language_server.exe" in out:
        running_server = True

    installed = bool(exe_path or data_dir or roaming or running_exe or running_server)

    return {
        "installed": installed,
        "running": running_exe or running_server,
        "running_exe": running_exe,
        "running_server": running_server,
        "exe_path": exe_path,
        "data_dir": data_dir,
    }


def antigravity_enabled(cfg: dict | None = None) -> bool:
    """Return True if Antigravity diagnosis is enabled. Defaults to auto-detection (True if installed, False if not)."""
    cfg = cfg or {}
    if "antigravity_enabled" in cfg:
        return bool(cfg.get("antigravity_enabled"))
    return find_antigravity()["installed"]


def diagnose_antigravity(cfg: dict, log, via: str | None = None) -> dict:
    """Diagnose Antigravity network and Google AI API connectivity."""
    if not antigravity_enabled(cfg):
        return {
            "status": "na",
            "detail": "未启用 Antigravity 检修（不影响其他功能）",
            "installed": False,
        }

    info = find_antigravity()
    if not info["installed"]:
        return {
            "status": "na",
            "detail": "未安装 Antigravity（不影响其他功能）",
            "installed": False,
        }

    running = info["running"]
    tap = is_tap_up()
    found = portscan.discover()
    http = found.best_http
    socks = found.best_socks

    # 1. Check if FastABC or proxy is running
    if not tap and not http and not socks:
        return {
            "status": "off",
            "detail": "FastABC / 本地代理未运行，Antigravity 无法连接 Google AI 服务",
            "installed": True,
            "running": running,
        }

    # 2. Check environment variables (HTTP_PROXY / HTTPS_PROXY)
    env_vars = get_user_env_fast(("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"))
    http_env = env_vars.get("HTTP_PROXY") or env_vars.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or ""
    
    proxy_port_dead = False
    if http_env:
        m = re.search(r":(\d+)", http_env)
        if m:
            port_val = int(m.group(1))
            if not tcp_open("127.0.0.1", port_val, timeout=0.2):
                proxy_port_dead = True

    if proxy_port_dead:
        return {
            "status": "warn",
            "detail": f"Antigravity 环境变量代理端口已失效 ({http_env})，需同步",
            "installed": True,
            "running": running,
        }

    # 3. Probe Google Generative Language endpoint
    from .diagnose import _curl
    probe_via = via
    if not probe_via:
        if http:
            probe_via = f"http://127.0.0.1:{http}"
        elif socks:
            probe_via = f"socks5h://127.0.0.1:{socks}"

    code, sec, err = _curl(GOOGLE_AI_URL, timeout=4, proxy=probe_via)
    if code in (200, 400, 403, 404):
        sec_str = f"{sec:.2f}" if sec is not None else ""
        detail = "连通 Google AI 端点" + (f"，用时 {sec_str} 秒" if sec_str else "")
        if running:
            detail += " · Antigravity 运行中"
        return {
            "status": "ok",
            "detail": detail,
            "installed": True,
            "running": running,
            "sec": sec,
            "code": code,
        }

    # If probe failed
    err_msg = err or (f"HTTP {code}" if code else "连接超时")
    return {
        "status": "err",
        "detail": f"Google AI 核心端点连接失败（{err_msg}），请检查加速器节点",
        "installed": True,
        "running": running,
    }


def repair_antigravity(cfg: dict, log) -> dict:
    """Repair Antigravity network configuration: launch FastABC, sync system proxy & env vars, verify Google AI connectivity."""
    log("—— 开始检修 Antigravity 网络配置与 Google AI 连通性 ——")
    
    # 1. Ensure FastABC is running
    found = portscan.discover()
    if not found.best_http and not is_tap_up():
        log("FastABC 尚未运行或未发现有效代理端口，正在尝试启动 FastABC…")
        abc_local.repair_abc(cfg, log)
        found = portscan.discover()

    http = found.best_http
    if not http:
        # Fallback to default port 7890 if FastABC just launched
        if tcp_open("127.0.0.1", 7890, timeout=0.5):
            http = 7890

    if not http and not is_tap_up():
        log("未能发现可用的本地 HTTP 代理端口，Antigravity 无法配置出国代理")
        return {"status": "err", "detail": "未发现可用代理端口，请确认 FastABC 已成功开启"}

    # 2. Configure system proxy and environment variables
    if http:
        log(f"同步 Antigravity / 命令行所需的 HTTP_PROXY 环境变量 → 127.0.0.1:{http}")
        abc_local.set_http_proxy(http, log)

    # 3. Probe Google Generative Language endpoint
    from .diagnose import _curl
    probe_via = f"http://127.0.0.1:{http}" if http else None
    log("正在测试与 Google AI 官方服务 (generativelanguage.googleapis.com) 连通性…")
    code, sec, err = _curl(GOOGLE_AI_URL, timeout=4, proxy=probe_via)

    info = find_antigravity()
    if code in (200, 400, 403, 404):
        sec_str = f"{sec:.2f}" if sec is not None else ""
        log(f"Google AI 核心端点握手成功（HTTP {code}，耗时 {sec_str} 秒）")
        log("Antigravity 代理环境已配置完毕。若已打开的对话仍提示网络异常，请在 Antigravity 中重新发起对话。")
        return {
            "status": "ok",
            "detail": f"Antigravity 网络配置完成，Google AI 已连通（用时 {sec_str} 秒）",
            "installed": True,
            "running": info["running"],
        }

    err_msg = err or (f"HTTP {code}" if code else "响应超时")
    log(f"Google AI 端点探测失败（{err_msg}）。建议检查 FastABC 节点是否能顺畅访问 Google 服务。")
    return {
        "status": "warn",
        "detail": f"代理环境已同步，但 Google AI 端点响应异常（{err_msg}），请检查节点",
        "installed": True,
        "running": info["running"],
    }
