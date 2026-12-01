from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import datetime as dt
import time
from pathlib import Path
from urllib.parse import urlparse

from . import abc_local, antigravity_diag, captive, cisco, codex_wrap, cursor_ssh, problems, roles, ydrive
from . import ports as portscan
from .common import run, ssh_configured
from .check_round import diagnostic_round, submit_in_round, timed_call

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
SITE_PROBES = (
    ("baidu", "百度", ("https://www.baidu.com/",)),
    ("chatgpt", "ChatGPT", ("https://chatgpt.com/", "https://chat.openai.com/")),
    ("scholar", "谷歌学术", ("https://scholar.google.com/", "https://scholar.google.com.hk/")),
)

BROKEN = {"err", "off", "warn"}
CARD_NAMES = (
    ("captive", "网页登录 / 访客 Wi-Fi"),
    ("ecnu_portal", "华东师大校园网登录与直连"),
    ("abc", "FastABC"),
    ("proxy", "本地代理"),
    ("antigravity", "Antigravity AI 助手"),
    ("campus", "校园 VPN"),
    ("ssh", "SSH"),
    ("cursor", "Cursor 远程"),
    ("codex", "Codex 隧道"),
    ("ydrive", "Y 盘"),
)


def _broken(item: dict | None) -> bool:
    return (item or {}).get("status") in BROKEN


def _mark(status: str) -> str:
    return {
        "ok": "正常，跳过",
        "na": "未启用，跳过",
        "warn": "异常，待修",
        "err": "异常，待修",
        "off": "异常，待修",
    }.get(status or "na", status or "")


def _codex_repair_result(code: int) -> dict:
    if code == 0:
        return {"status": "ok", "detail": "隧道修复完成；Codex 已能正常使用时无需重新登录"}
    if code == 2:
        return {"status": "warn", "detail": "隧道仅部分探测通过（exit 2），不能确认 Codex 可用"}
    return {"status": "err", "detail": f"exit {code}"}


def _codex_status(cfg: dict) -> dict:
    data = codex_wrap.codex_status_record(cfg)
    if data is None:
        return {"status": "off", "detail": "尚未建立隧道（端口将自适应查找）"}
    used = data.get("_port") or "未知"
    if data.get("_read_error"):
        return {"status": "warn", "detail": f"端口 {used} 有状态文件但无法读取", "actual_port": used}
    raw = str(data.get("status") or "").lower()
    if not data.get("_running"):
        return {
            "status": "off",
            "detail": f"端口 {used} 的监控未在运行。",
            "actual_port": used,
        }
    if not data.get("_fresh"):
        return {
            "status": "warn",
            "detail": f"端口 {used} 状态已超过 2 分钟未更新，不能确认隧道仍可用",
            "actual_port": used,
        }
    if raw in ("healthy", "ok"):
        probes = data.get("remote_probes")
        all_401 = (
            isinstance(probes, dict) and bool(probes)
            and all((p or {}).get("http_status") == 401 for p in probes.values())
        )
        return {
            "status": "ok",
            "detail": f"端口 {used} 网络链路正常（HTTPS 探测通过）",
            "actual_port": used,
            "transport_only": True,
            "login_verified": False,
            "monitor_note": (
                "所有探测都返回 401：这只证明传输层可达，且本次探测未验证登录凭证。"
                "若 Codex 实际报 401 Unauthorized / invalid_api_key，说明服务器上的登录凭证已失效，"
                "请在服务器运行 . ~/.config/codex-network/env.sh && codex login --device-auth 重新登录；"
                "隧道修复无法解决账号问题。"
                if all_401 else
                "当前监控未提供独立登录服务探测；这不是网络故障，不影响已有 Codex 会话，"
                "可在任务结束后按需更新监控。"
                if not isinstance(probes, dict) or "login" not in probes else
                "匿名网络探测不判断账号登录状态；Codex 已能正常使用时无需操作。"
            ),
            "runtime": data.get("runtime") or {},
        }
    if raw == "degraded":
        return {"status": "warn", "detail": f"端口 {used} 仅部分 HTTPS 探测通过", "actual_port": used}
    if raw == "starting":
        return {"status": "warn", "detail": f"端口 {used} 正在建立", "actual_port": used}
    if raw in ("error", "failed"):
        err = str(data.get("error") or "").strip()
        ssh_err = ""
        err_path = Path(str(data.get("_path"))).parent / "ssh-error.log"
        if err_path.is_file():
            try:
                lines = err_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
                ssh_err = lines[-1] if lines else ""
            except OSError:
                pass
        text = ssh_err or err or "隧道失败"
        lower = text.lower()
        if "forwarding failed" in lower or "listen port" in lower or "port conflict" in lower:
            text = f"远端 {used} 已被占用，将换空闲端口重建"
        elif "no usable local proxy" in lower:
            text = "本机代理不可用，隧道无法建立"
        return {"status": "err", "detail": text[:90], "actual_port": used}
    if raw == "stopped":
        return {"status": "off", "detail": f"端口 {used} 监控已停止", "actual_port": used}
    return {"status": "warn", "detail": f"端口 {used} {raw or '状态未知'}", "actual_port": used}


def _curl(url: str, timeout: int = 8, proxy: str | None = None) -> tuple[int | None, float | None, str]:
    cmd = [
        "curl.exe", "-sS", "-I", "-L", "--max-redirs", "3", "-A", UA,
        "-o", "NUL", "-w", "%{http_code} %{time_total}",
        "--connect-timeout", "4", "--max-time", str(timeout),
        # Blocked CRL and OCSP endpoints would otherwise read as "site unreachable".
        "--ssl-no-revoke",
    ]
    if proxy:
        cmd += ["-x", proxy]
    else:
        cmd[1:1] = ["--noproxy", "*"]
    cmd.append(url)
    r = run(cmd, timeout=timeout + 3)
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "fail").strip().replace("\n", " ")[:120]
        parts = (r.stdout or "").strip().split()
        code = None
        sec = None
        if len(parts) >= 2:
            try:
                code, sec = int(parts[0]), float(parts[1])
            except ValueError:
                pass
        return code, sec, err
    parts = (r.stdout or "").strip().split()
    try:
        return int(parts[0]), float(parts[1]), ""
    except (ValueError, IndexError):
        return None, None, (r.stdout or "")[:80]


def _site_status(code: int | None, err: str, key: str = "") -> str:
    if code is not None and 200 <= code < 400:
        return "ok"
    # ChatGPT.com often returns 403 to curl; the desktop app uses the system proxy instead.
    if key == "chatgpt" and code in (401, 403, 404, 405, 429):
        return "ok"
    if code in (401, 403, 404, 405, 429):
        return "warn"
    return "err"


def _probe_single_url(url: str, proxy: str | None, key: str) -> dict:
    code, sec, err = _curl(url, timeout=8, proxy=proxy)
    return {"code": code, "sec": sec, "err": err, "url": url}


def _probe_site(urls: tuple[str, ...], proxy: str | None, key: str = "") -> dict:
    if len(urls) == 1:
        return _probe_single_url(urls[0], proxy, key)
    from concurrent.futures import ThreadPoolExecutor, as_completed
    best = None
    with ThreadPoolExecutor(max_workers=len(urls)) as executor:
        futures = {submit_in_round(executor, _probe_single_url, u, proxy, key): u for u in urls}
        for fut in as_completed(futures):
            res = fut.result()
            if _site_status(res.get("code"), res.get("err") or "", key) in ("ok", "warn"):
                return res
            if best is None:
                best = res
    return best or {"code": None, "sec": None, "err": "fail", "url": urls[0]}


def probe_sites(proxy: str | None, log) -> dict:
    results = {}
    with ThreadPoolExecutor(max_workers=len(SITE_PROBES)) as pool:
        futures = {
            submit_in_round(pool, _probe_site, urls, proxy, key): (key, title)
            for key, title, urls in SITE_PROBES
        }
        for fut in futures:
            key, title = futures[fut]
            raw = fut.result()
            status = _site_status(raw.get("code"), raw.get("err") or "", key)
            sec = raw.get("sec")
            code = raw.get("code")
            if status == "ok" and key == "chatgpt" and code not in (None,) and not (200 <= int(code) < 400):
                detail = f"已连通（HTTP {code}，桌面版经系统代理）"
            elif status == "ok":
                detail = f"{code} · {sec:.2f} 秒" if sec is not None else str(code)
            elif status == "warn":
                detail = f"已连上但返回 {code}"
            else:
                host = urlparse(str(raw.get("url") or "")).hostname or title
                detail = f"无法连接 {host}"
            item = {"status": status, "detail": detail, **raw, "title": title}
            results[key] = item
            extra = f" {raw.get('err')}" if status == "err" and raw.get("err") else ""
            log(f"探测 {title} {raw.get('url')} → {detail}{extra}")
    failed = [results[k]["title"] for k, _, _ in SITE_PROBES if results.get(k, {}).get("status") == "err"]
    if results.get("baidu", {}).get("status") == "ok" and {"ChatGPT", "谷歌学术"} & set(failed):
        log("百度正常，但 ChatGPT/谷歌学术不通：多半是节点质量，请在 ABC 换节点后再诊断")
    return results


def _empty_sites(reason: str) -> dict:
    return {
        key: {"status": "na", "title": title, "detail": reason, "code": None, "sec": None, "err": "", "url": ""}
        for key, title, _ in SITE_PROBES
    }


def check_ecnu_portal(log=None, link: dict | None = None) -> dict:
    """Check connectivity to ECNU portal (https://byyt.ecnu.edu.cn/home/)
    and verify proxy bypass contains *.ecnu.edu.cn and 202.120.*.
    """
    import winreg

    if link is None:
        link = captive.link_info()
    ssid = link.get("ssid") or link.get("name") or ""
    dns_list = link.get("dns") or []

    is_ecnu_net = any("ecnu" in str(x).lower() for x in (ssid, link.get("name") or ""))
    if not is_ecnu_net:
        for d in dns_list:
            if str(d).startswith("202.120."):
                is_ecnu_net = True
                break

    ie = abc_local.ie_proxy()
    override = ""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, abc_local.IE_KEY, 0, winreg.KEY_READ) as k:
            override = str(winreg.QueryValueEx(k, "ProxyOverride")[0] or "")
    except OSError:
        pass

    portal_url = "https://byyt.ecnu.edu.cn/home/"
    if not is_ecnu_net and "byyt.ecnu.edu.cn" not in override:
        return {
            "status": "na",
            "is_ecnu_env": False,
            "detail": "当前未处于华东师范大学校园网环境",
            "evidence": [],
            "portal_url": portal_url,
        }

    proxy_enabled = bool(ie.get("enable"))
    proxy_server = ie.get("server") or ""
    bypass_has_ecnu = ("*.ecnu.edu.cn" in override or "ecnu.edu.cn" in override) and ("202.120.*" in override or "202.120." in override)

    code_direct, _, err_direct = _curl(portal_url, timeout=4, proxy=None)

    in_ecnu = is_ecnu_net or (code_direct is not None and 200 <= code_direct < 400) or ("byyt.ecnu.edu.cn" in override)

    if not in_ecnu:
        return {
            "status": "na",
            "is_ecnu_env": False,
            "detail": "当前未处于华东师范大学校园网环境",
            "evidence": [],
            "portal_url": portal_url,
        }

    evidence = []
    if ssid:
        evidence.append(f"当前网络：{ssid}")
    if dns_list:
        evidence.append("网卡 DNS：" + ",".join(dns_list))

    proxy_blocks = False
    if proxy_enabled and not bypass_has_ecnu:
        proxy_blocks = True
        evidence.append(f"本地代理：开启中（{proxy_server}），但绕过名单缺少 *.ecnu.edu.cn")
    elif proxy_enabled:
        evidence.append(f"本地代理：开启中（{proxy_server}），已配置 *.ecnu.edu.cn 绕过名单")
    else:
        evidence.append("本地代理：未开启系统代理")

    if code_direct is not None and 200 <= code_direct < 400:
        evidence.append(f"直连登录页：正常 (HTTP {code_direct})")
    else:
        evidence.append(f"直连登录页：异常 ({err_direct or '无响应'})")

    if proxy_blocks:
        status = "warn"
        detail = "校园网登录页被本地代理拦截超时，需添加 *.ecnu.edu.cn 至绕过名单"
    elif code_direct is None or code_direct >= 400:
        status = "err"
        detail = f"无法访问百叶同心登录页（{err_direct or '连接失败'}），请检查网络连接"
    else:
        status = "ok"
        detail = "华东师大百叶同心登录页（byyt.ecnu.edu.cn）可正常直连访问"

    if log:
        log(f"华东师大校园网检查：{detail}")

    return {
        "status": status,
        "is_ecnu_env": True,
        "detail": detail,
        "evidence": evidence,
        "portal_url": portal_url,
        "proxy_blocks": proxy_blocks,
    }


def repair_ecnu_portal(cfg: dict, log) -> dict:
    """Repair ECNU portal connectivity: add bypass, flush DNS, and open login page."""
    execution_started = time.perf_counter()
    log("—— 正在修复华东师大校园网直连与登录 ——")
    abc_local.ensure_ecnu_bypass(log)
    run(["ipconfig", "/flushdns"], timeout=15)
    log("已刷新本机 DNS 解析缓存")
    portal_url = "https://byyt.ecnu.edu.cn/home/"
    captive._open_url(portal_url, log)
    log(f"已在默认浏览器中打开华东师大百叶同心登录页：{portal_url}")
    execution = time.perf_counter() - execution_started
    log(f"[耗时] 校园网修复执行：{execution:.2f} 秒")
    final = snapshot(cfg, log)
    final["repair"] = {"key": "ecnu_portal"}
    final["repair_timings"] = {"execution": execution, "verification": final["timings"]["total"]}
    return final


def _attach_view(cfg: dict, out: dict, cap: dict) -> dict:
    if "ecnu_portal" not in out:
        out["ecnu_portal"] = (
            {"status": "na", "detail": "Wi-Fi 直连模式不检查校园网"}
            if roles.wifi_only(cfg) else check_ecnu_portal(link=cap.get("link"))
        )
    summary = captive.summarize(cap)
    out["network_summary"] = summary
    out["captive_info"] = cap
    out["profile"] = roles.resolve_profile(cfg)
    out["profile_label"] = roles.scope_label(cfg)
    out["problems"] = problems.from_snapshot(cfg, out)
    retained = set((out.get("verification") or {}).get("retained") or [])
    dependencies = {
        "cafe": {"captive"}, "abc_gpt": {"abc", "proxy", "sites"},
        "antigravity": {"antigravity"}, "dorm_vpn": {"campus", "abc", "proxy"},
        "cursor_ssh": {"ssh", "cursor"}, "codex": {"ssh", "codex"},
        "ydrive": {"ssh", "ydrive"}, "ecnu_portal": {"ecnu_portal"},
    }
    times = (out.get("verification") or {}).get("card_checked_at") or {}
    for item in out["problems"]:
        sources = dependencies.get(item["key"], set())
        kept = retained & sources
        if kept:
            item["evidence_state"] = "retained" if kept == sources else "mixed"
            item["retained"] = True
            stamp = ", ".join(sorted({times.get(key, "时间未知") for key in kept}))
            item["evidence"].append(f"部分依据沿用上次检查（{stamp}），本次未复查这些项")
            item["reason_short"] += "（含上次检查结果）"
        else:
            item["evidence_state"] = "fresh"
    return out


def _snapshot_portal(cfg: dict, log, cap: dict, label: str, profile: str) -> dict:
    """Guest Wi-Fi: only report leftover config that blocks the login page."""
    leftover = cap.get("blockers") or []
    skip = {"status": "na", "detail": "网页登录未完成前不改这项"}
    if leftover:
        abc = {
            "status": "warn",
            "detail": "先处理网页登录并退出 FastABC。登录页打不开时不要开加速器",
        }
        proxy = {
            "status": "err",
            "detail": "系统代理 " + "、".join(leftover) + " 会挡住浏览器登录页",
        }
    else:
        abc = dict(skip)
        proxy = dict(skip)
    cap_card = {"status": cap.get("status") or "na", "detail": cap.get("detail") or ""}
    log("网页登录未完成：不探测 SSH、不改绑定、不开 FastABC")
    out = {
        "abc": abc,
        "proxy": proxy,
        "antigravity": dict(skip),
        "campus": dict(skip),
        "ssh": dict(skip),
        "cursor": dict(skip),
        "codex": dict(skip),
        "ydrive": dict(skip),
        "captive": cap_card,
        "ecnu_portal": dict(skip),
        "tap": False,
        "socks": None,
        "http": None,
        "sites": _empty_sites("登录完成前不探测"),
        "probes": {},
        "profile": profile,
        "lab": False,
        "profile_label": label,
        "captive_info": cap,
        "steps": [],
        "flow": "login",
        "light": False,
        "problems": [],
    }
    return _attach_view(cfg, out, cap)


@diagnostic_round("基础检查")
def lightweight_check(cfg: dict, log) -> dict:
    """Startup / homepage: read-only network summary. Does not write SSH bind or start ABC."""
    log("基础网络检查（只读，不改系统配置）")
    cap = timed_call("网络与网页登录", log, captive.diagnose, log, cfg=cfg)
    summary = captive.summarize(cap)
    skip = {"status": "na", "detail": "尚未检查"}
    log(summary.get("title") or "基础网络检查完成")
    if summary.get("kind") == "need_login":
        out = _snapshot_portal(cfg, log, cap, roles.scope_label(cfg), roles.resolve_profile(cfg))
        out["light"] = True
        return _attach_view(cfg, out, cap)
    out = {
        "abc": dict(skip),
        "proxy": dict(skip),
        "antigravity": dict(skip),
        "campus": dict(skip),
        "ssh": dict(skip),
        "cursor": dict(skip),
        "codex": dict(skip),
        "ydrive": dict(skip),
        "captive": {"status": cap.get("status") or "na", "detail": cap.get("detail") or ""},
        "tap": False,
        "socks": None,
        "http": None,
        "sites": _empty_sites("尚未检查"),
        "probes": {},
        "profile": roles.resolve_profile(cfg),
        "lab": False,
        "profile_label": roles.scope_label(cfg),
        "captive_info": cap,
        "steps": [],
        "flow": "",
        "light": True,
        "problems": [],
        "network_summary": summary,
    }
    out["ecnu_portal"] = (
        {"status": "na", "detail": "Wi-Fi 直连模式不检查校园网"}
        if roles.wifi_only(cfg) else timed_call("校园网直连", log, check_ecnu_portal, link=cap.get("link"))
    )
    return _attach_view(cfg, out, cap)



def _local_status(cfg: dict, log, cap: dict, found, lab: bool) -> dict:
    """Keep the existing ABC / system proxy / VPN decisions in one place."""
    tap = abc_local.tap_up()
    campus_info = cisco.cisco_status()
    if lab and not roles.campus_direct(cfg):
        campus = {"status": campus_info.get("status") or "na", "detail": campus_info.get("detail") or ""}
        log("校园 VPN: " + campus["detail"])
    elif lab:
        campus = {"status": "na", "detail": "校园网直连实验室，无需校园 VPN"}
        log(campus["detail"])
    else:
        campus = {"status": "na", "detail": "未启用校园 VPN 检查"}
        log("未启用实验室校园 VPN 检查，跳过 aTrust / SSH 绑定")
    if lab and ssh_configured(cfg):
        need, bind_now = cisco.bind_needs_repair(cfg)
        if need:
            log(f"SSH 绑定可能需要在修复远程连接时更新（当前 {bind_now}）。检查本身不改配置。")
    elif not lab:
        pass
    else:
        log("未填写 SSH，跳过实验室连接检查")
    log("自适应端口: " + portscan.summarize(found))
    socks = found.best_socks
    http = found.best_http
    abc_exe = abc_local.find_abc_exe(cfg.get("abc_exe") or "")
    running = abc_local.abc_running()

    if not abc_exe:
        abc = {"status": "na", "detail": "未安装 FastABC"}
    elif campus_info.get("up") and tap and not socks:
        abc = {"status": "warn", "detail": "校园 VPN+ABC 全局 TAP 冲突，请改 ABC 为代理/规则模式"}
    elif campus_info.get("up") and socks:
        abc = {"status": "ok", "detail": f"代理分流：校园网走 {(campus_info.get('client') or '校园 VPN')}，ChatGPT 走 SOCKS5（端口 {socks}）"}
    elif tap:
        abc = {"status": "ok", "detail": "TAP 全局隧道已连接"}
    elif socks and running:
        abc = {"status": "ok", "detail": f"SOCKS {socks} 在线"}
    elif socks:
        abc = {"status": "ok", "detail": f"发现 SOCKS {socks}"}
    elif running:
        abc = {"status": "warn", "detail": "进程在跑但未发现 SOCKS/TAP"}
    else:
        abc = {"status": "off", "detail": "未运行"}

    if roles.want_socks_split(cfg) and tap and not cap.get("needs_release"):
        split_target = "校园网直连实验室" if roles.campus_direct(cfg) else "同时开校园 VPN"
        if socks:
            abc = {
                "status": "warn",
                "detail": f"仍开着全局 TAP。请改成规则/代理模式，只用 SOCKS {socks}，以便{split_target}",
            }
        else:
            abc = {
                "status": "warn",
                "detail": f"请把 FastABC 改成规则/代理模式（不要全局 TAP），以便{split_target}",
            }

    if (campus_info.get("up") or roles.want_socks_split(cfg)) and tap:
        proxy_pref_tap = False
    else:
        proxy_pref_tap = bool(tap)

    client = abc_local.chatgpt_client_status(http, bool(tap), bool(campus_info.get("up")))
    if proxy_pref_tap and client.get("status") == "ok":
        proxy = {"status": "ok", "detail": "走 TAP，ChatGPT 软件跟 TAP 出国"}
    elif http and client.get("status") == "ok":
        proxy = {"status": "ok", "detail": f"127.0.0.1:{http} 可用，ChatGPT 软件已指向它"}
    elif http:
        proxy = {"status": client.get("status") or "warn", "detail": client.get("detail") or f"127.0.0.1:{http} 探测可用"}
    elif found.http_dead and socks:
        dead = ",".join(str(h.port) for h in found.http_dead)
        proxy = {"status": "warn", "detail": f"HTTP {dead} 已失效，仅有 SOCKS {socks}"}
    elif socks:
        proxy = {"status": "warn", "detail": f"仅有 SOCKS {socks}，还没有可用 HTTP"}
    elif found.http_dead:
        dead = ",".join(str(h.port) for h in found.http_dead)
        proxy = {"status": "err", "detail": f"HTTP {dead} 端口开着但连不上"}
    else:
        proxy = {"status": "off", "detail": "无本地代理"}

    if cap.get("needs_release"):
        if tap or abc_local.abc_running():
            abc = {
                "status": "warn",
                "detail": "请先处理网页登录并退出 FastABC。登录完成后再开加速器",
            }
        ie = abc_local.ie_proxy()
        if ie.get("enable") or abc_local.winhttp_proxy().get("port"):
            proxy = {
                "status": "err",
                "detail": "系统代理会挡住登录页，请先处理网页登录",
            }

    return {
        "abc": abc, "proxy": proxy, "campus": campus,
        "tap": tap, "socks": socks, "http": http,
        "campus_info": campus_info,
    }


def _ydrive_status(cfg: dict, ssh: dict, *, focused: bool = False) -> dict:
    if not cfg.get("ydrive_enabled"):
        return {"status": "na", "detail": "未启用 Y 盘"}
    if not ssh_configured(cfg):
        return {"status": "na", "detail": "Y 盘需要 SSH"}
    if focused and ssh.get("status") != "ok":
        return {"status": "err", "detail": "SSH 不通，无法确认 Y 盘远程连接"}
    if not ydrive.sshfs_installed():
        return {"status": "err", "detail": "未安装 SSHFS-Win"}
    return ydrive.drive_status(str(cfg.get("ydrive_letter") or "Y"))


def _probe_proxy(local: dict) -> str | None:
    if local["campus_info"].get("up") or not local["tap"]:
        if local["http"]:
            return f"http://127.0.0.1:{local['http']}"
        if local["socks"]:
            return f"socks5h://127.0.0.1:{local['socks']}"
    return None


CHECK_CARDS = {"captive", "abc", "proxy", "campus", "ssh", "cursor", "codex", "ydrive",
               "sites", "antigravity", "ecnu_portal"}
FOCUSED_CHECKS = {
    "codex": {"codex"},
    "cursor": {"cursor", "codex"},
    "cursor_ssh": {"cursor", "codex"},
    "ssh": {"cursor", "codex"},
    "ydrive": {"ydrive", "codex"},
}


def _network_identity(cap: dict, local: dict) -> dict:
    link = cap.get("link") or {}
    fields = ("present", "has_ip", "ip", "gateway", "idx", "ssid", "dns")
    identity = {key: link.get(key) for key in fields}
    identity["dns"] = sorted(link.get("dns") or [])
    campus = local["campus_info"]
    return {
        "link": identity, "tap": bool(local["tap"]),
        "campus_up": bool(campus.get("up")), "campus_ip": campus.get("ip") or "",
        "http": local["http"], "socks": local["socks"],
    }


def _network_changed(previous: dict, cap: dict, local: dict) -> bool:
    old = (previous.get("verification") or {}).get("network_identity")
    return old is None or old != _network_identity(cap, local)


def _verification(out: dict, previous: dict | None, checked: set[str], *, identity=None) -> None:
    stamp = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    prior = (previous or {}).get("verification") or {}
    card_times = dict(prior.get("card_checked_at") or {})
    for key in checked:
        card_times[key] = stamp
    retained = (CHECK_CARDS & out.keys()) - checked
    out["verification"] = {
        "kind": "partial" if previous is not None and retained else "full",
        "checked": sorted(checked), "retained": sorted(retained),
        "checked_at": stamp, "card_checked_at": card_times,
        "network_identity": identity,
    }


@diagnostic_round("完整检查")
def snapshot(cfg: dict, log) -> dict:
    return _snapshot(cfg, log)


@diagnostic_round("专项复查")
def recheck(cfg: dict, log, key: str, previous: dict | None) -> dict:
    """Only leaf repairs use partial verification; broad network changes stay full."""
    checks = FOCUSED_CHECKS.get(key)
    if checks is None or not previous or previous.get("light"):
        return _snapshot(cfg, log)
    return _snapshot(cfg, log, previous=previous, checks=checks)


def _snapshot(cfg: dict, log, *, previous: dict | None = None, checks: set[str] | None = None) -> dict:
    profile = roles.resolve_profile(cfg)
    label = roles.scope_label(cfg)
    cap = timed_call("网络与网页登录", log, captive.diagnose, log, cfg)
    lab = roles.lab_needed(cfg) and not cap.get("needs_release")
    if cap.get("needs_release") or cap.get("awaiting_user_login"):
        log(f"{label} · 当前需要先完成网页登录 — 只处理登录页，不改 SSH / FastABC")
        out = _snapshot_portal(cfg, log, cap, label, profile)
        _verification(out, None, CHECK_CARDS & out.keys())
        return out

    if roles.wifi_only(cfg):
        log(f"{label} · 只检查电脑 Wi-Fi 与外网网页，不接 VPN / 校园网 / FastABC")
        skip = {"status": "na", "detail": "Wi-Fi 直连模式不检查"}
        out = {
            "abc": {"status": "na", "detail": "Wi-Fi 直连模式不检查 FastABC"},
            "proxy": {"status": "na", "detail": "Wi-Fi 直连模式不改本机代理"},
            "antigravity": {"status": "na", "detail": "Wi-Fi 直连模式不检查 Antigravity"},
            "campus": {"status": "na", "detail": "Wi-Fi 直连模式不检查校园 VPN"},
            "ssh": dict(skip), "cursor": dict(skip), "codex": dict(skip), "ydrive": dict(skip),
            "captive": {"status": cap.get("status") or "na", "detail": cap.get("detail") or ""},
            "ecnu_portal": {"status": "na", "detail": "Wi-Fi 直连模式不检查校园网"},
            "tap": False, "socks": None, "http": None,
            "sites": _empty_sites("Wi-Fi 直连模式不探测 ChatGPT / 谷歌学术"),
            "probes": {}, "profile": profile, "lab": False, "profile_label": label,
            "captive_info": cap, "steps": [], "flow": "", "light": False,
        }
        _verification(out, None, CHECK_CARDS & out.keys())
        return _attach_view(cfg, out, cap)

    found = timed_call("本机代理端口", log, portscan.discover)
    local = timed_call("本机代理与 VPN 状态", log, _local_status, cfg, log, cap, found, lab)
    if previous is not None and _network_changed(previous, cap, local):
        log("网络、VPN 或代理端口已变化，本次扩大为完整复查")
        previous, checks = None, None
    full = previous is None
    requested = CHECK_CARDS if full else set(checks or ())
    out = deepcopy(previous) if previous is not None else {}
    out.pop("repair", None)
    out.pop("repair_elapsed_seconds", None)
    out.pop("operation_elapsed_seconds", None)
    out.pop("repair_timings", None)
    log(f"{label}（{'完整检查' if full else '专项复查'}，只读；端口自适应扫描）")
    out.update({key: local[key] for key in ("abc", "proxy", "campus", "tap", "socks", "http")})
    checked = {"captive", "abc", "proxy", "campus", "ssh", "codex"}
    skip_lab = {"status": "na", "detail": "未启用实验室服务（不影响 FastABC / ChatGPT）"}
    if not lab:
        out.update({key: dict(skip_lab) for key in ("ssh", "cursor", "codex", "ydrive")})
        checked.update(("cursor", "ydrive"))
    else:
        ssh = timed_call("SSH 连通性", log, codex_wrap.diagnose_ssh, cfg, log) if ssh_configured(cfg) else {
            "status": "na", "detail": "未填写 SSH（选填，不影响 ABC）",
        }
        out["ssh"] = ssh
        if "cursor" in requested:
            if not full and ssh["status"] != "ok":
                out["cursor"] = {"status": "err", "detail": "SSH 不通，无法检查 Cursor 远端"}
            else:
                out["cursor"] = timed_call("Cursor 远程状态", log, cursor_ssh.diagnose_cursor, cfg, log)
            checked.add("cursor")
        if not cfg.get("codex_enabled") or not ssh_configured(cfg):
            out["codex"] = {"status": "na", "detail": "未启用 Codex 隧道"}
        elif ssh["status"] != "ok":
            out["codex"] = {"status": "err", "detail": "SSH 不通，隧道无法建立"}
        else:
            out["codex"] = timed_call("Codex 隧道与登录", log, _codex_status, cfg)
        if "ydrive" in requested:
            out["ydrive"] = timed_call("Y 盘状态", log, _ydrive_status, cfg, ssh, focused=not full)
            checked.add("ydrive")
        if not full and ssh["status"] != "ok":
            # Every dependent old green must be replaced when its prerequisite fails.
            for key, title in (("cursor", "Cursor 远程"), ("ydrive", "Y 盘")):
                if (out.get(key) or {}).get("status") != "na":
                    out[key] = {"status": "err", "detail": f"SSH 不通，无法确认 {title} 连接"}
                    checked.add(key)

    via = _probe_proxy(local)
    if "sites" in requested:
        log(f"站点探测经 {via}" if via else "站点探测直连（TAP 或无代理）")
        out["sites"] = timed_call("常用网站", log, probe_sites, via, log)
        checked.add("sites")
    if "antigravity" in requested:
        out["antigravity"] = timed_call("Antigravity 服务", log, antigravity_diag.diagnose_antigravity, cfg, log, via)
        checked.add("antigravity")
    if "ecnu_portal" in requested:
        out["ecnu_portal"] = timed_call("校园网直连", log, check_ecnu_portal, link=cap.get("link"))
        checked.add("ecnu_portal")
    out.setdefault("sites", _empty_sites("本次未复查"))
    out.setdefault("ecnu_portal", {"status": "na", "detail": "本次未复查"})
    out.update({
        "captive": {"status": cap.get("status") or "na", "detail": cap.get("detail") or ""},
        "probes": {key: {field: value.get(field) for field in ("code", "sec", "err")}
                   for key, value in out["sites"].items()},
        "profile": profile, "lab": lab, "profile_label": label, "captive_info": cap,
        "steps": [], "flow": "", "light": False,
    })
    _verification(out, previous, checked, identity=_network_identity(cap, local))
    return _attach_view(cfg, out, cap)


def _flow_steps(cfg: dict, cap: dict, abc: dict, proxy: dict, campus: dict) -> list[dict]:
    step2 = proxy if (not _broken(abc) and _broken(proxy)) else abc
    return [
        {
            "n": 1, "key": "captive", "title": "① 连 Wi-Fi / 验证码",
            "status": cap.get("status") or "na", "detail": cap.get("detail") or "",
        },
        {
            "n": 2, "key": "abc", "title": "② FastABC",
            "status": step2.get("status") or "na", "detail": step2.get("detail") or "",
        },
        {
            "n": 3, "key": "campus", "title": "③ 校园 VPN",
            "status": campus.get("status") or "na", "detail": campus.get("detail") or "",
        },
    ]


def repair_all(cfg: dict, log, current_snap: dict | None = None) -> dict:
    started = time.perf_counter()
    result = timed_call("一键修复总计", log, _repair_all, cfg, log, current_snap=current_snap)
    result["operation_elapsed_seconds"] = time.perf_counter() - started
    if (result.get("repair") or {}).get("skipped"):
        result["repair_timings"] = {"execution": 0.0, "verification": 0.0}
    return result


def _repair_all(cfg: dict, log, current_snap: dict | None = None) -> dict:
    if current_snap and current_snap.get("problems"):
        log("======== 开始按当前问题修复 ========")
        snap = deepcopy(current_snap)
    else:
        log("======== 先检查当前需要处理的问题 ========")
        snap = snapshot(cfg, log)
    lab = bool(snap.get("lab"))
    if roles.wifi_only(cfg):
        log("Wi-Fi 直连模式：只处理电脑 Wi-Fi 与网页登录，不启动校园 VPN / FastABC。")
    items = snap.get("problems") or []
    for item in items:
        if not item.get("visible"):
            continue
        log(f"  {item.get('label')}: {item.get('reason_short') or item.get('detail') or ''}")
    summary = snap.get("network_summary") or {}
    capinfo = snap.get("captive_info") or {}
    if summary.get("kind") == "need_login" or capinfo.get("needs_release") or (snap.get("captive") or {}).get("status") == "err":
        log("本次一键修复只处理网页登录，不会继续修 FastABC / VPN / Cursor。")
        return _repair_cafe_flow(cfg, log, snap)
    todo_keys = problems.actionable_keys(items)
    if not todo_keys:
        log("没有需要修复的项，已跳过。")
        snap["repair"] = {"skipped": True}
        return snap
    log("将按问题修复: " + "、".join(dict(problems.PROBLEMS).get(k, k) for k in todo_keys))
    execution_started = time.perf_counter()
    portscan.invalidate()

    if "ecnu_portal" in todo_keys:
        log("—— 执行华东师大校园网直连与登录修复 ——")
        abc_local.ensure_ecnu_bypass(log)
        run(["ipconfig", "/flushdns"], timeout=15)
        portal_url = "https://byyt.ecnu.edu.cn/home/"
        captive._open_url(portal_url, log)
        log(f"已打开华东师大百叶同心登录页：{portal_url}")

    abc = snap.get("abc") or {}
    proxy = snap.get("proxy") or {}
    antigravity = snap.get("antigravity") or {}
    cursor = snap.get("cursor") or {}
    ssh = snap.get("ssh") or {}
    codex = snap.get("codex") or {}
    y = snap.get("ydrive") or {}

    want_abc = "abc_gpt" in todo_keys
    want_lab_fix = any(k in todo_keys for k in ("cursor_ssh", "codex", "ydrive", "dorm_vpn"))

    if want_lab_fix and lab and ssh_configured(cfg) and cfg.get("cursor_ssh_enabled", True):
        log("—— 同步 Cursor SSH 绑定（热点 + 校园 VPN）——")
        cursor_ssh.apply_local_settings(cfg, log)
    elif not lab:
        log("未启用实验室服务，不改 Cursor / ~/.ssh")

    if want_abc and _broken(abc):
        log("—— 修复 FastABC ——")
        abc = abc_local.repair_abc(cfg, log)
    elif want_abc and _broken(proxy):
        log("—— FastABC 正常，只补本地 HTTP 代理 ——")
        abc = abc_local.repair_proxy_only(cfg, log)
    elif want_abc:
        log("FastABC / 本地代理正常，不改动当前代理")

    if want_abc:
        log("—— 同步本机 ChatGPT / 站点出口（不依赖服务器）——")
        client = abc_local.ensure_chatgpt_client(cfg, log)
        if client.get("status") == "ok":
            proxy = {"status": "ok", "detail": client.get("detail") or proxy.get("detail")}

    if "antigravity" in todo_keys:
        log("—— 修复 Antigravity 网络与 Google AI 连接 ——")
        antigravity = antigravity_diag.repair_antigravity(cfg, log)

    if "dorm_vpn" in todo_keys:
        log("—— 校园 VPN 与 ChatGPT 分流 ——")
        cisco.launch_cisco(log)
        abc_local.repair_abc(cfg, log)
        abc_local.ensure_chatgpt_client(cfg, log)

    if not lab or not want_lab_fix:
        if not lab:
            log("实验室项未启用，跳过 SSH / Cursor / Codex / Y 盘")
    elif ssh.get("status") == "err":
        if roles.need_campus_with_chatgpt(cfg) and (snap.get("campus") or {}).get("status") != "ok":
            log("SSH 不通。宿舍请先打开 aTrust 并登录；ChatGPT 仍走 FastABC。")
        else:
            log("SSH 不通，请检查当前网络、SSH 配置及服务器可达性；跳过 Codex / Y 盘")
        if _broken(cursor):
            log("SSH 不通，Cursor 远程无法修复")
    else:
        if _broken(cursor):
            log("—— 修复 Cursor 远程服务 ——")
            cursor = cursor_ssh.repair_cursor(cfg, log)
        else:
            log("Cursor 远程正常或未启用，跳过")
        if _broken(codex) and not codex.get("transport_only"):
            log("—— 修复 Codex 隧道 ——")
            code, _ = codex_wrap.run_codex("repair", cfg, log, timeout=180)
            codex = _codex_repair_result(code)
        elif (codex.get("transport_only")
              and ((codex.get("runtime") or {}).get("needs_restart"))):
            log("—— 刷新代理环境过期的 Codex 会话 ——")
            codex = codex_wrap.restart_stale_codex_sessions(cfg, log)
        else:
            log("Codex 隧道正常或未启用，跳过")
        if _broken(y):
            detail = str(y.get("detail") or "")
            if "SSHFS" in detail:
                log("Y 盘缺少 SSHFS-Win，无法自动安装。请先安装 WinFsp 和 SSHFS-Win")
            else:
                log("—— 修复 Y 盘挂载 ——")
                y = ydrive.mount(cfg, log)
        else:
            log("Y 盘正常或未启用，跳过")

    log("======== 修复结束，复查 ========")
    execution = time.perf_counter() - execution_started
    log(f"[耗时] 一键修复执行：{execution:.2f} 秒")
    final = snapshot(cfg, log)
    final["repair"] = {"abc": abc, "proxy": proxy, "antigravity": antigravity, "ssh": ssh, "cursor": cursor, "codex": codex, "ydrive": y}
    final["repair_timings"] = {"execution": execution, "verification": final["timings"]["total"]}
    return final


def _repair_lab_after_vpn(cfg: dict, log, snap: dict) -> dict:
    portscan.invalidate()
    cursor = snap.get("cursor") or {}
    ssh = snap.get("ssh") or {}
    codex = snap.get("codex") or {}
    y = snap.get("ydrive") or {}
    if ssh_configured(cfg) and cfg.get("cursor_ssh_enabled", True):
        cursor_ssh.apply_local_settings(cfg, log)
    if ssh.get("status") == "err":
        log("SSH 仍不通。请检查当前网络和服务器可达性后再修复。")
        return {"cursor": cursor, "ssh": ssh, "codex": codex, "ydrive": y}
    if _broken(cursor):
        log("—— 修复 Cursor 远程服务 ——")
        cursor = cursor_ssh.repair_cursor(cfg, log)
    if _broken(codex):
        log("—— 修复 Codex 隧道 ——")
        code, _ = codex_wrap.run_codex("repair", cfg, log, timeout=180)
        codex = _codex_repair_result(code)
    elif (codex.get("transport_only")
          and ((codex.get("runtime") or {}).get("needs_restart"))):
        log("—— 刷新代理环境过期的 Codex 会话 ——")
        codex = codex_wrap.restart_stale_codex_sessions(cfg, log)
    if _broken(y):
        detail = str(y.get("detail") or "")
        if "SSHFS" in detail:
            log("Y 盘缺少 SSHFS-Win，无法自动安装")
        else:
            y = ydrive.mount(cfg, log)
    return {"cursor": cursor, "ssh": ssh, "codex": codex, "ydrive": y}


def _release_portal(cfg: dict, log) -> float:
    started = time.perf_counter()
    timed_call("网页登录修复执行", log, captive.release_portal, cfg, log)
    return time.perf_counter() - started


def _repair_cafe_flow(cfg: dict, log, snap: dict) -> dict:
    """Guest Wi-Fi: only unblock the login page. Do not start ABC or VPN."""
    del snap
    log("本次只处理网页登录：清掉挡住登录页的旧代理 / FastABC / 校园 VPN")
    execution = _release_portal(cfg, log)
    log("请在弹出的网页完成验证。完成后点「我已完成登录，重新检查」，不要自动进入 FastABC 修复。")
    final = snapshot(cfg, log)
    final["repair"] = {"key": "cafe", "portal_only": True}
    final["repair_timings"] = {"execution": execution, "verification": final["timings"]["total"]}
    return final


def apply_user_portal(cfg: dict, url: str, log) -> dict:
    """User supplied the login URL. Always allowed — this is explicit evidence."""
    log("======== 用你提供的网址作线索，自动确认登录页并清理挡路配置 ========")
    started = time.perf_counter()
    timed_call("网页登录修复执行", log, captive.apply_user_portal_url, url, cfg, log)
    execution = time.perf_counter() - started
    log("请在打开的网页完成验证。完成后点「我已完成登录，重新检查」。")
    final = snapshot(cfg, log)
    final["repair"] = {"key": "cafe", "user_url": True}
    final["repair_timings"] = {"execution": execution, "verification": final["timings"]["total"]}
    return final


def _perform_single_repair(cfg: dict, key: str, log, snap: dict, lab: bool) -> None:
    portscan.invalidate()
    if lab and key in ("cursor_ssh", "cursor", "ssh", "codex", "ydrive") and ssh_configured(cfg):
        timed_call("同步 SSH 绑定", log, cisco.sync_lab_bind, cfg, log)

    if key in ("abc", "abc_gpt"):
        abc_local.repair_abc(cfg, log)
        abc_local.ensure_chatgpt_client(cfg, log)
    elif key in ("proxy", "chatgpt", "scholar", "baidu"):
        if _broken(snap.get("abc")):
            abc_local.repair_abc(cfg, log)
        else:
            abc_local.repair_proxy_only(cfg, log)
        abc_local.ensure_chatgpt_client(cfg, log)
    elif key in ("antigravity",):
        antigravity_diag.repair_antigravity(cfg, log)
    elif key in ("campus", "dorm_vpn"):
        log("宿舍/校外：校园网走 aTrust，ChatGPT 走 FastABC 代理模式（不要全局 TAP）")
        cisco.launch_cisco(log)
        abc_local.repair_abc(cfg, log)
        abc_local.ensure_chatgpt_client(cfg, log)
    elif key in ("ssh", "cursor", "cursor_ssh"):
        if roles.need_campus_with_chatgpt(cfg) and (snap.get("campus") or {}).get("status") != "ok":
            log("SSH 不通时请先打开校园 VPN。ChatGPT 仍走 FastABC。")
            cisco.launch_cisco(log)
        cursor_ssh.repair_cursor(cfg, log)
    elif key == "codex":
        if not ssh_configured(cfg) or not cfg.get("codex_enabled"):
            log("未启用 Codex 或未填写 SSH，跳过")
        elif ((snap.get("codex") or {}).get("transport_only")
              and ((snap.get("codex") or {}).get("runtime") or {}).get("needs_restart")):
            log("—— 只刷新代理环境已过期的 Codex 会话，不重建当前健康隧道 ——")
            result = codex_wrap.restart_stale_codex_sessions(cfg, log)
            if result.get("status") not in ("stopped", "no_changes"):
                log("Codex 会话刷新未完成：" + str(result.get("detail") or result.get("status") or "状态未知"))
        else:
            code, _ = codex_wrap.run_codex("repair", cfg, log, timeout=180)
            if code != 0:
                log("隧道未确认健康，本次没有停止任何 Codex 会话。")
    elif key == "ydrive":
        ydrive.mount(cfg, log)
    else:
        log(f"不知道如何修复 {key}")



def repair_one(cfg: dict, key: str, log, current_snap: dict | None = None) -> dict:
    started = time.perf_counter()
    result = timed_call("专项修复总计", log, _repair_one, cfg, key, log, current_snap=current_snap)
    result["operation_elapsed_seconds"] = time.perf_counter() - started
    if (result.get("repair") or {}).get("skipped"):
        result["repair_timings"] = {"execution": 0.0, "verification": 0.0}
    return result


def _repair_one(cfg: dict, key: str, log, current_snap: dict | None = None) -> dict:
    """Repair a single red/yellow card. Green/na items are left untouched."""
    names = dict(CARD_NAMES)
    names.update((k, t) for k, t, _ in SITE_PROBES)
    names.update(problems.PROBLEMS)
    title = names.get(key, key)
    log(f"======== 专项修复：{title} ========")
    if current_snap and current_snap.get("problems"):
        snap = deepcopy(current_snap)
    else:
        snap = snapshot(cfg, log)
    lab = bool(snap.get("lab"))
    portal_block = bool(
        (snap.get("captive_info") or {}).get("needs_release")
        or (snap.get("network_summary") or {}).get("kind") == "need_login"
        or (snap.get("captive") or {}).get("status") in BROKEN
    )

    if key == "ecnu_portal":
        return repair_ecnu_portal(cfg, log)

    if key in ("cafe", "captive"):
        summary = (snap.get("network_summary") or {})
        if summary.get("kind") == "unknown":
            log("证据不足，不能把当前网络当成访客登录并清理代理。请先重新检查。")
            snap["repair"] = {"skipped": True, "key": key}
            return snap
        execution = _release_portal(cfg, log)
        log("请在弹出的网页完成验证。完成后点「我已完成登录，重新检查」。")
        final = snapshot(cfg, log)
        final["repair"] = {"key": "cafe"}
        final["repair_timings"] = {"execution": execution, "verification": final["timings"]["total"]}
        return final
    if portal_block and key in ("abc_gpt", "dorm_vpn", "abc", "proxy", "antigravity", "chatgpt", "scholar", "baidu"):
        if (snap.get("captive_info") or {}).get("needs_release"):
            log("网页登录还没完成。本次只处理登录页，其它流程先不动。")
            execution = _release_portal(cfg, log)
            final = snapshot(cfg, log)
            final["repair"] = {"key": "cafe"}
            final["repair_timings"] = {"execution": execution, "verification": final["timings"]["total"]}
            return final
        log("请先在浏览器完成登录，再检查 FastABC。现在不会改代理。")
        snap["repair"] = {"skipped": True, "key": key}
        return snap

    if key in roles.SITE_CARDS:
        item = (snap.get("sites") or {}).get(key) or {}
    else:
        item = snap.get(key) or {}
        if key in ("abc_gpt", "dorm_vpn", "cursor_ssh", "antigravity"):
            item = {"status": "warn", "detail": ""}
    status = item.get("status") or "na"
    stale_codex_sessions = bool(
        key == "codex" and item.get("transport_only")
        and ((item.get("runtime") or {}).get("needs_restart"))
    )
    if status in ("ok", "na") and not stale_codex_sessions:
        log(f"{title} 当前是「{_mark(status)}」，不改配置")
        snap["repair"] = {"skipped": True, "key": key}
        return snap
    if key in roles.LAB_CARDS and not lab:
        log("未启用实验室服务，已跳过")
        snap["repair"] = {"skipped": True, "key": key}
        return snap

    cap_broken = _broken(snap.get("captive"))
    if key == "captive" or (cap_broken and key in ("abc", "proxy", "antigravity", "chatgpt", "scholar", "baidu")):
        execution = _release_portal(cfg, log)
        log("请先在浏览器完成验证码。完成前不会设置 FastABC 代理。")
        final = snapshot(cfg, log)
        final["repair"] = {"key": "captive"}
        final["repair_timings"] = {"execution": execution, "verification": final["timings"]["total"]}
        return final

    execution_started = time.perf_counter()
    timed_call(f"{title} 修复执行", log, _perform_single_repair, cfg, key, log, snap, lab)
    execution_seconds = time.perf_counter() - execution_started

    log(f"======== {title} 修复结束，复查 ========")
    final = recheck(cfg, log, key, snap)
    final["repair"] = {"key": key}
    final["repair_timings"] = {"execution": execution_seconds, "verification": final["timings"]["total"]}
    return final


def repair_cursor_only(cfg: dict, log) -> dict:
    log("======== 修复 Cursor 远程服务 ========")
    result = cursor_ssh.repair_cursor(cfg, log)
    log("======== Cursor 修复结束 ========")
    snap = snapshot(cfg, log)
    snap["repair"] = {"cursor": result}
    return snap


def stop_all(cfg: dict, log) -> None:
    log("停止 Codex 隧道监控…")
    if ssh_configured(cfg) and cfg.get("codex_enabled"):
        codex_wrap.run_codex("stop", cfg, log, timeout=40)
    abc_local._stop_forwarder()
    abc_local.clear_dead_proxy(log)
    log("已停止转发并清空代理。ABC 客户端保持运行。")
