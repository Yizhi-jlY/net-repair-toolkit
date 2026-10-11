"""User-facing problems, not technical subsystem cards."""
from __future__ import annotations

from . import roles
from .common import ssh_configured

BROKEN = {"err", "off", "warn"}
ACTION_STATUSES = {"need_action", "check_suggested", "awaiting_user", "blocked", "unchecked"}

PROBLEMS = (
    ("cafe", "网页登录 / 访客 Wi-Fi"),
    ("abc_gpt", "FastABC 与 ChatGPT"),
    ("dorm_vpn", "校园 VPN 与代理同时使用"),
    ("cursor_ssh", "SSH / Cursor 远程连接"),
    ("codex", "服务器 Codex"),
    ("ydrive", "Y 盘"),
)
LABELS = dict(PROBLEMS)

PLANS = {
    "cafe": {
        "button": "处理网页登录",
        "confirm": True,
        "requires_admin": True,
        "effects": [
            "临时关闭系统代理 / WinHTTP",
            "退出 FastABC",
            "若校园 VPN 已连接，可能被断开",
            "可能弹出管理员权限窗口",
            "按当前 Wi-Fi 自动找到登录页并打开（各家地址不同，不写死）",
            "找不到时你可粘贴浏览器里看到的网址作线索；软件会去掉多余参数，并自行判断真正的登录页",
            "你仍需在浏览器里完成验证",
        ],
    },
    "abc_gpt": {
        "button": "修复此问题",
        "confirm": True,
        "requires_admin": True,
        "effects": [
            "检查并启动 FastABC",
            "按当前网络调整本机代理",
            "可能请求管理员权限，以便 ChatGPT 桌面版走系统代理",
        ],
    },
    "dorm_vpn": {
        "button": "修复此问题",
        "confirm": True,
        "requires_admin": True,
        "effects": [
            "打开 Cisco Secure Client（账号密码需你自己登录）",
            "把 FastABC 保持在代理模式，避免和校园 VPN 抢路由",
            "可能调整本机代理",
        ],
    },
    "cursor_ssh": {
        "button": "修复此问题",
        "confirm": True,
        "requires_admin": False,
        "effects": [
            "可能写入 SSH BindAddress 和 Cursor 远程配置",
            "不会改动你的 SSH 私钥",
        ],
    },
    "codex": {
        "button": "修复此问题",
        "confirm": True,
        "requires_admin": False,
        "effects": [
            "在本机建立到实验室服务器的 Codex 隧道",
            "可能暂时中断已有的同类隧道",
        ],
    },
    "ydrive": {
        "button": "修复此问题",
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
        "button": plan.get("button") or "修复此问题",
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

    if portal_block:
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
            reason_short="尚未检查 FastABC 与 ChatGPT。网页能打开不等于 ChatGPT 可用。",
            next_action="点击「检查 FastABC 与 ChatGPT」。",
            actionable=False,
        )
    else:
        merged = _worst(
            snap.get("abc"), snap.get("proxy"),
            sites.get("chatgpt"), sites.get("baidu"), sites.get("scholar"),
        )
        st = merged.get("status") or "na"
        evidence = []
        for key, title in (("abc", "FastABC"), ("proxy", "本机代理")):
            item = snap.get(key) or {}
            if item.get("detail"):
                evidence.append(f"{title}：{item.get('detail')}")
        for key, title in (("chatgpt", "ChatGPT"), ("baidu", "百度"), ("scholar", "谷歌学术")):
            item = sites.get(key) or {}
            if item.get("detail"):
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

    campus = snap.get("campus") or {}
    abc = snap.get("abc") or {}
    split_needed = scope["need_campus_with_chatgpt"]
    if not scope["lab_services"] or not split_needed:
        dorm = _item(
            "dorm_vpn", status="na", user_status="unused",
            applicability="off",
            reason_short="未启用「同时使用校园 VPN 和 ChatGPT」。",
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
            reason_short="尚未检查校园 VPN 与 FastABC 是否冲突。",
            next_action="点击「重新检查」。", actionable=False,
        )
    elif campus.get("status") == "ok" and abc.get("status") == "ok":
        dorm = _item(
            "dorm_vpn", status="ok", user_status="ok",
            reason_short=campus.get("detail") or abc.get("detail") or "校园网与 ChatGPT 分流正常。",
            evidence=[x for x in (campus.get("detail"), abc.get("detail")) if x],
            next_action="无需操作", actionable=False,
        )
    else:
        dorm = _item(
            "dorm_vpn",
            status="warn" if campus.get("status") != "ok" else (abc.get("status") or "warn"),
            user_status="need_action",
            reason_short=campus.get("detail") or abc.get("detail") or "校园 VPN 与 FastABC 可能互相抢路由。",
            evidence=[x for x in (campus.get("detail"), abc.get("detail")) if x],
            next_action="打开校园 VPN，并把 FastABC 保持在代理模式。",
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
                       reason_short="尚未检查 SSH / Cursor。", next_action="点击「重新检查」。",
                       actionable=False, visible=scope["cursor"])
        if cfg.get("codex_enabled"):
            codex = _item("codex", status="na", user_status="unchecked", applicability="pending",
                          reason_short="尚未检查 Codex。", next_action="点击「重新检查」。",
                          actionable=False)
        else:
            codex = _lab_unused("codex", "未启用 Codex。")
        if cfg.get("ydrive_enabled"):
            ydrive = _item("ydrive", status="na", user_status="unchecked", applicability="pending",
                           reason_short="尚未检查 Y 盘。", next_action="点击「重新检查」。",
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
            if st == "ok":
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

    rows = [cafe, abc_gpt, dorm, cursor, codex, ydrive]
    for row in rows:
        row["title"] = LABELS.get(row["key"], row["title"])
        row["label"] = row["title"]
    return rows


def actionable_keys(items: list[dict]) -> list[str]:
    return [
        p["key"] for p in items
        if p.get("visible") and p.get("actionable") and p.get("user_status") in ("need_action", "check_suggested")
    ]
