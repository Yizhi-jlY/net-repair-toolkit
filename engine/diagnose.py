from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

from . import abc_local, captive, cisco, codex_wrap, cursor_ssh, problems, roles, ydrive
from . import ports as portscan
from .common import parse_optional_port, run, ssh_configured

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
    ("abc", "FastABC"),
    ("proxy", "本地代理"),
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


def _curl(url: str, timeout: int = 10, proxy: str | None = None) -> tuple[int | None, float | None, str]:
    cmd = [
        "curl.exe", "-sS", "-L", "--max-redirs", "4", "-A", UA,
        "-o", "NUL", "-w", "%{http_code} %{time_total}",
        "--connect-timeout", "8", "--max-time", str(timeout),
    ]
    if proxy:
        cmd += ["-x", proxy]
    else:
        cmd[1:1] = ["--noproxy", "*"]
    cmd.append(url)
    r = run(cmd, timeout=timeout + 5)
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


def _probe_site(urls: tuple[str, ...], proxy: str | None, key: str = "") -> dict:
    last = {"code": None, "sec": None, "err": "fail", "url": urls[0]}
    for url in urls:
        code, sec, err = _curl(url, timeout=12, proxy=proxy)
        last = {"code": code, "sec": sec, "err": err, "url": url}
        if _site_status(code, err, key) in ("ok", "warn"):
            return last
    return last


def probe_sites(proxy: str | None, log) -> dict:
    results = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {
            pool.submit(_probe_site, urls, proxy, key): (key, title)
            for key, title, urls in SITE_PROBES
        }
        for fut in futures:
            key, title = futures[fut]
            raw = fut.result()
            status = _site_status(raw.get("code"), raw.get("err") or "", key)
            sec = raw.get("sec")
            code = raw.get("code")
            if status == "ok" and key == "chatgpt" and code not in (None,) and not (200 <= int(code) < 400):
                detail = f"已到达（{code}，桌面版走系统代理）"
            elif status == "ok":
                detail = f"{code} · {sec:.2f}s" if sec is not None else str(code)
            elif status == "warn":
                detail = f"已连上但返回 {code}"
            else:
                host = urlparse(str(raw.get("url") or "")).hostname or title
                detail = f"无法连接 {host}"
            item = {"status": status, "detail": detail, **raw, "title": title}
            results[key] = item
            extra = f" {raw.get('err')}" if status == "err" and raw.get("err") else ""
            log(f"探测{title} {raw.get('url')} → {detail}{extra}")
    failed = [results[k]["title"] for k, _, _ in SITE_PROBES if results.get(k, {}).get("status") == "err"]
    if results.get("baidu", {}).get("status") == "ok" and {"ChatGPT", "谷歌学术"} & set(failed):
        log("百度正常，但 ChatGPT/谷歌学术不通：多半是节点质量，请在 ABC 换节点后再诊断")
    return results


def _empty_sites(reason: str) -> dict:
    return {
        key: {"status": "na", "title": title, "detail": reason, "code": None, "sec": None, "err": "", "url": ""}
        for key, title, _ in SITE_PROBES
    }


def _attach_view(cfg: dict, out: dict, cap: dict) -> dict:
    summary = captive.summarize(cap)
    out["network_summary"] = summary
    out["captive_info"] = cap
    out["profile"] = roles.resolve_profile(cfg)
    out["profile_label"] = roles.scope_label(cfg)
    out["problems"] = problems.from_snapshot(cfg, out)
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
        "campus": dict(skip),
        "ssh": dict(skip),
        "cursor": dict(skip),
        "codex": dict(skip),
        "ydrive": dict(skip),
        "captive": cap_card,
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


def lightweight_check(cfg: dict, log) -> dict:
    """Startup / homepage: read-only network summary. Does not write SSH bind or start ABC."""
    log("基础网络检查（只读，不改系统配置）")
    cap = captive.diagnose(log, cfg=cfg)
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
    return _attach_view(cfg, out, cap)



def snapshot(cfg: dict, log) -> dict:
    profile = roles.resolve_profile(cfg)
    cap = captive.diagnose(log, cfg=cfg)
    lab = roles.lab_needed(cfg) and not cap.get("needs_release")
    label = roles.scope_label(cfg)
    if cap.get("needs_release") or cap.get("awaiting_user_login"):
        log(f"{label} · 当前需要先完成网页登录 — 只处理登录页，不改 SSH / FastABC")
        return _snapshot_portal(cfg, log, cap, label, profile)
    log(f"{label}（完整检查，只读；端口自适应扫描）")
    tap = abc_local.tap_up()
    campus_info = cisco.cisco_status()
    if lab:
        campus = {"status": campus_info.get("status") or "na", "detail": campus_info.get("detail") or ""}
        log("校园 VPN: " + campus["detail"])
    else:
        campus = {"status": "na", "detail": "未启用校园 VPN 检查"}
        log("未启用实验室校园 VPN 检查，跳过 AnyConnect / SSH 绑定")
    if lab and ssh_configured(cfg):
        need, bind_now = cisco.bind_needs_repair(cfg)
        if need:
            log(f"SSH 绑定可能需要在修复远程连接时更新（当前 {bind_now}）。检查本身不改配置。")
    elif not lab:
        pass
    else:
        log("未填写 SSH，跳过实验室连接检查")
    found = portscan.discover()
    log("自适应端口: " + portscan.summarize(found))
    socks = found.best_socks
    http = found.best_http
    abc_exe = abc_local.find_abc_exe(cfg.get("abc_exe") or "")
    running = abc_local.abc_running()

    if not abc_exe:
        abc = {"status": "na", "detail": "未安装 FastABC"}
    elif campus_info.get("up") and tap and not socks:
        abc = {"status": "warn", "detail": "AnyConnect+ABC 全局 TAP 冲突，请改 ABC 为代理/规则模式"}
    elif campus_info.get("up") and socks:
        abc = {"status": "ok", "detail": f"宿舍分流：校园走 AnyConnect，ChatGPT 走 SOCKS {socks}"}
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
        if socks:
            abc = {
                "status": "warn",
                "detail": f"仍开着全局 TAP。请改成规则/代理模式，只用 SOCKS {socks}，才能同时开校园 VPN",
            }
        else:
            abc = {
                "status": "warn",
                "detail": "请把 FastABC 改成规则/代理模式（不要全局 TAP），以便同时开校园 VPN",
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

    skip_lab = {"status": "na", "detail": "未启用实验室服务（不影响 FastABC / ChatGPT）"}
    if not lab:
        ssh = dict(skip_lab)
        cursor = dict(skip_lab)
        codex = dict(skip_lab)
        y = dict(skip_lab)
    else:
        ssh = codex_wrap.diagnose_ssh(cfg, log) if ssh_configured(cfg) else {
            "status": "na",
            "detail": "未填写 SSH（选填，不影响 ABC）",
        }
        cursor = cursor_ssh.diagnose_cursor(cfg, log)
        if not cfg.get("codex_enabled") or not ssh_configured(cfg):
            codex = {"status": "na", "detail": "未启用 Codex 隧道"}
        elif ssh["status"] != "ok":
            codex = {"status": "err", "detail": "SSH 不通，隧道无法建立"}
        else:
            port = parse_optional_port(cfg.get("codex_remote_port")) or int(cfg.get("codex_discovered_port") or 0)
            st = codex_wrap.local_codex_status_file(cfg, port or None)
            if st and st.is_file():
                try:
                    import json
                    data = json.loads(st.read_text(encoding="utf-8"))
                    raw = str(data.get("status") or "").lower()
                    used = port or st.parent.name.rsplit("-", 1)[-1]
                    err = str(data.get("error") or "").strip()
                    ssh_err = ""
                    err_path = st.parent / "ssh-error.log"
                    if err_path.is_file():
                        try:
                            lines = err_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
                            ssh_err = lines[-1] if lines else ""
                        except OSError:
                            ssh_err = ""
                    if raw in ("healthy", "ok"):
                        codex = {"status": "ok", "detail": f"端口 {used} 已连通"}
                    elif raw == "degraded":
                        codex = {"status": "warn", "detail": f"端口 {used} 部分探测失败"}
                    elif raw == "starting":
                        codex = {"status": "warn", "detail": f"端口 {used} 正在建立"}
                    elif raw in ("error", "failed"):
                        text = ssh_err or err or "隧道失败"
                        lower = text.lower()
                        if "forwarding failed" in lower or "listen port" in lower or "port conflict" in lower:
                            text = f"远端 {used} 已被占用，将换空闲端口重建"
                        elif "no usable local proxy" in lower:
                            text = "本机代理不可用，隧道无法建立"
                        codex = {"status": "err", "detail": text[:90]}
                    elif raw == "stopped":
                        codex = {"status": "off", "detail": "监控已停止"}
                    else:
                        codex = {"status": "warn", "detail": f"端口 {used}  {raw}"}
                except Exception:
                    codex = {"status": "warn", "detail": "有状态文件但无法读取"}
            else:
                codex = {"status": "off", "detail": "尚未建立隧道（端口将自适应查找）"}
        if not cfg.get("ydrive_enabled"):
            y = {"status": "na", "detail": "未启用 Y 盘"}
        elif not ssh_configured(cfg):
            y = {"status": "na", "detail": "Y 盘需要 SSH"}
        elif not ydrive.sshfs_installed():
            y = {"status": "err", "detail": "未安装 SSHFS-Win"}
        else:
            y = ydrive.drive_status(str(cfg.get("ydrive_letter") or "Y"))

    via = None
    if cap.get("needs_release"):
        log("跳过百度/ChatGPT 探测：请先完成网页登录")
        sites = {
            key: {"status": "na", "title": title, "detail": "请先完成网页登录", "code": None, "sec": None, "err": "", "url": ""}
            for key, title, _ in SITE_PROBES
        }
    else:
        if campus_info.get("up") and http:
            via = f"http://127.0.0.1:{http}"
        elif campus_info.get("up") and socks:
            via = f"socks5h://127.0.0.1:{socks}"
        elif not tap and http:
            via = f"http://127.0.0.1:{http}"
        elif not tap and socks:
            via = f"socks5h://127.0.0.1:{socks}"
        if via:
            log(f"站点探测走 {via}" + ("（AnyConnect 在线，ChatGPT 不走校园 VPN）" if campus_info.get("up") else ""))
        else:
            log("站点探测直连（TAP 或无代理）")
        sites = probe_sites(via, log)

    result = {
        "abc": abc,
        "proxy": proxy,
        "campus": campus,
        "ssh": ssh,
        "cursor": cursor,
        "codex": codex,
        "ydrive": y,
        "captive": {
            "status": cap.get("status") or "na",
            "detail": cap.get("detail") or "",
        },
        "tap": tap,
        "socks": socks,
        "http": http,
        "sites": sites,
        "probes": {k: {"code": v.get("code"), "sec": v.get("sec"), "err": v.get("err")} for k, v in sites.items()},
        "profile": profile,
        "lab": lab,
        "profile_label": label,
        "captive_info": cap,
        "steps": [],
        "flow": "",
        "light": False,
    }
    return _attach_view(cfg, result, cap)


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


def repair_all(cfg: dict, log) -> dict:
    log("======== 先检查当前需要处理的问题 ========")
    snap = snapshot(cfg, log)
    lab = bool(snap.get("lab"))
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

    abc = snap.get("abc") or {}
    proxy = snap.get("proxy") or {}
    cursor = snap.get("cursor") or {}
    ssh = snap.get("ssh") or {}
    codex = snap.get("codex") or {}
    y = snap.get("ydrive") or {}

    want_abc = "abc_gpt" in todo_keys
    want_lab_fix = any(k in todo_keys for k in ("cursor_ssh", "codex", "ydrive", "dorm_vpn"))

    if want_lab_fix and lab and ssh_configured(cfg) and cfg.get("cursor_ssh_enabled", True):
        log("—— 同步 Cursor SSH 绑定（热点 + AnyConnect）——")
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

    if "dorm_vpn" in todo_keys:
        log("—— 校园 VPN 与 ChatGPT 分流 ——")
        cisco.launch_cisco(log)
        abc_local.repair_abc(cfg, log)
        abc_local.ensure_chatgpt_client(cfg, log)

    if not lab or not want_lab_fix:
        if not lab:
            log("实验室项未启用，跳过 SSH / Cursor / Codex / Y 盘")
    elif ssh.get("status") == "err":
        if (snap.get("campus") or {}).get("status") != "ok":
            log("SSH 不通。宿舍请先打开 Cisco Secure Client；ChatGPT 仍走 FastABC。")
        else:
            log("SSH 不通，跳过 Codex / Y 盘")
        if _broken(cursor):
            log("SSH 不通，Cursor 远程无法修复")
    else:
        if _broken(cursor):
            log("—— 修复 Cursor 远程服务 ——")
            cursor = cursor_ssh.repair_cursor(cfg, log)
        else:
            log("Cursor 远程正常或未启用，跳过")
        if _broken(codex):
            log("—— 修复 Codex 隧道 ——")
            code, _ = codex_wrap.run_codex("repair", cfg, log, timeout=180)
            codex = {"status": "ok" if code in (0, 2) else "err", "detail": f"exit {code}"}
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
    final = snapshot(cfg, log)
    final["repair"] = {"abc": abc, "ssh": ssh, "cursor": cursor, "codex": codex, "ydrive": y}
    return final


def _repair_lab_after_vpn(cfg: dict, log, snap: dict) -> dict:
    cursor = snap.get("cursor") or {}
    ssh = snap.get("ssh") or {}
    codex = snap.get("codex") or {}
    y = snap.get("ydrive") or {}
    if ssh_configured(cfg) and cfg.get("cursor_ssh_enabled", True):
        cursor_ssh.apply_local_settings(cfg, log)
    if ssh.get("status") == "err":
        log("SSH 仍不通。校园 VPN 连上后可再点修复。ChatGPT 不受影响。")
        return {"cursor": cursor, "ssh": ssh, "codex": codex, "ydrive": y}
    if _broken(cursor):
        log("—— 修复 Cursor 远程服务 ——")
        cursor = cursor_ssh.repair_cursor(cfg, log)
    if _broken(codex):
        log("—— 修复 Codex 隧道 ——")
        code, _ = codex_wrap.run_codex("repair", cfg, log, timeout=180)
        codex = {"status": "ok" if code in (0, 2) else "err", "detail": f"exit {code}"}
    if _broken(y):
        detail = str(y.get("detail") or "")
        if "SSHFS" in detail:
            log("Y 盘缺少 SSHFS-Win，无法自动安装")
        else:
            y = ydrive.mount(cfg, log)
    return {"cursor": cursor, "ssh": ssh, "codex": codex, "ydrive": y}


def _repair_cafe_flow(cfg: dict, log, snap: dict) -> dict:
    """Guest Wi-Fi: only unblock the login page. Do not start ABC or VPN."""
    del snap
    log("本次只处理网页登录：清掉挡住登录页的旧代理 / FastABC / 校园 VPN")
    captive.release_portal(cfg, log)
    log("请在弹出的网页完成验证。完成后点「我已完成登录，重新检查」，不要自动进入 FastABC 修复。")
    final = snapshot(cfg, log)
    final["repair"] = {"key": "cafe", "portal_only": True}
    return final


def apply_user_portal(cfg: dict, url: str, log) -> dict:
    """User supplied the login URL. Always allowed — this is explicit evidence."""
    log("======== 用你提供的网址作线索，自动确认登录页并清理挡路配置 ========")
    captive.apply_user_portal_url(url, cfg, log)
    log("请在打开的网页完成验证。完成后点「我已完成登录，重新检查」。")
    final = snapshot(cfg, log)
    final["repair"] = {"key": "cafe", "user_url": True}
    return final


def repair_one(cfg: dict, key: str, log) -> dict:
    """Repair a single red/yellow card. Green/na items are left untouched."""
    names = dict(CARD_NAMES)
    names.update((k, t) for k, t, _ in SITE_PROBES)
    names.update(problems.PROBLEMS)
    title = names.get(key, key)
    log(f"======== 专项修复：{title} ========")
    snap = snapshot(cfg, log)
    lab = bool(snap.get("lab"))
    portal_block = bool(
        (snap.get("captive_info") or {}).get("needs_release")
        or (snap.get("network_summary") or {}).get("kind") == "need_login"
        or (snap.get("captive") or {}).get("status") in BROKEN
    )

    if key in ("cafe", "captive"):
        summary = (snap.get("network_summary") or {})
        if summary.get("kind") == "unknown":
            log("证据不足，不能把当前网络当成访客登录并清理代理。请先重新检查。")
            snap["repair"] = {"skipped": True, "key": key}
            return snap
        captive.release_portal(cfg, log)
        log("请在弹出的网页完成验证。完成后点「我已完成登录，重新检查」。")
        final = snapshot(cfg, log)
        final["repair"] = {"key": "cafe"}
        return final
    if portal_block and key in ("abc_gpt", "dorm_vpn", "abc", "proxy", "chatgpt", "scholar", "baidu"):
        if (snap.get("captive_info") or {}).get("needs_release"):
            log("网页登录还没完成。本次只处理登录页，其它流程先不动。")
            captive.release_portal(cfg, log)
            final = snapshot(cfg, log)
            final["repair"] = {"key": "cafe"}
            return final
        log("请先在浏览器完成登录，再检查 FastABC。现在不会改代理。")
        snap["repair"] = {"skipped": True, "key": key}
        return snap

    if key in roles.SITE_CARDS:
        item = (snap.get("sites") or {}).get(key) or {}
    else:
        item = snap.get(key) or {}
        if key in ("abc_gpt", "dorm_vpn", "cursor_ssh"):
            item = {"status": "warn", "detail": ""}
    status = item.get("status") or "na"
    if status in ("ok", "na"):
        log(f"{title} 当前是「{_mark(status)}」，不改配置")
        snap["repair"] = {"skipped": True, "key": key}
        return snap
    if key in roles.LAB_CARDS and not lab:
        log("未启用实验室服务，已跳过")
        snap["repair"] = {"skipped": True, "key": key}
        return snap

    cap_broken = _broken(snap.get("captive"))
    if key == "captive" or (cap_broken and key in ("abc", "proxy", "chatgpt", "scholar", "baidu")):
        captive.release_portal(cfg, log)
        log("请先在浏览器完成验证码。完成前不会设置 FastABC 代理。")
        final = snapshot(cfg, log)
        final["repair"] = {"key": "captive"}
        return final

    if lab and key in ("cursor_ssh", "cursor", "ssh", "codex", "ydrive") and ssh_configured(cfg):
        cisco.sync_lab_bind(cfg, log)

    if key in ("abc", "abc_gpt"):
        abc_local.repair_abc(cfg, log)
        abc_local.ensure_chatgpt_client(cfg, log)
    elif key in ("proxy", "chatgpt", "scholar", "baidu"):
        if _broken(snap.get("abc")):
            abc_local.repair_abc(cfg, log)
        else:
            abc_local.repair_proxy_only(cfg, log)
        abc_local.ensure_chatgpt_client(cfg, log)
    elif key in ("campus", "dorm_vpn"):
        log("宿舍/校外：校园网走 Cisco，ChatGPT 走 FastABC 代理模式（不要全局 TAP）")
        cisco.launch_cisco(log)
        abc_local.repair_abc(cfg, log)
        abc_local.ensure_chatgpt_client(cfg, log)
    elif key in ("ssh", "cursor", "cursor_ssh"):
        if (snap.get("campus") or {}).get("status") != "ok":
            log("SSH 不通时请先打开校园 VPN。ChatGPT 仍走 FastABC。")
            cisco.launch_cisco(log)
        cursor_ssh.repair_cursor(cfg, log)
    elif key == "codex":
        if not ssh_configured(cfg) or not cfg.get("codex_enabled"):
            log("未启用 Codex 或未填写 SSH，跳过")
        else:
            codex_wrap.run_codex("repair", cfg, log, timeout=180)
    elif key == "ydrive":
        ydrive.mount(cfg, log)
    else:
        log(f"不知道如何修复 {key}")

    log(f"======== {title} 修复结束，复查 ========")
    final = snapshot(cfg, log)
    final["repair"] = {"key": key}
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
