from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from .common import (
    IE_KEY,
    PROXY_ENV,
    process_table,
    resource_dir,
    run,
    tcp_open,
)
from . import ports as portscan
from .check_round import round_cached


def find_abc_exe(configured: str = "") -> Path | None:
    if configured:
        p = Path(configured)
        if p.is_file():
            return p
    candidates = [
        Path(r"C:\Program Files (x86)\ABCFAST\abcfast.exe"),
        Path(r"C:\Program Files\ABCFAST\abcfast.exe"),
        Path(r"D:\ABCFAST\abcfast.exe"),
        Path(r"D:\Apps\ABCFAST\abcfast.exe"),
    ]
    for p in candidates:
        if p.is_file():
            return p
    where = run(["where.exe", "abcfast.exe"], timeout=2)
    for line in (where.stdout or "").splitlines():
        p = Path(line.strip().strip('"'))
        if p.is_file():
            return p
    if abc_running():
        running = run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "(Get-CimInstance Win32_Process -Filter \"Name='abcfast.exe'\" -EA SilentlyContinue | "
                "Select-Object -First 1 -ExpandProperty ExecutablePath)",
            ],
            timeout=5,
        )
        running_path = Path((running.stdout or "").strip().strip('"'))
        if running_path.is_file():
            return running_path
    return None


@round_cached
def abc_running() -> bool:
    r = process_table(timeout=10)
    return any(line.split(",", 1)[0].strip('"').lower() == "abcfast.exe"
               for line in (r.stdout or "").splitlines())


def find_socks_port() -> int | None:
    return portscan.find_socks_port()


def find_http_port() -> int | None:
    return portscan.find_http_port()


@round_cached
def tap_up() -> bool:
    try:
        from .win32_net import is_tap_up
        return is_tap_up()
    except Exception:
        pass
    r = run(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            "$r = Get-NetRoute -DestinationPrefix '0.0.0.0/1' -AddressFamily IPv4 -EA SilentlyContinue | Select-Object -First 1; "
            "if (-not $r) { '' } else { (Get-NetAdapter -InterfaceIndex $r.InterfaceIndex -EA SilentlyContinue).InterfaceDescription }",
        ],
        timeout=15,
    )
    return "TAP-Windows" in (r.stdout or "")


def delete_user_env(name: str) -> None:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment", 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, name)
    except OSError:
        pass


def clear_dead_proxy(log) -> None:
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, IE_KEY, 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, "ProxyEnable", 0, winreg.REG_DWORD, 0)
        winreg.SetValueEx(k, "ProxyServer", 0, winreg.REG_SZ, "")
        try:
            winreg.DeleteValue(k, "AutoConfigURL")
        except OSError:
            pass
    for name in PROXY_ENV:
        delete_user_env(name)
        os.environ.pop(name, None)
    try:
        ctypes.windll.wininet.InternetSetOptionW(None, 39, None, 0)
        ctypes.windll.wininet.InternetSetOptionW(None, 37, None, 0)
    except Exception:
        pass
    try:
        run(["netsh", "winhttp", "reset", "proxy"], timeout=15)
    except Exception:
        pass
    log("已清空失效的系统/用户代理")


PROXY_BYPASS = (
    "localhost;127.*;10.*;192.168.*;"
    "172.16.*;172.17.*;172.18.*;172.19.*;172.20.*;172.21.*;172.22.*;"
    "172.30.*;172.31.*;222.204.244.*;*.lflab.cn;*.ecnu.edu.cn;202.120.*;<local>"
)


def ensure_ecnu_bypass(log=None) -> bool:
    """Ensure *.ecnu.edu.cn and 202.120.* are in IE/WinHTTP proxy bypass list."""
    import winreg

    updated = False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, IE_KEY, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
            try:
                override = str(winreg.QueryValueEx(key, "ProxyOverride")[0] or "")
            except OSError:
                override = ""
            if "*.ecnu.edu.cn" not in override or "202.120.*" not in override:
                items = [x.strip() for x in override.split(";") if x.strip()]
                for target in ("*.ecnu.edu.cn", "202.120.*"):
                    if target not in items:
                        if "<local>" in items:
                            items.insert(items.index("<local>"), target)
                        else:
                            items.append(target)
                new_override = ";".join(items) if items else PROXY_BYPASS
                winreg.SetValueEx(key, "ProxyOverride", 0, winreg.REG_SZ, new_override)
                updated = True
                if log:
                    log("已将华东师大域名 *.ecnu.edu.cn 与 202.120.* 加入系统代理绕过名单")
    except Exception as exc:
        if log:
            log(f"更新系统代理白名单失败: {exc}")

    if updated:
        try:
            ctypes.windll.wininet.InternetSetOptionW(None, 39, None, 0)
            ctypes.windll.wininet.InternetSetOptionW(None, 37, None, 0)
        except Exception:
            pass
        # Also sync to winhttp if winhttp proxy is active
        winhttp = winhttp_proxy()
        if winhttp.get("port"):
            addr = f"127.0.0.1:{winhttp['port']}"
            run(["netsh", "winhttp", "set", "proxy", f"proxy-server={addr}", f"bypass-list={PROXY_BYPASS}"], timeout=15)
            if log:
                log("已同步更新 WinHTTP 代理绕过名单")
    return updated


@round_cached
def chatgpt_app_running() -> bool:
    result = process_table(timeout=10)
    return any(line.split(",", 1)[0].strip('"').lower() == "chatgpt.exe"
               for line in (result.stdout or "").splitlines())


@round_cached
def ie_proxy() -> dict:
    import winreg

    enable, server = 0, ""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, IE_KEY) as key:
            try:
                enable = int(winreg.QueryValueEx(key, "ProxyEnable")[0])
            except OSError:
                enable = 0
            try:
                server = str(winreg.QueryValueEx(key, "ProxyServer")[0] or "")
            except OSError:
                server = ""
    except OSError:
        pass
    port = None
    match = re.search(r"(?:127\.0\.0\.1|localhost):(\d+)", server)
    if match:
        port = int(match.group(1))
    return {"enable": bool(enable), "server": server, "port": port}


@round_cached
def winhttp_proxy() -> dict:
    result = run(["netsh", "winhttp", "show", "proxy"], timeout=10)
    text = ((result.stdout or "") + "\n" + (result.stderr or "")).strip()
    match = re.search(r"(127\.0\.0\.1|localhost):(\d+)", text)
    port = int(match.group(2)) if match else None
    direct = (port is None) and (
        "直接访问" in text or "direct access" in text.lower() or "no proxy" in text.lower()
    )
    return {"direct": direct, "port": port, "raw": text[-240:]}


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def elevated_winhttp_main(argv: list[str]) -> int:
    """Runs inside the UAC-elevated child. Writes a result file and exits."""
    addr = "127.0.0.1:7890"
    result: Path | None = None
    mode = "set"
    args = list(argv)
    i = 0
    while i < len(args):
        if args[i] == "--result" and i + 1 < len(args):
            result = Path(args[i + 1])
            i += 2
            continue
        if args[i] == "--mode" and i + 1 < len(args):
            mode = args[i + 1]
            i += 2
            continue
        if not args[i].startswith("-"):
            addr = args[i]
        i += 1
    ok = False
    detail = ""
    try:
        if mode == "reset":
            r = run(["netsh", "winhttp", "reset", "proxy"], timeout=20)
            ok = r.returncode == 0
            detail = (r.stderr or r.stdout or "")[-200:]
        else:
            run(["netsh", "winhttp", "import", "proxy", "source=ie"], timeout=20)
            r = run(
                ["netsh", "winhttp", "set", "proxy",
                 f"proxy-server={addr}", f"bypass-list={PROXY_BYPASS}"],
                timeout=20,
            )
            ok = r.returncode == 0 and bool(winhttp_proxy().get("port"))
            detail = (r.stderr or r.stdout or "")[-200:]
    except Exception as exc:
        ok, detail = False, str(exc)
    if result:
        result.parent.mkdir(parents=True, exist_ok=True)
        result.write_text(("OK\n" if ok else "FAIL\n") + detail, encoding="utf-8")
    return 0 if ok else 1


def _elevate_self(addr: str, result: Path, mode: str) -> int:
    if getattr(sys, "frozen", False):
        exe = sys.executable
        params = f'--elevate-winhttp {addr} --mode {mode} --result "{result}"'
    else:
        exe = sys.executable
        app = Path(__file__).resolve().parent.parent / "app.py"
        params = f'"{app}" --elevate-winhttp {addr} --mode {mode} --result "{result}"'
    return int(ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1))


def sync_winhttp(addr: str, log, elevate: bool = False) -> bool:
    current = winhttp_proxy()
    if current.get("port") and str(current.get("port")) in addr:
        return True
    imported = run(["netsh", "winhttp", "import", "proxy", "source=ie"], timeout=15)
    text = ((imported.stdout or "") + (imported.stderr or "")).lower()
    if imported.returncode == 0 and "error" not in text and "denied" not in text:
        now = winhttp_proxy()
        if now.get("port"):
            log(f"已同步 WinHTTP 代理 {addr}（ChatGPT 桌面版走这条，不走校园 VPN）")
            return True
    forced = run(
        ["netsh", "winhttp", "set", "proxy", f"proxy-server={addr}", f"bypass-list={PROXY_BYPASS}"],
        timeout=15,
    )
    if forced.returncode == 0 and winhttp_proxy().get("port"):
        log(f"已设置 WinHTTP 代理 {addr}（ChatGPT 桌面版）")
        return True
    if is_admin():
        log("当前已是管理员，但 WinHTTP 仍未设置成功")
        return False
    if not elevate:
        return False
    from .common import APP_DIR

    APP_DIR.mkdir(parents=True, exist_ok=True)
    result = APP_DIR / "elevated-winhttp.txt"
    result.unlink(missing_ok=True)
    log("需要管理员权限才能让 ChatGPT 软件走 FastABC，已弹出授权窗口，请点「是」")
    rc = _elevate_self(addr, result, "set")
    if rc <= 32:
        log(f"无法弹出管理员授权窗口（代码 {rc}）")
        return False
    for _ in range(150):
        time.sleep(0.4)
        if result.is_file():
            body = result.read_text(encoding="utf-8", errors="replace")
            if body.startswith("OK") and winhttp_proxy().get("port"):
                log("已授权并同步 WinHTTP，ChatGPT 软件将走 FastABC")
                return True
            log("管理员命令未成功：" + body.replace("\n", " ")[:160])
            return False
        if winhttp_proxy().get("port"):
            log("已授权并同步 WinHTTP，ChatGPT 软件将走 FastABC")
            return True
    log("未在授权窗口点「是」，或等待超时。可再点一次「一键修复」")
    return False


def reset_winhttp(log, elevate: bool = True) -> bool:
    """Clear WinHTTP so captive-portal / cafe Wi-Fi login pages can load."""
    run(["netsh", "winhttp", "reset", "proxy"], timeout=15)
    if winhttp_proxy().get("direct"):
        log("WinHTTP 已恢复直连（登录页不再走旧代理）")
        return True
    if is_admin():
        log("当前已是管理员，但 WinHTTP 仍未复位")
        return False
    if not elevate:
        return False
    from .common import APP_DIR

    APP_DIR.mkdir(parents=True, exist_ok=True)
    result = APP_DIR / "elevated-winhttp.txt"
    result.unlink(missing_ok=True)
    log("需要管理员权限才能清掉 WinHTTP 代理，已弹出授权窗口，请点「是」")
    rc = _elevate_self("direct", result, "reset")
    if rc <= 32:
        log(f"无法弹出管理员授权窗口（代码 {rc}）")
        return False
    for _ in range(150):
        time.sleep(0.4)
        if result.is_file():
            body = result.read_text(encoding="utf-8", errors="replace")
            if body.startswith("OK") and winhttp_proxy().get("direct"):
                log("已授权并复位 WinHTTP，浏览器将直连咖啡厅登录页")
                return True
            if winhttp_proxy().get("direct"):
                log("WinHTTP 已恢复直连")
                return True
            log("管理员命令未成功：" + body.replace("\n", " ")[:160])
            return False
        if winhttp_proxy().get("direct"):
            log("WinHTTP 已恢复直连")
            return True
    log("未在授权窗口点「是」，或等待超时。可再点一次「处理网页登录」")
    return False


def stop_abc(log) -> None:
    if not abc_running():
        return
    for _ in range(4):
        run(["taskkill", "/F", "/T", "/IM", "abcfast.exe"], timeout=15)
        time.sleep(0.7)
        if not abc_running():
            portscan.invalidate()
            log("已退出 FastABC（会抢走访客网登录页）")
            return
    portscan.invalidate()
    log("已请求退出 FastABC，但进程还在。登录页可能仍被挡住")


def set_http_proxy(port: int, log) -> None:
    import winreg

    addr = f"127.0.0.1:{port}"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, IE_KEY, 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, "ProxyEnable", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(k, "ProxyServer", 0, winreg.REG_SZ, addr)
        winreg.SetValueEx(k, "ProxyOverride", 0, winreg.REG_SZ, PROXY_BYPASS)
    env_vars = {
        name: f"http://{addr}"
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy")
    }
    try:
        from .win32_net import set_user_env_fast
        set_user_env_fast(env_vars)
    except Exception:
        for name, val in env_vars.items():
            ctypes.windll.kernel32.SetEnvironmentVariableW(name, val)
    try:
        ctypes.windll.wininet.InternetSetOptionW(None, 39, None, 0)
        ctypes.windll.wininet.InternetSetOptionW(None, 37, None, 0)
    except Exception:
        pass
    log(f"已设置系统代理 http://{addr}")


def chatgpt_client_status(http: int | None, tap: bool, campus_up: bool) -> dict:
    """How the local ChatGPT / OpenAI desktop app will get abroad."""
    ie = ie_proxy()
    winhttp = winhttp_proxy()
    running = chatgpt_app_running()
    if http and ie.get("enable") and ie.get("port") == http and winhttp.get("port") == http:
        detail = f"ChatGPT 软件走系统代理 127.0.0.1:{http}"
        return {"status": "ok", "detail": detail, "running": running}
    if http and ie.get("enable") and ie.get("port") == http and winhttp.get("direct"):
        return {
            "status": "warn",
            "detail": "IE 代理已设，但 WinHTTP 仍直连，商店版 ChatGPT 会绕过 FastABC",
            "running": running,
        }
    if http:
        return {
            "status": "warn",
            "detail": f"HTTP {http} 可用，系统代理未指向它，ChatGPT 软件不会走 FastABC",
            "running": running,
        }
    if tap and not campus_up:
        return {"status": "ok", "detail": "ChatGPT 软件走 FastABC TAP", "running": running}
    if tap and campus_up:
        return {
            "status": "warn",
            "detail": "校园 VPN 与 TAP 并存时 ChatGPT 不能靠 TAP，需要 HTTP/SOCKS 代理",
            "running": running,
        }
    return {"status": "off", "detail": "没有 FastABC 出口，ChatGPT 软件无法出国", "running": running}


def ensure_chatgpt_client(cfg: dict, log, elevate: bool | None = None) -> dict:
    """Keep the local ChatGPT desktop app on FastABC. No SSH required."""
    from .cisco import cisco_status
    from .roles import want_chatgpt_app
    from .captive import last as captive_last

    if captive_last().get("needs_release"):
        log("网页登录未完成，不设置系统代理，避免再次挡住登录页")
        return {"status": "warn", "detail": "请先完成咖啡厅验证码登录"}

    found = portscan.discover(force=True)
    campus = cisco_status()
    tap = tap_up()
    http = found.best_http
    socks = found.best_socks
    if elevate is None:
        elevate = want_chatgpt_app(cfg)
    if http:
        set_http_proxy(http, log)
        sync_winhttp(f"127.0.0.1:{http}", log, elevate=elevate)
        if chatgpt_app_running():
            log("检测到本机 ChatGPT 桌面版：已指向 FastABC。若窗口仍不通，请关掉 ChatGPT 再打开")
        return chatgpt_client_status(http, tap, bool(campus.get("up")))
    if socks:
        http_port = pick_free_http_port()
        if start_http_forwarder(http_port, socks, log):
            set_http_proxy(http_port, log)
            sync_winhttp(f"127.0.0.1:{http_port}", log, elevate=elevate)
            if chatgpt_app_running():
                log("检测到本机 ChatGPT 桌面版：已经 SOCKS 转发。若窗口仍不通，请关掉再打开")
            return chatgpt_client_status(http_port, tap, bool(campus.get("up")))
    if tap and not campus.get("up"):
        clear_dead_proxy(log)
        log("无 HTTP 代理，ChatGPT 走 FastABC TAP 全局隧道")
        return chatgpt_client_status(None, True, False)
    log("没有可用的 FastABC 出口，本机 ChatGPT 软件无法出国")
    return chatgpt_client_status(None, tap, bool(campus.get("up")))


def _stop_forwarder() -> None:
    from .common import APP_DIR
    pid_file = APP_DIR / "forwarder.pid"
    stopped = False
    if pid_file.is_file():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            if pid > 0:
                run(["taskkill", "/F", "/T", "/PID", str(pid)], timeout=5)
                stopped = True
        except Exception:
            pass
        try:
            pid_file.unlink(missing_ok=True)
        except OSError:
            pass
    if not stopped:
        run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-CimInstance Win32_Process | "
                "Where-Object { $_.CommandLine -and "
                "($_.CommandLine -match 'http_to_socks.py' -or $_.CommandLine -match '--http-forwarder') } | "
                "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -EA SilentlyContinue }",
            ],
            timeout=10,
        )
    portscan.invalidate()


def start_http_forwarder(http_port: int, socks_port: int, log) -> bool:
    script = resource_dir() / "http_to_socks.py"
    if not script.is_file():
        log("未找到 http_to_socks.py")
        return False
    _stop_forwarder()
    if getattr(sys, "frozen", False):
        cmd = [sys.executable, "--http-forwarder", "--listen", str(http_port), "--socks", str(socks_port)]
        cwd = str(Path(sys.executable).parent)
    else:
        py = Path(r"C:\Users\yjl18\AppData\Local\Programs\Python\Python313\python.exe")
        python = str(py) if py.is_file() else "python"
        cmd = [python, "-u", str(script), "--listen", str(http_port), "--socks", str(socks_port)]
        cwd = str(script.parent)
    env = os.environ.copy()
    if getattr(sys, "frozen", False):
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    proc = subprocess.Popen(cmd, cwd=cwd, creationflags=subprocess.CREATE_NO_WINDOW, env=env)
    try:
        from .common import APP_DIR
        (APP_DIR / "forwarder.pid").write_text(str(proc.pid), encoding="utf-8")
    except Exception:
        pass
    time.sleep(0.5)
    portscan.invalidate()
    ok = tcp_open("127.0.0.1", http_port, 0.4)
    log(f"HTTP 转发 {http_port} -> SOCKS {socks_port}: {'成功' if ok else '失败'}")
    return ok


def pick_free_http_port() -> int:
    return portscan.pick_free_http_port()


def relaunch_abc(exe: Path, log) -> bool:
    run(["taskkill", "/F", "/IM", "abcfast.exe"], timeout=15)
    time.sleep(1.5)
    wrapper = resource_dir() / "launch-abc-clean.cmd"
    wrapper.write_text(
        f'@echo off\r\nset HTTP_PROXY=\r\nset HTTPS_PROXY=\r\nset ALL_PROXY=\r\n'
        f'set http_proxy=\r\nset https_proxy=\r\nset all_proxy=\r\n'
        f'start "" /D "{exe.parent}" "{exe}"\r\n',
        encoding="gbk",
        errors="replace",
    )
    try:
        env = os.environ.copy()
        for n in PROXY_ENV:
            env.pop(n, None)
        subprocess.Popen([str(exe)], cwd=str(exe.parent), env=env)
        log(f"已启动 ABC: {exe}")
        return True
    except OSError as e:
        if getattr(e, "winerror", None) == 740:
            rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", str(wrapper), None, str(exe.parent), 1)
            log("已请求管理员权限启动 ABC（请在 UAC 点「是」）" if rc > 32 else f"UAC 启动失败 rc={rc}")
            return rc > 32
        log(f"启动 ABC 失败: {e}")
        return False


def repair_proxy_only(cfg: dict, log) -> dict:
    """ABC already up; only add HTTP forwarder if SOCKS exists and HTTP proxy is missing."""
    found = portscan.discover(force=True)
    log("自适应端口: " + portscan.summarize(found))
    result = {"abc": "ok", "proxy": "off", "socks": found.best_socks, "http": found.best_http, "tap": tap_up()}
    from .cisco import cisco_status

    campus = cisco_status()
    if result["tap"] and campus.get("up"):
        log("校园 VPN 在线：不把 TAP 当唯一出口，继续检查 SOCKS/HTTP 分流")
    elif result["tap"]:
        _stop_forwarder()
        result["proxy"] = "tun"
        log("TAP 已连通，不使用 HTTP 代理")
        return result
    if result["http"]:
        log(f"已找到可用 HTTP 代理 127.0.0.1:{result['http']}，跳过")
        set_http_proxy(result["http"], log)
        result["proxy"] = "ok"
        return result
    if found.http_dead:
        log("发现失效 HTTP " + ",".join(str(h.port) for h in found.http_dead) + "，将改用 SOCKS 转发")
        clear_dead_proxy(log)
    socks = result["socks"]
    if not socks:
        log("没有可用的 SOCKS 端口，无法只修代理；请先修 FastABC")
        return result
    http = pick_free_http_port()
    if start_http_forwarder(http, socks, log):
        set_http_proxy(http, log)
        result["http"] = http
        result["proxy"] = "ok"
    return result


def repair_abc(cfg: dict, log) -> dict:
    result = {"abc": "off", "proxy": "off", "socks": None, "http": None, "tap": False}
    clear_dead_proxy(log)
    exe = find_abc_exe(cfg.get("abc_exe") or "")
    if not exe:
        log("未找到 FastABC，已跳过（同学电脑没装 ABC 时属正常）")
        result["abc"] = "na"
        return result
    started = not abc_running()
    if started:
        relaunch_abc(exe, log)
    wait_rounds = 30 if started else 15
    log(f"等待 ABC {'启动并连接' if started else '连上节点'}（自适应扫描 SOCKS/TAP，最多 {wait_rounds * 2} 秒）…")
    for _ in range(wait_rounds):
        time.sleep(2)
        portscan.invalidate()
        if find_socks_port() or tap_up():
            break
    result["tap"] = tap_up()
    found = portscan.discover(force=True)
    log("自适应端口: " + portscan.summarize(found))
    socks = found.best_socks
    result["socks"] = socks
    from .cisco import cisco_status

    campus = cisco_status()
    from .roles import want_socks_split

    split = want_socks_split(cfg) or bool(campus.get("up"))
    if split and result["tap"]:
        log("咖啡厅/宿舍请把 FastABC 改成规则/代理模式（保留 SOCKS），不要全局 TAP。"
            "否则稍后开校园 VPN 会和 TAP 抢默认路由。")
        if socks:
            log(f"改走 ABC SOCKS {socks} 作为 ChatGPT 出口，校园网留给 aTrust")
        else:
            result["abc"] = "warn"
            result["proxy"] = "conflict"
            log("请在 ABC 窗口关闭全局隧道，连上 SOCKS 节点后再点修复")
            return result
    elif result["tap"]:
        _stop_forwarder()
        result["abc"] = "ok"
        result["proxy"] = "tun"
        log("ABC 全局隧道 (TAP) 已连通，不使用本地 HTTP 代理")
        return result
    if socks:
        if found.best_http:
            log(f"已有可用 HTTP {found.best_http}，不再另开转发")
            set_http_proxy(found.best_http, log)
            result["http"] = found.best_http
            result["proxy"] = "ok"
        else:
            if found.http_dead:
                log("跳过失效 HTTP " + ",".join(str(h.port) for h in found.http_dead))
            http = pick_free_http_port()
            if start_http_forwarder(http, socks, log):
                set_http_proxy(http, log)
                result["http"] = http
                result["proxy"] = "ok"
        result["abc"] = "ok"
        return result
    if abc_running():
        result["abc"] = "warn"
        log(f"ABC 在运行，但 {wait_rounds * 2} 秒内未出现 TAP/SOCKS。"
            "请在 ABC 窗口点「再试一次」或换节点，然后重新检查")
    else:
        log("ABC 未能启动")
    return result
