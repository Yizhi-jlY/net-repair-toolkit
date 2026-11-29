"""Daily internet vs opt-in lab services. Old 7-profile values still migrate."""
from __future__ import annotations

from .cisco import cisco_status
from .common import ssh_configured

# Kept so old config.json still loads; homepage no longer shows this list.
PROFILES = (
    ("auto", "自动识别"),
    ("classmate", "同学 · 只要 FastABC 和 ChatGPT"),
    ("abc_only", "只要 FastABC"),
    ("cafe", "咖啡厅 / 访客 Wi-Fi（只修登录弹窗）"),
    ("dorm", "宿舍 · 热点 + 校园 VPN + 服务器"),
    ("campus", "校园网内 · 可选服务器"),
    ("cursor_remote", "只要 Cursor 远程连服务器"),
)
PROFILE_IDS = {p[0] for p in PROFILES}
PROFILE_HINTS = {
    "auto": "打开后按当前卡住的问题显示。访客网弹窗不通时只修弹窗。",
    "classmate": "只出现 FastABC / ChatGPT，不改 SSH。",
    "abc_only": "只修 FastABC，不配 ChatGPT 桌面版。",
    "cafe": "强制按访客网弹窗来：只清旧代理。通了再点下一条。",
    "dorm": "热点 + 校园 VPN + FastABC 分流，并修服务器相关项。",
    "campus": "校园网内：可选 SSH / Cursor / Codex / Y 盘。",
    "cursor_remote": "只修 Cursor 远程连服务器。",
}
LAB_PROFILES = {"dorm", "campus", "cursor_remote"}
CORE_CARDS = ("captive", "abc", "proxy")
LAB_CARDS = ("campus", "ssh", "cursor", "codex", "ydrive")
SITE_CARDS = ("baidu", "chatgpt", "scholar")
LAB_PROBLEM_KEYS = ("dorm_vpn", "cursor_ssh", "codex", "ydrive")


def explicit_ssh(cfg: dict | None) -> bool:
    return bool(str((cfg or {}).get("ssh_host") or "").strip())


def ensure_migrated(cfg: dict | None) -> tuple[dict, bool]:
    """Map legacy profile onto lab/daily/wifi flags. Cafe is never a sticky mode."""
    cfg = dict(cfg or {})
    changed = False
    raw = str(cfg.get("profile") or "auto").strip().lower()
    if "lab_services_enabled" not in cfg:
        cfg["lab_services_enabled"] = raw in LAB_PROFILES or (raw in ("auto", "") and ssh_configured(cfg))
        changed = True
    if "need_campus_with_chatgpt" not in cfg:
        cfg["need_campus_with_chatgpt"] = raw == "dorm"
        changed = True
    if "chatgpt_desktop_enabled" not in cfg:
        cfg["chatgpt_desktop_enabled"] = raw != "abc_only"
        changed = True
    if "antigravity_enabled" not in cfg:
        cfg["antigravity_enabled"] = True
        changed = True
    if "wifi_only" not in cfg:
        cfg["wifi_only"] = False
        changed = True
    if cfg.get("wifi_only"):
        if cfg.get("lab_services_enabled"):
            cfg["lab_services_enabled"] = False
            changed = True
        if cfg.get("need_campus_with_chatgpt"):
            cfg["need_campus_with_chatgpt"] = False
            changed = True
    if raw == "cafe":
        cfg["profile"] = "auto"
        changed = True
    return cfg, changed


def wifi_only(cfg: dict | None = None) -> bool:
    """Plain computer Wi-Fi only: no VPN, campus login or FastABC requirement."""
    return bool((cfg or {}).get("wifi_only"))


def scope_mode(cfg: dict | None = None) -> str:
    if wifi_only(cfg):
        return "wifi"
    if campus_direct(cfg):
        return "campus_direct"
    return "lab" if lab_services_enabled(cfg) else "daily"


def campus_direct(cfg: dict | None = None) -> bool:
    cfg = cfg or {}
    return bool(cfg.get("campus_direct")) and lab_services_enabled(cfg)


def lab_services_enabled(cfg: dict | None = None) -> bool:
    cfg = cfg or {}
    if wifi_only(cfg):
        return False
    if "lab_services_enabled" in cfg:
        return bool(cfg.get("lab_services_enabled"))
    raw = str(cfg.get("profile") or "auto").strip().lower()
    if raw in LAB_PROFILES:
        return True
    if raw in ("classmate", "abc_only", "cafe"):
        return False
    return ssh_configured(cfg)


def need_campus_with_chatgpt(cfg: dict | None = None) -> bool:
    cfg = cfg or {}
    if not lab_services_enabled(cfg) or campus_direct(cfg):
        return False
    if "need_campus_with_chatgpt" in cfg:
        return bool(cfg.get("need_campus_with_chatgpt"))
    return str(cfg.get("profile") or "") == "dorm"


def chatgpt_desktop_enabled(cfg: dict | None = None) -> bool:
    cfg = cfg or {}
    if "chatgpt_desktop_enabled" in cfg:
        return bool(cfg.get("chatgpt_desktop_enabled"))
    return str(cfg.get("profile") or "") != "abc_only"


def antigravity_enabled(cfg: dict | None = None) -> bool:
    cfg = cfg or {}
    if "antigravity_enabled" in cfg and cfg.get("antigravity_enabled") is not None:
        return bool(cfg.get("antigravity_enabled"))
    from .antigravity_diag import antigravity_enabled as ag_enabled
    return ag_enabled(cfg)


def detect_profile(cfg: dict | None = None) -> str:
    cfg = cfg or {}
    if wifi_only(cfg):
        return "wifi"
    if not lab_services_enabled(cfg):
        return "classmate"
    if campus_direct(cfg):
        return "campus"
    if need_campus_with_chatgpt(cfg):
        return "dorm"
    info = cisco_status()
    if info.get("up"):
        return "dorm"
    return "campus"


def resolve_profile(cfg: dict | None = None) -> str:
    """Internal compatibility for old call sites. Homepage does not use this."""
    return detect_profile(cfg)


def chosen_profile(cfg: dict | None = None) -> str:
    raw = str((cfg or {}).get("profile") or "auto").strip().lower()
    return raw if raw in PROFILE_IDS else "auto"


def profile_label(cfg: dict | None = None) -> str:
    return scope_label(cfg)


def profile_hint_text(cfg: dict | None = None) -> str:
    if wifi_only(cfg):
        return "Wi-Fi 直连：只检查电脑 Wi-Fi 与外网网页，不接 VPN、校园网或加速器。"
    if lab_services_enabled(cfg):
        if campus_direct(cfg):
            return "校园网直连实验室，FastABC 提供外网代理。"
        return "已启用实验室服务。首页按当前网络决定先修什么。"
    return "日常上网：检查网页登录、FastABC 和 ChatGPT。"


def scope_label(cfg: dict | None = None) -> str:
    if wifi_only(cfg):
        return "Wi-Fi 直连"
    if campus_direct(cfg):
        return "校园网 + FastABC"
    if lab_services_enabled(cfg):
        return "实验室服务已启用"
    return "日常上网"


def lab_needed(cfg: dict | None = None) -> bool:
    return lab_services_enabled(cfg)


def cafe_mode(cfg: dict | None = None) -> bool:
    """Sticky cafe mode is retired. Captive flow is decided by the current network."""
    del cfg
    return False


def want_socks_split(cfg: dict | None = None) -> bool:
    if wifi_only(cfg):
        return False
    if campus_direct(cfg) or need_campus_with_chatgpt(cfg):
        return True
    try:
        from .captive import last
        if last().get("needs_release"):
            return True
    except Exception:
        pass
    return False


def want_chatgpt_app(cfg: dict | None = None) -> bool:
    if wifi_only(cfg) or not chatgpt_desktop_enabled(cfg):
        return False
    try:
        from .captive import last
        if last().get("needs_release"):
            return False
    except Exception:
        pass
    return True


def expand_lab(cfg: dict | None = None) -> bool:
    return lab_needed(cfg)


def card_enabled(cfg: dict | None, key: str) -> bool:
    if wifi_only(cfg):
        return key in ("captive", "cafe")
    if key in CORE_CARDS or key in SITE_CARDS:
        return True
    return lab_needed(cfg)


def effective_scope(cfg: dict | None = None) -> dict:
    cfg = cfg or {}
    wifi = wifi_only(cfg)
    lab = lab_services_enabled(cfg)
    ssh_on = ssh_configured(cfg) or explicit_ssh(cfg)
    return {
        "wifi_only": wifi,
        "lab_services": lab,
        "ssh_ready": ssh_on,
        "chatgpt_desktop": not wifi and chatgpt_desktop_enabled(cfg),
        "antigravity": not wifi and antigravity_enabled(cfg),
        "need_campus_with_chatgpt": need_campus_with_chatgpt(cfg),
        "cursor": lab and ssh_on and bool(cfg.get("cursor_ssh_enabled", True)),
        "codex": lab and ssh_on and bool(cfg.get("codex_enabled")),
        "ydrive": lab and ssh_on and bool(cfg.get("ydrive_enabled")),
        "label": scope_label(cfg),
    }
