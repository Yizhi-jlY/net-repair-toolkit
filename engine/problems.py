"""User-facing problems, not technical subsystem cards."""
from __future__ import annotations

from . import roles
from .common import ssh_configured

BROKEN = {"err", "off", "warn"}
ACTION_STATUSES = {"need_action", "check_suggested", "awaiting_user", "blocked", "unchecked"}

PROBLEMS = (
    ("cafe", "访客 Wi-Fi 登录"),
    ("ecnu_portal", "校园网登录与直连"),
    ("abc_gpt", "ChatGPT 代理"),
    ("antigravity", "Antigravity 代理"),
    ("dorm_vpn", "校园 VPN 与代理"),
    ("cursor_ssh", "SSH 与 Cursor 连接"),
    ("codex", "Codex 隧道"),
    ("ydrive", "Y 盘挂载"),
)
LABELS = dict(PROBLEMS)

PLANS = {
    "cafe": {
        "button": "修复",
        "confirm": True,
        "requires_admin": True,
        "effects": [
            "临时关闭系统代理 / WinHTTP",
            "退出 FastABC",
            "若 aTrust 还连着，需要你在客户端里手动断开（软件不代填 VPN 账号）",
            "可能弹出管理员权限窗口",
            "按当前 Wi-Fi 自动找到登录页并打开（各家地址不同，不写死）",
            "找不到时你可粘贴浏览器里看到的网址作线索；软件会去掉多余参数，并自行判断真正的登录页",
            "你仍需在浏览器里完成验证",
        ],
    },
    "ecnu_portal": {
        "button": "修复",
        "confirm": False,
        "requires_admin": False,
        "effects": [
            "将 *.ecnu.edu.cn 与 202.120.* 添加至系统代理与 WinHTTP 绕过名单",
            "刷新系统 DNS 缓存",
            "在浏览器中自动打开华东师大官方登录页（https://byyt.ecnu.edu.cn/home/）",
        ],
    },
    "abc_gpt": {
        "button": "修复",
        "confirm": True,
        "requires_admin": True,
        "effects": [
            "检查并启动 FastABC",
            "按当前网络调整本机代理",
            "可能请求管理员权限，以便 ChatGPT 桌面版走系统代理",
        ],
    },
    "antigravity": {
        "button": "修复",
        "confirm": True,
        "requires_admin": True,
        "effects": [
            "检查并启动 FastABC",
            "配置 Antigravity / 命令行所需的 HTTP_PROXY 与 HTTPS_PROXY 环境变量",
            "同步系统代理，确保 Google AI 端点可达",
            "测试与 Google 官方 AI 服务 (generativelanguage.googleapis.com) 连通性",
        ],
    },
    "dorm_vpn": {
        "button": "修复",
        "confirm": True,
        "requires_admin": True,
        "effects": [
            "检查 aTrust 是否已登录（账号密码需你自己登录）",
            "检查 aTrust 网卡是否拿到校园地址",
            "把 FastABC 保持在代理模式，避免和校园 VPN 抢路由",
            "可能调整本机代理",
        ],
    },
    "cursor_ssh": {
        "button": "修复",
        "confirm": True,
        "requires_admin": False,
        "effects": [
            "可能写入 SSH BindAddress 和 Cursor 远程配置",
            "不会改动你的 SSH 私钥",
        ],
    },
    "codex": {
        "button": "修复",
        "confirm": True,
        "requires_admin": False,
        "effects": [
            "在本机建立到实验室服务器的 Codex 隧道",
            "会先断开旧隧道再重建，约几秒",
            "如发现当前 SSH 用户的 Codex 进程仍使用旧代理，只停止这些过期会话以便重新启动",
            "过期会话中的任务会中断；不会停止其他用户、SSH、代理隧道或 VS Code Server",
            "提示：首次使用需在服务器终端运行 codex login --device-auth",
        ],
    },
    "ydrive": {
        "button": "修复",
        "confirm": True,
        "requires_admin": False,
        "effects": [
            "尝试挂载 Y 盘",
            "需要本机已安装 SSHFS-Win",
        ],
    },
}


def _worst(*items: dict | None) -> dict:
    order = {"err": 4, "off": 4, "warn": 3, "ok": 1, "na": 0}
    best = {"status": "na", "detail": ""}
    score = -1
    for item in items:
        item = item or {}
        st = item.get("status") or "na"
        if st == "na":
            continue
        n = order.get(st, 0)
        if n > score:
            score = n
            best = {"status": st, "detail": item.get("detail") or ""}
    return best


def _plan(key: str) -> dict:
    return dict(PLANS.get(key) or {})


def _item(
    key: str,
    *,
    status: str,
    user_status: str,
    reason_short: str,
    detail: str = "",
    evidence: list[str] | None = None,
    next_action: str = "",
    blocked_by: str = "",
    visible: bool = True,
    applicability: str = "on",
    actionable: bool | None = None,
    extra_button: str = "",
) -> dict:
    plan = _plan(key)
    if actionable is None:
        actionable = user_status in ("need_action", "check_suggested") and not blocked_by
    return {
        "key": key,
        "label": LABELS.get(key, key),
        "title": LABELS.get(key, key),
        "status": status,
        "user_status": user_status,
        "applicability": applicability,
        "reason_short": reason_short,
        "detail": detail or reason_short,
        "evidence": evidence or [],
        "blocked_by": blocked_by,
        "next_action": next_action,
        "repair_plan": plan.get("effects") or [],
        "requires_admin": bool(plan.get("requires_admin")),
        "confirm": bool(plan.get("confirm")),
        "button": plan.get("button") or "修复",
        "extra_button": extra_button,
        "actionable": bool(actionable),
        "visible": bool(visible),
    }


def from_snapshot(cfg: dict, snap: dict) -> list[dict]:
    cap = snap.get("captive") or {}
    info = snap.get("captive_info") or {}
    summary = snap.get("network_summary") or {}
    sites = snap.get("sites") or {}
    scope = roles.effective_scope(cfg)
    light = bool(snap.get("light"))
    kind = summary.get("kind") or ""
    portal_block = bool(
        info.get("needs_release")
        or info.get("awaiting_user_login")
        or kind == "need_login"
        or cap.get("status") in BROKEN
    )
    awaiting = bool(info.get("awaiting_user_login") or summary.get("awaiting_user_login"))
    ssh_on = ssh_configured(cfg) or roles.explicit_ssh(cfg)
    wifi = bool(scope.get("wifi_only"))
    lab = bool(snap.get("lab")) and scope["lab_services"] and not portal_block

    evidence_net = list(summary.get("evidence") or [])
    if info.get("detail") and info.get("detail") not in evidence_net:
        evidence_net.append(str(info.get("detail")))

    if kind == "offline":
        cafe = _item(
            "cafe",
            status="na",
            user_status="unused",
            applicability="off",
            reason_short="当前没有可用网络，先连接 Wi-Fi 或网线。",
            evidence=evidence_net,
            next_action="连上网络后再检查。",
            visible=False,
            actionable=False,
        )
    elif kind == "unknown":
        cafe = _item(
            "cafe",
            status="warn",
            user_status="check_suggested",
            reason_short="暂时无法判断是否需要网页登录，不会自动清理代理。",
            evidence=evidence_net,
            next_action="可重新检查；或把浏览器里弹出的网址填进「手动填写登录网址」当作线索，软件会自己判断真正的登录页并清掉挡路配置。",
            actionable=False,
            extra_button="手动填写登录网址",
        )
    elif portal_block or awaiting:
        portal_url = str(info.get("portal_url") or "")
        page_ok = bool(info.get("login_page_ok"))
        if awaiting and page_ok and portal_url:
            reason = f"登录页已能打开：{portal_url}。请在这一页完成验证。"
        elif awaiting and not info.get("needs_release"):
            reason = "已清理挡登录页的配置，请在浏览器完成验证。"
        else:
            reason = cap.get("detail") or "当前需要完成网页登录。"
        cafe = _item(
            "cafe",
            status="err" if not awaiting else "warn",
            user_status="awaiting_user" if awaiting and not info.get("needs_release") else "need_action",
            reason_short=reason,
            evidence=evidence_net,
            next_action=(
                "在弹出的登录页完成验证后，点「我已完成登录，重新检查」。页面不对时再粘贴浏览器地址栏当线索。"
                if awaiting
                else "点「处理网页登录」：软件会自行清掉挡路的加速器/代理，并打开当前 Wi-Fi 给出的登录页。不必先手填网址。"
            ),
            actionable=bool(info.get("needs_release") or cap.get("status") in BROKEN) and not (awaiting and page_ok),
            extra_button="手动填写登录网址",
        )
        if awaiting and not cafe["actionable"]:
            cafe["user_status"] = "awaiting_user"
    else:
        cafe = _item(
            "cafe",
            status=cap.get("status") or "ok",
            user_status="ok" if (cap.get("status") in ("ok", "na") or kind == "online") else "need_action",
            reason_short=cap.get("detail") or "当前网络不需要网页登录。",
            evidence=evidence_net,
            next_action="无需操作" if kind == "online" else "",
            actionable=cap.get("status") in BROKEN,
        )
        if cafe["user_status"] == "ok":
            cafe["actionable"] = False
    if wifi and kind == "online":
        cafe["reason_short"] = f"{summary.get('ssid') or '电脑 Wi-Fi'} 已连接，能打开外网网页。"
        cafe["next_action"] = "无需操作"

    ecnu_snap = snap.get("ecnu_portal") or {}
    ecnu_st = ecnu_snap.get("status") or "na"
    ecnu_evidence = list(ecnu_snap.get("evidence") or [])
    if wifi:
        ecnu_portal = _item(
            "ecnu_portal", status="na", user_status="unused",
            applicability="off",
            reason_short="Wi-Fi 直连模式不检查校园网登录。",
            visible=False, actionable=False,
        )
    elif ecnu_st in BROKEN:
        ecnu_portal = _item(
            "ecnu_portal",
            status=ecnu_st,
            user_status="need_action",
            reason_short=ecnu_snap.get("detail") or "华东师大校园网官网登录页无法连接。",
            evidence=ecnu_evidence,
            next_action="点击「修复直连并打开登录页」：将校内域名加入代理绕过名单、刷新 DNS 并打开官方登录页。",
            actionable=True,
            visible=True,
        )
    elif ecnu_st == "ok":
        ecnu_portal = _item(
            "ecnu_portal",
            status="ok",
            user_status="ok",
            reason_short=ecnu_snap.get("detail") or "华东师大校园网直连与登录页正常。",
            evidence=ecnu_evidence,
            next_action="无需操作",
            actionable=False,
            visible=True,
        )
    else:
        ecnu_portal = _item(
            "ecnu_portal",
            status="na",
            user_status="unused",
            applicability="off",
            reason_short="当前不在华东师大校园网环境。",
            visible=False,
            actionable=False,
        )

    if wifi:
        abc_gpt = _item(
            "abc_gpt",
            status="na",
            user_status="unused",
            applicability="off",
            reason_short="Wi-Fi 直连模式不检查 FastABC 与 ChatGPT。",
            visible=False,
            actionable=False,
        )
    elif portal_block:
        abc_gpt = _item(
            "abc_gpt",
            status="na",
            user_status="blocked",
            applicability="blocked",
            reason_short="等待网页登录完成，暂不检查 FastABC 与 ChatGPT。",
            next_action="请先完成网页登录。",
            blocked_by="cafe",
            actionable=False,
        )
    elif light:
        abc_gpt = _item(
            "abc_gpt",
            status="na",
            user_status="unchecked",
            applicability="pending",
            reason_short="检查 FastABC 是否在运行，以及能否连上 ChatGPT。",
            next_action="点击「检查 FastABC 与 ChatGPT」。",
            actionable=False,
        )
    else:
        merged = _worst(
            snap.get("abc"), snap.get("proxy"), sites.get("chatgpt"),
        )
        st = merged.get("status") or "na"
        evidence = []
        for key, title in (("abc", "FastABC"), ("proxy", "本机代理")):
            item = snap.get(key) or {}
            if item.get("detail"):
                evidence.append(f"{title}：{item.get('detail')}")
        for key, title in (("chatgpt", "ChatGPT"), ("baidu", "百度"), ("scholar", "谷歌学术")):
            item = sites.get(key) or {}
            if item.get("detail") and (st != "ok" or (item.get("status") or "") != "err"):
                evidence.append(f"{title}：{item.get('detail')}")
        if st in ("ok",):
            abc_gpt = _item(
                "abc_gpt", status="ok", user_status="ok",
                reason_short=merged.get("detail") or "FastABC 与 ChatGPT 连接正常。",
                evidence=evidence, next_action="无需操作", actionable=False,
            )
        elif st == "off":
            abc_gpt = _item(
                "abc_gpt", status="off", user_status="check_suggested",
                reason_short=merged.get("detail") or "FastABC 当前没有运行。",
                evidence=evidence, next_action="可启动 FastABC 并同步 ChatGPT 代理。",
            )
        elif st in BROKEN:
            abc_gpt = _item(
                "abc_gpt", status=st, user_status="need_action",
                reason_short=merged.get("detail") or "检测到代理连接异常。",
                evidence=evidence, next_action="检查 FastABC，并按当前网络调整代理。",
            )
        else:
            abc_gpt = _item(
                "abc_gpt", status="na", user_status="unchecked",
                reason_short="尚未得到 FastABC / ChatGPT 的明确结果。",
                evidence=evidence, next_action="请重新检查。", actionable=False,
            )

    ag_snap = snap.get("antigravity") or {}
    ag_st = ag_snap.get("status") or "na"
    ag_installed = bool(ag_snap.get("installed"))

    if wifi:
        antigravity = _item(
            "antigravity",
            status="na",
            user_status="unused",
            applicability="off",
            reason_short="Wi-Fi 直连模式不检查 Antigravity。",
            visible=False,
            actionable=False,
        )
    elif portal_block:
        antigravity = _item(
            "antigravity",
            status="na",
            user_status="blocked",
            applicability="blocked",
            reason_short="等待网页登录完成，暂不检查 Antigravity。",
            next_action="请先完成网页登录。",
            blocked_by="cafe",
            actionable=False,
        )
    elif light:
        antigravity = _item(
            "antigravity",
            status="na",
            user_status="unchecked",
            applicability="pending",
            reason_short="检查 Antigravity 与 Google AI 端点是否可连。",
            next_action="点击「重新检查」。",
            actionable=False,
        )
    elif not ag_installed:
        antigravity = _item(
            "antigravity",
            status="na",
            user_status="unused",
            applicability="off",
            reason_short="本机未安装 Antigravity，已跳过。",
            visible=False,
            actionable=False,
        )
    elif ag_st == "na":
        antigravity = _item(
            "antigravity",
            status="na",
            user_status="unchecked",
            applicability="pending",
            reason_short="本次没有检查 Antigravity。",
            next_action="点击「重新检查」。",
            actionable=False,
        )
    elif ag_st == "ok":
        antigravity = _item(
            "antigravity",
            status="ok",
            user_status="ok",
            reason_short=ag_snap.get("detail") or "Google AI 核心端点已连通。",
            evidence=[ag_snap.get("detail") or ""],
            next_action="无需操作",
            actionable=False,
        )
    elif ag_st == "off":
        antigravity = _item(
            "antigravity",
            status="off",
            user_status="check_suggested",
            reason_short=ag_snap.get("detail") or "FastABC 当前未运行，Antigravity 无法联网。",
            evidence=[ag_snap.get("detail") or ""],
            next_action="启动 FastABC 并同步 Antigravity 代理环境。",
            actionable=True,
        )
    elif ag_st in BROKEN:
        antigravity = _item(
            "antigravity",
            status=ag_st,
            user_status="need_action",
            reason_short=ag_snap.get("detail") or "Antigravity 网络代理异常。",
            evidence=[ag_snap.get("detail") or ""],
            next_action="修复并同步本地代理环境变量，确保 Google AI 端点可达。",
            actionable=True,
        )
    else:
        antigravity = _item(
            "antigravity",
            status="na",
            user_status="unused",
            applicability="off",
            reason_short="未启用 Antigravity 检查。",
            visible=False,
            actionable=False,
        )

    campus = snap.get("campus") or {}
    abc = snap.get("abc") or {}
    split_needed = scope["need_campus_with_chatgpt"]
    if wifi or not scope["lab_services"] or not split_needed:
        dorm = _item(
            "dorm_vpn", status="na", user_status="unused",
            applicability="off",
            reason_short=("Wi-Fi 直连模式不检查校园 VPN。" if wifi
                          else "未在设置中勾选，已跳过；可在设置中开启。"),
            visible=False, actionable=False,
        )
    elif portal_block:
        dorm = _item(
            "dorm_vpn", status="na", user_status="blocked",
            applicability="blocked",
            reason_short="等待网页登录完成，暂不处理校园 VPN。",
            blocked_by="cafe", next_action="请先完成网页登录。", actionable=False,
        )
    elif light:
        dorm = _item(
            "dorm_vpn", status="na", user_status="unchecked",
            applicability="pending",
            reason_short="检查校园 VPN 与 FastABC 是否互相抢占路由。",
            next_action="点击「重新检查」。", actionable=False,
        )
    elif campus.get("status") == "ok" and abc.get("status") == "ok":
        dorm = _item(
            "dorm_vpn", status="ok", user_status="ok",
            reason_short=campus.get("detail") or abc.get("detail") or "校园网与 ChatGPT 分流正常。",
            evidence=[x for x in (campus.get("detail"), abc.get("detail")) if x],
            next_action="无需操作", actionable=False,
        )
    elif campus.get("status") == "ok":
        abc_detail = abc.get("detail") or "未发现可用的 FastABC 代理"
        abc_st = abc.get("status") or "na"
        if abc_st == "na":
            reason_short = f"校园 VPN 已连接（{campus.get('detail') or 'aTrust 正常'}）；但本机未安装 FastABC，ChatGPT 无法出国。"
            next_action = "安装并启动 FastABC，保持在代理/规则模式，然后重新检查；校园 VPN 无需重登。"
        elif abc_st == "off":
            reason_short = f"校园 VPN 已连接（{campus.get('detail') or 'aTrust 正常'}）；但 FastABC 未运行，ChatGPT 无法出国。"
            next_action = "启动 FastABC 并保持在代理/规则模式，等出现 SOCKS 后重新检查；校园 VPN 无需重登。"
        else:
            if "规则" in abc_detail or "全局 TAP" in abc_detail:
                next_action = "在 FastABC 设置里切换到规则/代理模式（关闭全局 TAP），再重新检查；校园 VPN 无需重登。"
            else:
                next_action = "在 FastABC 里点「再试一次」或换节点，等出现 SOCKS 后重新检查；校园 VPN 无需重登。"
            reason_short = f"校园 VPN 已连接（{campus.get('detail') or 'aTrust 正常'}）；只是 ChatGPT 代理未就绪：{abc_detail}"
        dorm = _item(
            "dorm_vpn", status="warn", user_status="need_action",
            reason_short=reason_short,
            evidence=[x for x in (campus.get("detail"), abc.get("detail")) if x],
            next_action=next_action,
        )
    else:
        reason = f"校园 VPN 未连接：{campus.get('detail') or '未检测到 aTrust'}"
        if abc.get("status") != "ok":
            reason += f"；FastABC：{abc.get('detail') or '未就绪'}"
        dorm = _item(
            "dorm_vpn", status="warn", user_status="need_action",
            reason_short=reason,
            evidence=[x for x in (campus.get("detail"), abc.get("detail")) if x],
            next_action="打开 aTrust 登录校园 VPN；FastABC 保持在代理/规则模式。",
        )

    def _lab_unused(key: str, why: str) -> dict:
        return _item(
            key, status="na", user_status="unused", applicability="off",
            reason_short=why, visible=False, actionable=False,
        )

    if not scope["lab_services"]:
        cursor = _lab_unused("cursor_ssh", "未启用实验室服务。")
        codex = _lab_unused("codex", "未启用实验室服务。")
        ydrive = _lab_unused("ydrive", "未启用实验室服务。")
    elif portal_block:
        cursor = _item("cursor_ssh", status="na", user_status="blocked", applicability="blocked",
                       reason_short="等待网页登录完成。", blocked_by="cafe", actionable=False)
        codex = _item("codex", status="na", user_status="blocked", applicability="blocked",
                      reason_short="等待网页登录完成。", blocked_by="cafe", actionable=False)
        ydrive = _item("ydrive", status="na", user_status="blocked", applicability="blocked",
                       reason_short="等待网页登录完成。", blocked_by="cafe", actionable=False)
        if not scope["cursor"]:
            cursor["visible"] = False
            cursor["user_status"] = "unused"
        if not scope["codex"]:
            codex["visible"] = False
            codex["user_status"] = "unused"
        if not scope["ydrive"]:
            ydrive["visible"] = False
            ydrive["user_status"] = "unused"
    elif not ssh_on:
        cursor = _item(
            "cursor_ssh", status="na", user_status="unused", applicability="needs_config",
            reason_short="已启用实验室服务，但还没有填写 SSH。",
            next_action="在设置里填写 SSH 后再检查。", visible=True, actionable=False,
        )
        codex = _lab_unused("codex", "未填写 SSH，无法使用 Codex。")
        ydrive = _lab_unused("ydrive", "未填写 SSH，无法使用 Y 盘。")
    elif light or not lab:
        cursor = _item("cursor_ssh", status="na", user_status="unchecked", applicability="pending",
                       reason_short="检查能否用 SSH 别名连上服务器，以及 Cursor 远端是否就绪。",
                       actionable=False, visible=scope["cursor"])
        if cfg.get("codex_enabled"):
            codex = _item("codex", status="na", user_status="unchecked", applicability="pending",
                          reason_short="检查到服务器的 Codex 隧道是否在运行。",
                          actionable=False)
        else:
            codex = _lab_unused("codex", "未启用 Codex。")
        if cfg.get("ydrive_enabled"):
            ydrive = _item("ydrive", status="na", user_status="unchecked", applicability="pending",
                           reason_short="检查服务器文件是否已映射为 Y 盘。",
                           actionable=False)
        else:
            ydrive = _lab_unused("ydrive", "未启用 Y 盘。")
    else:
        merged_c = _worst(snap.get("ssh"), snap.get("cursor"))
        st = merged_c.get("status") or "na"
        evidence = []
        for key, title in (("ssh", "SSH"), ("cursor", "Cursor")):
            item = snap.get(key) or {}
            if item.get("detail"):
                evidence.append(f"{title}：{item.get('detail')}")
        if not scope["cursor"]:
            cursor = _lab_unused("cursor_ssh", "未启用 Cursor 远程。")
        elif st == "ok":
            cursor = _item("cursor_ssh", status="ok", user_status="ok",
                           reason_short=merged_c.get("detail") or "可以连接。",
                           evidence=evidence, next_action="无需操作", actionable=False)
        elif st == "off":
            cursor = _item("cursor_ssh", status="off", user_status="check_suggested",
                           reason_short=merged_c.get("detail") or "远程连接尚未建立。",
                           evidence=evidence)
        elif st in BROKEN:
            cursor = _item("cursor_ssh", status=st, user_status="need_action",
                           reason_short=merged_c.get("detail") or "远程连接失败。",
                           evidence=evidence)
        else:
            cursor = _item("cursor_ssh", status="na", user_status="unchecked",
                           reason_short="尚未得到远程连接结果。", actionable=False)

        if not cfg.get("codex_enabled"):
            codex = _lab_unused("codex", "未启用 Codex。")
        else:
            cdx = snap.get("codex") or {}
            st = cdx.get("status") or "na"
            if cdx.get("transport_only") and st == "ok":
                codex = _item(
                    "codex", status="ok", user_status="ok",
                    reason_short=cdx.get("detail") or "Codex 网络链路正常。",
                    evidence=[cdx.get("detail") or "", cdx.get("monitor_note") or
                              "本项只检测网络链路，不判断账号登录状态。"],
                    next_action=(
                        "Codex 正常使用或正在执行任务时无需操作；"
                        "仅在无法登录时查看「登录帮助」。"
                    ),
                    actionable=False,
                )
            elif st == "ok":
                codex = _item("codex", status="ok", user_status="ok",
                              reason_short=cdx.get("detail") or "连接正常。",
                              evidence=[cdx.get("detail") or ""], next_action="无需操作", actionable=False)
            elif st == "off":
                codex = _item("codex", status="off", user_status="check_suggested",
                              reason_short=cdx.get("detail") or "隧道尚未建立。",
                              evidence=[cdx.get("detail") or ""])
            elif st in BROKEN:
                codex = _item("codex", status=st, user_status="need_action",
                              reason_short=cdx.get("detail") or "隧道异常。",
                              evidence=[cdx.get("detail") or ""])
            else:
                codex = _item("codex", status="na", user_status="unused",
                              reason_short=cdx.get("detail") or "未启用 Codex。",
                              visible=False, actionable=False)
            codex["extra_button"] = "登录帮助"
            runtime = cdx.get("runtime") or {}
            if isinstance(runtime, dict) and runtime.get("needs_restart"):
                codex["evidence"].append(
                    f"有 {runtime['needs_restart']} 个会话的代理环境与本工具不同，"
                    "可能使用其他网络路径；不能据此判断故障，任务正常时无需处理。"
                )
            if cdx.get("transport_only") and st == "ok":
                count = int(runtime.get("needs_restart") or 0)
                codex.update({
                    "status": "warn",
                    "user_status": "need_action",
                    "reason_short": f"发现 {count} 个 Codex 会话仍使用旧或缺失的代理设置。",
                    "detail": f"网络隧道正常，但 {count} 个正在运行的会话没有使用当前隧道。",
                    "button": "刷新过期会话",
                    "next_action": "点击后只会停止代理环境过期的 Codex 进程；对应会话中的任务会中断。",
                    "repair_plan": [
                        "确认当前 SSH 用户和会话代理状态，只停止代理设置过期的 Codex 进程",
                        "这些会话中的运行任务会中断；VS Code 扩展会话需重载窗口，终端会话需重新运行 Codex",
                        "不会停止其他用户、SSH、代理隧道或 VS Code Server，也不会改动账号文件",
                    ],
                    "actionable": True,
                    "confirm": True,
                })

        if not cfg.get("ydrive_enabled"):
            ydrive = _lab_unused("ydrive", "未启用 Y 盘。")
        else:
            y = snap.get("ydrive") or {}
            st = y.get("status") or "na"
            if st == "ok":
                ydrive = _item("ydrive", status="ok", user_status="ok",
                               reason_short=y.get("detail") or "可以访问。",
                               evidence=[y.get("detail") or ""], next_action="无需操作", actionable=False)
            elif st in BROKEN or st == "off":
                ydrive = _item(
                    "ydrive", status=st or "err",
                    user_status="need_action" if st != "off" else "check_suggested",
                    reason_short=y.get("detail") or "挂载失败。",
                    evidence=[y.get("detail") or ""],
                )
            else:
                ydrive = _item("ydrive", status="na", user_status="unused",
                               reason_short=y.get("detail") or "未启用 Y 盘。",
                               visible=False, actionable=False)

    rows = [cafe, ecnu_portal, abc_gpt, antigravity, dorm, cursor, codex, ydrive]
    for row in rows:
        row["title"] = LABELS.get(row["key"], row["title"])
        row["label"] = row["title"]
    if wifi:
        cafe["title"] = cafe["label"] = "Wi-Fi 上网"
    return rows


def actionable_keys(items: list[dict]) -> list[str]:
    return [
        p["key"] for p in items
        if p.get("visible") and p.get("actionable") and p.get("user_status") in ("need_action", "check_suggested")
    ]
