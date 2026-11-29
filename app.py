#!/usr/bin/env python3
"""浅色桌面网络检修工具。首页：网络概况 → 当前问题 → 解释后再修复。"""
from __future__ import annotations

import argparse  # noqa: F401  bundled scripts
import contextlib  # noqa: F401
import hashlib  # noqa: F401
import queue
import runpy
import shlex  # noqa: F401  required by frozen --codex
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import uuid  # noqa: F401
import webbrowser
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk

UI_FONT = "微软雅黑"
MONO_FONT = "Consolas"
SCALE = 1.0


def S(px: int) -> int:
    """Scale a design-space pixel value for the current display."""
    return max(1, int(round(px * SCALE)))


def F(px: int, *, bold: bool = False, mono: bool = False) -> tuple:
    """Integer pixel fonts. Negative Tk size = pixels, which stay sharp on Windows GDI."""
    size = -max(12, int(round(px * SCALE)))
    family = MONO_FONT if mono else UI_FONT
    return (family, size, "bold") if bold else (family, size)


def primary_work_area() -> tuple[int, int, int, int] | None:
    """Work area of the primary monitor in physical pixels (multi-monitor safe)."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    rect = wintypes.RECT()
    try:
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
            return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top
    except Exception:
        pass
    return None


def asset_path(name: str) -> Path | None:
    roots = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass))
    roots.append(Path(__file__).resolve().parent)
    for root in roots:
        candidate = root / "assets" / name
        if candidate.exists():
            return candidate
    return None


def enable_windows_dpi_awareness() -> None:
    """Ask Windows to draw at native DPI so Tk fonts are not bitmap-stretched."""
    if sys.platform != "win32":
        return
    import ctypes

    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def apply_sharp_fonts(root: tk.Misc) -> None:
    global SCALE
    dpi = 96
    try:
        import ctypes
        dpi = int(ctypes.windll.user32.GetDpiForWindow(root.winfo_id())) or 96
    except Exception:
        try:
            dpi = int(float(root.winfo_fpixels("1i")) or 96)
        except Exception:
            dpi = 96
    SCALE = max(1.0, dpi / 96.0)
    # Point sizes at 96 DPI become 1.333 px and look soft. Keep Tk scaling at 1 and use pixel fonts.
    try:
        root.tk.call("tk", "scaling", 1.0)
    except tk.TclError:
        pass
    body = F(14)
    for name in (
        "TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont",
        "TkCaptionFont", "TkSmallCaptionFont", "TkIconFont", "TkTooltipFont",
    ):
        try:
            tkfont.nametofont(name).configure(family=UI_FONT, size=body[1])
        except tk.TclError:
            continue
    try:
        root.option_add("*Font", body)
    except tk.TclError:
        pass
    try:
        style = ttk.Style(root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(".", font=body, background=BG, foreground=TEXT)
        style.configure("TButton", font=body)
        style.configure(
            "Modern.Vertical.TScrollbar",
            background="#CBD5E1", troughcolor=BG, bordercolor=BG,
            lightcolor="#CBD5E1", darkcolor="#CBD5E1",
            arrowcolor=BG, arrowsize=S(10), borderwidth=0, width=S(10),
        )
        try:
            style.layout(
                "Modern.Vertical.TScrollbar",
                [("Vertical.Scrollbar.trough", {
                    "children": [("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})],
                    "sticky": "ns"})])
        except tk.TclError:
            pass
        style.map(
            "Modern.Vertical.TScrollbar",
            background=[("active", "#94A3B8"), ("pressed", "#64748B")],
        )
    except tk.TclError:
        pass


enable_windows_dpi_awareness()

# Keep engine initialization after the DPI setup above.
from engine.common import guess_ssh_host, load_config, save_config, ssh_configured, ssh_target  # noqa: E402
from engine import diagnose as engine  # noqa: E402
from engine import cisco as vpnmod  # noqa: E402
from engine import problems as problemmod  # noqa: E402
from engine import roles  # noqa: E402
from engine import antigravity_diag  # noqa: E402

BG = "#F5F7FA"
BG_SOFT = "#F8FAFC"
CARD = "#FFFFFF"
LINE = "#E3E9F1"
LINE_STRONG = "#CBD5E1"
TEXT = "#0F172A"
MUTED = "#5B6B80"
FAINT = "#64748B"
SLATE = "#475569"
BLUE = "#2563EB"
BLUE_DARK = "#1D4ED8"
BLUE_PRESSED = "#1E40AF"
BLUE_SOFT = "#EEF4FF"
BLUE_BORDER = "#C7DBFB"
RED = "#B91C1C"
RED_SOFT = "#FEF2F2"
RED_BORDER = "#FECACA"
GREEN = "#15803D"
GREEN_SOFT = "#ECFDF5"
GREEN_BORDER = "#BBF7D0"
YELLOW = "#B45309"
YELLOW_SOFT = "#FFFBEB"
YELLOW_BORDER = "#FDE68A"
GRAY = "#64748B"
SLATE_SOFT = "#F1F5F9"

STATUS_STYLE = {
    "need_action": {"fg": RED, "soft": RED_SOFT, "border": RED_BORDER, "accent": RED, "label": "需修复", "sym": "●"},
    "check_suggested": {"fg": YELLOW, "soft": YELLOW_SOFT, "border": YELLOW_BORDER, "accent": YELLOW, "label": "需修复", "sym": "!"},
    "awaiting_user": {"fg": YELLOW, "soft": YELLOW_SOFT, "border": YELLOW_BORDER, "accent": YELLOW, "label": "需修复", "sym": "◐"},
    "blocked": {"fg": SLATE, "soft": SLATE_SOFT, "border": LINE, "accent": LINE, "label": "待登录", "sym": "‖"},
    "unchecked": {"fg": BLUE, "soft": BLUE_SOFT, "border": BLUE_BORDER, "accent": BLUE_BORDER, "label": "未检查", "sym": "○"},
    "ok": {"fg": GREEN, "soft": GREEN_SOFT, "border": GREEN_BORDER, "accent": GREEN, "label": "已通过", "sym": "✓"},
    "unused": {"fg": SLATE, "soft": SLATE_SOFT, "border": LINE, "accent": LINE, "label": "不适用", "sym": "–"},
}
ACTION_STATUSES_UI = {"need_action", "check_suggested", "awaiting_user"}
NET_GLYPHS = {
    "online": ("✓", GREEN, GREEN_SOFT),
    "need_login": ("!", YELLOW, YELLOW_SOFT),
    "offline": ("×", RED, RED_SOFT),
    "unknown": ("?", SLATE, SLATE_SOFT),
}


def _now() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _done_summary(oks: list[dict], unused: list[dict]) -> str:
    bits = []
    if oks:
        bits.append(f"{len(oks)} 项正常")
    if unused:
        bits.append(f"{len(unused)} 项不适用")
    return " · ".join(bits)


def _dot_color(item: dict) -> str:
    us = item.get("user_status") or ""
    return (STATUS_STYLE.get(us) or STATUS_STYLE["unused"])["accent"]


class FlatButton(tk.Button):
    """Flat button with hover, keyboard focus and readable disabled colors."""

    VARIANTS = {
        "primary": dict(bg=BLUE, fg="#FFFFFF", hover=BLUE_DARK, pressed=BLUE_PRESSED,
                        disabled_bg="#DCE7FB", disabled_fg="#5B7290", ring=BLUE_DARK),
        "tint": dict(bg=BLUE_SOFT, fg=BLUE_DARK, hover="#DBEAFE", pressed="#C7DBFB",
                     disabled_bg=SLATE_SOFT, disabled_fg=FAINT, ring=BLUE),
        "ghost": dict(bg=CARD, fg=TEXT, hover=SLATE_SOFT, pressed="#E8EEF6",
                      disabled_bg=BG_SOFT, disabled_fg=FAINT, ring=BLUE),
        "quiet": dict(bg=None, fg=SLATE, hover=SLATE_SOFT, pressed="#E8EEF6",
                      disabled_bg=None, disabled_fg=FAINT, ring=BLUE),
        "danger": dict(bg=RED_SOFT, fg=RED, hover="#FEE2E2", pressed="#FECACA",
                       disabled_bg=SLATE_SOFT, disabled_fg=FAINT, ring=RED),
    }

    def __init__(self, master, text: str = "", command=None, variant: str = "primary",
                 font=None, padx=None, pady=None, surface: str | None = None, **kw):
        spec = dict(self.VARIANTS.get(variant) or self.VARIANTS["primary"])
        try:
            master_bg = master.cget("bg")
        except tk.TclError:
            master_bg = BG
        surface = surface or master_bg
        normal_bg = spec["bg"] or surface
        disabled_bg = spec["disabled_bg"] or surface
        self._spec = spec
        self._surface = surface
        self._normal_bg = normal_bg
        self._disabled_bg = disabled_bg
        self._hovering = False
        self._pressed = False
        super().__init__(
            master, text=text, command=command,
            bg=normal_bg, fg=spec["fg"],
            activebackground=spec["pressed"], activeforeground=spec["fg"],
            disabledforeground=spec["disabled_fg"],
            relief="flat", bd=0, overrelief="flat", anchor="center",
            highlightthickness=S(2), highlightbackground=surface, highlightcolor=spec["ring"],
            takefocus=True, cursor="hand2",
            font=font or F(13),
            padx=S(13) if padx is None else padx,
            pady=S(7) if pady is None else pady,
            **kw,
        )
        self.bind("<Enter>", self._enter, add="+")
        self.bind("<Leave>", self._leave, add="+")
        self.bind("<ButtonPress-1>", self._press, add="+")
        self.bind("<ButtonRelease-1>", self._release, add="+")
        self.bind("<Return>", self._key_invoke, add="+")
        self.bind("<space>", self._key_invoke, add="+")

    def _is_disabled(self) -> bool:
        return str(self.cget("state")) == "disabled"

    def _paint(self) -> None:
        if self._is_disabled():
            bg, fg = self._disabled_bg, self._spec["disabled_fg"]
            hover = bg
            cursor = "arrow"
        else:
            if self._pressed:
                bg = self._spec["pressed"]
            elif self._hovering:
                bg = self._spec["hover"]
            else:
                bg = self._normal_bg
            fg = self._spec["fg"]
            hover = self._spec["hover"]
            cursor = "hand2"
        tk.Button.configure(self, bg=bg, fg=fg, activebackground=self._spec["pressed"],
                            activeforeground=fg, cursor=cursor)

    def _press(self, _evt=None) -> None:
        self._pressed = True
        self._paint()

    def _release(self, _evt=None) -> None:
        self._pressed = False
        self._paint()

    def _enter(self, _evt=None) -> None:
        self._hovering = True
        self._paint()

    def _leave(self, _evt=None) -> None:
        self._hovering = False
        self._pressed = False
        self._paint()

    def _key_invoke(self, _evt=None):
        if not self._is_disabled():
            self.invoke()
        return "break"

    def configure(self, cnf=None, **kw):
        state = None
        if isinstance(cnf, dict):
            state = cnf.get("state")
        if "state" in kw:
            state = kw["state"]
        result = super().configure(cnf, **kw)
        if state is not None:
            self._paint()
        return result

    config = configure

    def set_variant(self, variant: str) -> None:
        spec = dict(self.VARIANTS.get(variant) or self.VARIANTS["primary"])
        self._spec = spec
        self._normal_bg = spec["bg"] or self._surface
        self._disabled_bg = spec["disabled_bg"] or self._surface
        tk.Button.configure(self, highlightcolor=spec["ring"])
        self._paint()

    def set_tone(self, active: bool) -> None:
        """Segment-style on/off tint without changing the interaction variant."""
        self._spec = dict(self._spec)
        if active:
            self._spec["fg"] = "#FFFFFF"
            self._spec["hover"] = BLUE_DARK
            self._spec["pressed"] = BLUE_PRESSED
            self._normal_bg = BLUE
            self._disabled_bg = BLUE
        else:
            self._spec["fg"] = MUTED
            self._normal_bg = self._surface
            self._disabled_bg = self._surface
        tk.Button.configure(self, highlightbackground=BLUE if active else self._surface)
        self._paint()


class StatusBadge(tk.Label):
    """Text-first status chip; color is only a secondary cue."""

    def __init__(self, master, bg: str = CARD, font=None):
        super().__init__(
            master, text="", bg=SLATE_SOFT, fg=SLATE, font=font or F(12),
            padx=S(7), pady=S(2), bd=0, highlightthickness=1, highlightbackground=LINE,
        )

    def set_status(self, key: str) -> None:
        st = STATUS_STYLE.get(key) or STATUS_STYLE["unused"]
        self.configure(
            text=f"{st['sym']} {st['label']}",
            bg=st["soft"], fg=st["fg"], highlightbackground=st["border"],
        )


class Pill(tk.Label):
    def __init__(self, master, text: str = "", fg: str = SLATE, soft: str = SLATE_SOFT,
                 border: str = LINE, font=None):
        super().__init__(
            master, text=text, bg=soft, fg=fg, font=font or F(12),
            padx=S(8), pady=S(1), bd=0, highlightthickness=1, highlightbackground=border,
        )

    def set_text(self, text: str) -> None:
        self.configure(text=text)

    def set_style(self, fg: str, soft: str, border: str) -> None:
        self.configure(fg=fg, bg=soft, highlightbackground=border)


class StatusGlyph(tk.Canvas):
    def __init__(self, master, size: int = 34, bg: str = CARD):
        self._size = S(size)
        super().__init__(master, width=self._size, height=self._size, bg=bg, highlightthickness=0)
        self._job = None
        pad = S(1)
        self._circle = self.create_oval(pad, pad, self._size - pad, self._size - pad, fill=GREEN_SOFT, outline="")
        self._text = self.create_text(self._size / 2, self._size / 2, text="✓", fill=GREEN, font=F(15, bold=True))

    def set_kind(self, kind: str, bg: str) -> None:
        self._stop_pulse()
        sym, fg, soft = NET_GLYPHS.get(kind, ("i", BLUE, BLUE_SOFT))
        self.configure(bg=bg)
        self.itemconfig(self._circle, fill=soft)
        self.itemconfig(self._text, text=sym, fill=fg)

    def loading(self, bg: str = CARD) -> None:
        self._stop_pulse()
        self.configure(bg=bg)
        self.itemconfig(self._text, text="…", fill=BLUE)
        self._pulse(0, bg)

    def _pulse(self, step: int, bg: str) -> None:
        colors = (BLUE_SOFT, "#E3EDFF", BLUE_SOFT, SLATE_SOFT)
        self.itemconfig(self._circle, fill=colors[step % len(colors)])
        self._job = self.after(260, lambda: self._pulse(step + 1, bg))

    def _stop_pulse(self) -> None:
        if self._job is not None:
            try:
                self.after_cancel(self._job)
            except tk.TclError:
                pass
            self._job = None


class TaskOrb(tk.Canvas):
    """Working ring / result glyph used on the task screen."""

    def __init__(self, master, size: int = 58, bg: str = CARD):
        self._size = S(size)
        super().__init__(master, width=self._size, height=self._size, bg=bg,
                         highlightthickness=0)
        self._job = None
        self._angle = 0
        pad = S(5)
        self._track = self.create_oval(pad, pad, self._size - pad, self._size - pad,
                                       outline=LINE, width=S(4))
        self._arc = self.create_arc(pad, pad, self._size - pad, self._size - pad,
                                    start=0, extent=0, style="arc", outline=BLUE,
                                    width=S(4))
        self._glyph = self.create_text(self._size / 2, self._size / 2, text="",
                                       fill=TEXT, font=F(19, bold=True))

    def working(self) -> None:
        self.stop()
        self.itemconfigure(self._track, outline=BLUE_BORDER)
        self.itemconfigure(self._glyph, text="…", fill=BLUE)
        self.itemconfigure(self._arc, state="normal", outline=BLUE)
        self._angle = 0
        self._tick()

    def _tick(self) -> None:
        self._angle = (self._angle + 24) % 360
        self.itemconfigure(self._arc, start=self._angle, extent=92)
        self._job = self.after(45, self._tick)

    def result(self, state: str = "ok") -> None:
        self.stop()
        palette = {
            "ok": (GREEN, GREEN_SOFT, "✓"),
            "warn": (YELLOW, YELLOW_SOFT, "!"),
            "fail": (RED, RED_SOFT, "×"),
        }
        color, soft, sym = palette.get(state, palette["fail"])
        self.itemconfigure(self._track, outline=color)
        self.itemconfigure(self._arc, state="hidden")
        self.create_oval(S(10), S(10), self._size - S(10), self._size - S(10),
                         fill=soft, outline="")
        self.itemconfigure(self._glyph, text=sym, fill=color)
        self._ring(color, 0)

    def _ring(self, color: str, step: int) -> None:
        if step > 5 or not self.winfo_exists():
            return
        grow = S(step * 2)
        ring = self.create_oval(S(10) - grow, S(10) - grow,
                                self._size - S(10) + grow, self._size - S(10) + grow,
                                outline=color, width=1)
        self.after(45, lambda: (self.delete(ring), self._ring(color, step + 1))
                   if self.winfo_exists() else None)

    def stop(self) -> None:
        if self._job is not None:
            try:
                self.after_cancel(self._job)
            except tk.TclError:
                pass
            self._job = None


class ProgressBar(tk.Canvas):
    """Indeterminate sweep bar; honest when the engine cannot report a ratio."""

    def __init__(self, master, height: int = 6, bg: str = CARD):
        super().__init__(master, height=S(height), bg=bg, highlightthickness=0)
        self._job = None
        self._x = 0.0
        self._bar_w = 1
        self._bar = self.create_rectangle(0, 0, 0, S(height), fill=BLUE, outline="")
        self.bind("<Configure>", self._on_size)

    def _on_size(self, evt=None) -> None:
        self._bar_w = max(1, self.winfo_width())
        self.coords(self._bar, 0, 0, 0, S(6))

    def start(self) -> None:
        self.stop()
        self.itemconfigure(self._bar, fill=BLUE)
        self._x = -self._bar_w * 0.3
        self._tick()

    def _tick(self) -> None:
        w = max(1, self._bar_w)
        span = w * 0.30
        self._x += w * 0.035
        if self._x > w:
            self._x = -span
        self.coords(self._bar, self._x, 0, self._x + span, S(6))
        self._job = self.after(33, self._tick)

    def finish(self, ok: bool = True) -> None:
        self.stop()
        self.coords(self._bar, 0, 0, max(1, self._bar_w), S(6))
        self.itemconfigure(self._bar, fill=GREEN if ok else RED)

    def stop(self) -> None:
        if self._job is not None:
            try:
                self.after_cancel(self._job)
            except tk.TclError:
                pass
            self._job = None


class CheckRow(tk.Frame):
    """Custom checkbox row: 18px box + label, keyboard operable."""

    def __init__(self, master, text: str, variable: tk.BooleanVar, bg: str = CARD, wraplength: int = 500):
        super().__init__(master, bg=bg, takefocus=True, highlightthickness=1,
                         highlightbackground=bg, highlightcolor=BLUE, cursor="hand2")
        self.var = variable
        self.box = tk.Canvas(self, width=S(18), height=S(18), bg=bg, highlightthickness=0)
        self.box.pack(side="left", pady=S(2))
        self.label = tk.Label(self, text=text, bg=bg, fg=TEXT, font=F(13),
                              anchor="w", justify="left", wraplength=wraplength, cursor="hand2")
        self.label.pack(side="left", padx=(S(10), 0), fill="x", expand=True)
        for widget in (self, self.box, self.label):
            widget.bind("<Button-1>", self.toggle, add="+")
        self.bind("<Return>", self.toggle, add="+")
        self.bind("<space>", self.toggle, add="+")
        self.bind("<FocusIn>", lambda e: self.configure(highlightbackground=BLUE), add="+")
        self.bind("<FocusOut>", lambda e: self.configure(highlightbackground=bg), add="+")
        self.var.trace_add("write", lambda *_: self._draw())
        self._draw()

    def _draw(self) -> None:
        size = S(18)
        self.box.delete("all")
        checked = bool(self.var.get())
        fill = BLUE if checked else CARD
        outline = BLUE if checked else LINE_STRONG
        self.box.create_rectangle(1, 1, size - 1, size - 1, fill=fill, outline=outline, width=S(1))
        if checked:
            self.box.create_text(size / 2, size / 2 - S(1), text="✓", fill="#FFFFFF", font=F(11, bold=True))

    def toggle(self, _evt=None):
        self.var.set(not bool(self.var.get()))
        return "break"


class ProblemCard(tk.Frame):
    def __init__(self, master, on_repair, on_tech, on_expand=None, on_extra=None,
                 wrap=None, compact: bool = False):
        super().__init__(master, bg=CARD, highlightbackground=LINE, highlightthickness=1,
                         bd=0, takefocus=True)
        self.item: dict = {}
        self.expanded = False
        self.compact = compact
        self._on_repair = on_repair
        self._on_tech = on_tech
        self._on_expand = on_expand
        self._on_extra = on_extra
        self._busy = False
        self._border = LINE

        self.inner = tk.Frame(self, bg=CARD)
        self.inner.pack(side="left", fill="both", expand=True, padx=S(15), pady=S(12))

        head = tk.Frame(self.inner, bg=CARD)
        head.pack(fill="x")
        self.badge = StatusBadge(head, bg=CARD)
        self.badge.pack(side="left")
        self.title = tk.Label(head, text="", bg=CARD, fg=TEXT, font=F(14, bold=True), anchor="w")
        self.title.pack(side="left", padx=(S(9), 0))

        # 动作按钮常驻标题行：不展开也能修
        self.btns = tk.Frame(head, bg=CARD)
        self.btns.pack(side="right")
        self.fix_btn = FlatButton(self.btns, "修复", variant="primary",
                                  font=F(12, bold=True), padx=S(13), pady=S(4),
                                  surface=CARD, command=self._repair)
        self.extra_btn = FlatButton(self.btns, "手动填写登录网址", variant="quiet",
                                    font=F(11), padx=S(8), pady=S(4), surface=CARD,
                                    command=self._extra)
        self.tech_btn = FlatButton(self.btns, "相关记录", variant="ghost",
                                   font=F(11), padx=S(8), pady=S(4), surface=CARD,
                                   command=self._tech)
        self.chev = tk.Label(self.btns, text="▾", bg=CARD, fg=FAINT, font=F(12))
        self.chev.pack(side="left", padx=(0, S(6)))
        self.tech_btn.pack(side="left")

        if not compact:
            self.reason = tk.Label(self.inner, text="", bg=CARD, fg=MUTED, font=F(13),
                                   justify="left", anchor="w")
            self.reason.pack(anchor="w", fill="x", pady=(S(7), 0))

        self.body = tk.Frame(self.inner, bg=CARD)
        self.detail = tk.Frame(self.body, bg=BG_SOFT, highlightbackground=LINE, highlightthickness=1)
        self.why_head = tk.Label(self.detail, text="", bg=BG_SOFT, fg=MUTED,
                                 font=F(11, bold=True), anchor="w")
        self.why_box = tk.Frame(self.detail, bg=BG_SOFT)
        self.plan_head = tk.Label(self.detail, text="", bg=BG_SOFT, fg=MUTED,
                                  font=F(11, bold=True), anchor="w")
        self.plan_box = tk.Frame(self.detail, bg=BG_SOFT)
        self._wrap_labels = []
        self.detail.pack(fill="x")

        if compact:
            self.reason = tk.Label(self.body, text="", bg=CARD, fg=MUTED, font=F(13),
                                   justify="left", anchor="w")
            self.reason.pack(anchor="w", fill="x", pady=(0, S(8)), before=self.detail)

        for w in (self, self.inner, head, self.badge, self.title, self.chev, self.reason):
            w.bind("<Button-1>", self.toggle, add="+")
            try:
                w.configure(cursor="hand2")
            except tk.TclError:
                pass
        self.bind("<Return>", self.toggle, add="+")
        self.bind("<space>", self.toggle, add="+")
        self.bind("<FocusIn>", lambda e: self.configure(highlightbackground=BLUE), add="+")
        self.bind("<FocusOut>", lambda e: self.configure(highlightbackground=self._border), add="+")
        self.bind("<Configure>", lambda e: self._sync_wrap(), add="+")

    def _tech(self) -> None:
        self._on_tech(self.item)

    def _extra(self) -> None:
        if not self._busy and self._on_extra:
            self._on_extra(self.item)

    def _repair(self) -> None:
        if not self._busy:
            self._on_repair(self.item)

    def _sync_wrap(self) -> None:
        width = self.winfo_width()
        if width <= 1:
            return
        wrap = max(S(220), width - S(2) - S(30))
        self.reason.configure(wraplength=wrap)
        for label in self._wrap_labels:
            try:
                label.configure(wraplength=max(S(160), wrap - S(52)))
            except tk.TclError:
                pass

    def set_busy(self, flag: bool) -> None:
        self._busy = flag
        state = "disabled" if flag else "normal"
        self.fix_btn.configure(state=state)
        self.extra_btn.configure(state=state)

    def set_expanded(self, flag: bool) -> None:
        self.expanded = flag
        self.chev.config(text="▴" if flag else "▾")
        if flag:
            self.body.pack(fill="x", pady=(S(10), 0))
            self.configure(highlightbackground=BLUE_BORDER)
            self.after(180, lambda: self.winfo_exists() and
                       self.configure(highlightbackground=self._border))
            self.after_idle(self._sync_wrap)
        else:
            self.body.pack_forget()
            self.configure(highlightbackground=self._border)

    def toggle(self, _evt=None):
        self.focus_set()
        self.set_expanded(not self.expanded)
        key = self.item.get("key") or ""
        if self._on_expand:
            self._on_expand(key, self.expanded)
        return "break"

    def update_item(self, item: dict, expanded: bool = False) -> None:
        self.item = item
        us = item.get("user_status") or "unused"
        st = STATUS_STYLE.get(us) or STATUS_STYLE["unused"]
        self._border = st["border"] if us in ACTION_STATUSES_UI else LINE
        self.badge.set_status(us)
        self.title.config(text=item.get("label") or item.get("title") or "")
        self.reason.config(
            text=item.get("reason_short") or item.get("detail") or "",
            fg=TEXT if us == "need_action" else MUTED,
        )

        # -- 详情区：分节小标题 + bullet 行（悬挂缩进） --
        for box in (self.why_box, self.plan_box):
            for child in list(box.winfo_children()):
                child.destroy()
        self._wrap_labels.clear()
        for head_lbl in (self.why_head, self.plan_head):
            head_lbl.pack_forget()
        for box in (self.why_box, self.plan_box):
            box.pack_forget()

        def add_bullets(box, lines):
            for line in lines:
                row = tk.Frame(box, bg=BG_SOFT)
                row.pack(fill="x")
                tk.Label(row, text="•", bg=BG_SOFT, fg=MUTED, font=F(11)).pack(side="left")
                lbl = tk.Label(row, text=line, bg=BG_SOFT, fg=SLATE, font=F(11),
                               justify="left", anchor="w")
                lbl.pack(side="left", fill="x", expand=True, padx=(S(6), 0))
                self._wrap_labels.append(lbl)

        evidence = [e for e in (item.get("evidence") or []) if e]
        why_lines = list(evidence[:5])
        if us == "ok":
            why_head_text = "检测结果 · 已通过"
        elif us == "unused":
            why_head_text = "为什么跳过"
        else:
            why_head_text = "检测结果"
        if item.get("next_action"):
            why_lines.insert(0, item["next_action"])
        if not why_lines:
            why_lines = ["展开后可以看到下一步说明。"]
        self.why_head.config(text=why_head_text)
        self.why_head.pack(anchor="w", fill="x", padx=S(13), pady=(S(10), S(2)))
        self.why_box.pack(fill="x", padx=S(13), pady=(0, S(4)))
        add_bullets(self.why_box, why_lines)

        effects = item.get("repair_plan") or []
        plan_lines = []
        if item.get("actionable") and effects:
            plan_lines = list(effects)
            if item.get("requires_admin"):
                plan_lines.append("可能弹出管理员权限窗口")
        elif us == "blocked":
            plan_lines = ["需要先完成网页登录，之后才能检查这一项。"]
        if plan_lines:
            self.plan_head.config(text="修复内容" if item.get("actionable") else "说明")
            self.plan_head.pack(anchor="w", fill="x", padx=S(13), pady=(S(4), S(2)))
            self.plan_box.pack(fill="x", padx=S(13), pady=(0, S(10)))
            add_bullets(self.plan_box, plan_lines)

        action = bool(item.get("actionable"))
        button_text = item.get("button") or "修复"
        if us == "awaiting_user":
            action = True
            button_text = "登录后重新检查"
        elif item.get("applicability") == "needs_config":
            action = True
            button_text = "打开设置"
        for btn in (self.fix_btn, self.extra_btn):
            btn.pack_forget()
        extra = (item.get("extra_button") or "").strip()
        if extra:
            self.extra_btn.configure(text=extra)
            self.extra_btn.pack(side="left")
        if action:
            self.fix_btn.configure(text=button_text)
            self.fix_btn.pack(side="left", padx=(S(10), 0))

        self.configure(highlightbackground=self._border)
        self.set_expanded(expanded)
        self.after_idle(self._sync_wrap)


class Fold(tk.Frame):
    def __init__(self, master, title: str, on_toggle=None):
        super().__init__(master, bg=BG)
        self.open = False
        self._on_toggle = on_toggle
        self.count = 0
        self._base = title
        self.head = tk.Frame(self, bg=CARD, highlightbackground=LINE, highlightthickness=1,
                             cursor="hand2", takefocus=True)
        self.head.pack(fill="x")
        self.inner = tk.Frame(self.head, bg=CARD)
        self.inner.pack(fill="x", padx=S(14), pady=S(10))
        self.label = tk.Label(self.inner, text=title, bg=CARD, fg=TEXT, font=F(13, bold=True))
        self.label.pack(side="left")
        self.count_pill = Pill(self.inner, text="0", fg=SLATE, soft=SLATE_SOFT, border=LINE, font=F(12))
        self.count_pill.pack(side="left", padx=(S(9), 0))
        self.arrow = tk.Label(self.inner, text="▸", bg=CARD, fg=FAINT, font=F(12))
        self.arrow.pack(side="right")
        self.summary = tk.Label(self.inner, text="", bg=CARD, fg=FAINT, font=F(11))
        self.summary.pack(side="right", padx=(0, S(8)))
        self.body = tk.Frame(master, bg=BG)
        for w in (self.head, self.inner, self.label, self.count_pill, self.arrow):
            w.bind("<Button-1>", self.toggle, add="+")
            try:
                w.configure(cursor="hand2")
            except tk.TclError:
                pass
        self.head.bind("<Return>", self.toggle, add="+")
        self.head.bind("<space>", self.toggle, add="+")
        self.head.bind("<FocusIn>", lambda e: self.head.configure(highlightbackground=BLUE), add="+")
        self.head.bind("<FocusOut>", lambda e: self.head.configure(highlightbackground=LINE), add="+")

    def set_title(self, title: str, n: int) -> None:
        self.count = n
        self._base = title
        self.label.config(text=title)
        self.count_pill.set_text(str(n))
        self.arrow.config(text="▾" if self.open else "▸")

    def set_summary(self, text: str) -> None:
        self.summary.config(text=text)

    def toggle(self, _evt=None):
        self.open = not self.open
        self.arrow.config(text="▾" if self.open else "▸")
        if self.open:
            self.body.pack(fill="x", pady=(S(8), S(4)), after=self)
        else:
            self.body.pack_forget()
        if self._on_toggle:
            self._on_toggle()
        return "break"


class SectionHeader(tk.Frame):
    """Group heading: neutral title + colored count pill + right-side hint/action."""

    TONES = {
        "action": (RED, RED_SOFT, RED_BORDER),
        "blocked": (SLATE, SLATE_SOFT, LINE),
        "pending": (BLUE, BLUE_SOFT, BLUE_BORDER),
        "done": (GREEN, GREEN_SOFT, GREEN_BORDER),
        "neutral": (SLATE, SLATE_SOFT, LINE),
    }

    def __init__(self, master, title: str, tone: str = "neutral", hint: str = ""):
        super().__init__(master, bg=BG)
        fg, soft, border = self.TONES.get(tone) or self.TONES["neutral"]
        self.title_lbl = tk.Label(self, text=title, bg=BG, fg=TEXT, font=F(14, bold=True))
        self.title_lbl.pack(side="left")
        self.count = Pill(self, text="0", fg=fg, soft=soft, border=border, font=F(11))
        self.count.pack(side="left", padx=(S(8), 0))
        if hint:
            tk.Label(self, text=hint, bg=BG, fg=MUTED, font=F(11)).pack(side="right")

    def set_count(self, n: int) -> None:
        self.count.set_text(str(n))


class ModuleTile(tk.Frame):
    """Fixed-position overview tile: module name + status word + one-liner + one verb."""

    BTN_BY_STATUS = {
        "need_action": ("修复", "tint"),
        "check_suggested": ("修复", "tint"),
        "awaiting_user": ("再查一次", "tint"),
    }

    def __init__(self, master, app: "App", key: str, name: str):
        super().__init__(master, bg=CARD, highlightbackground=LINE,
                         highlightthickness=S(1), bd=0, takefocus=True, cursor="hand2")
        self.key = key
        self.app = app
        self.item: dict = {}
        self._hover = False
        self._focused_border = LINE
        inner = tk.Frame(self, bg=CARD)
        inner.pack(side="left", fill="both", expand=True, padx=S(12), pady=S(10))
        top = tk.Frame(inner, bg=CARD)
        top.pack(fill="x")
        self.name_lbl = tk.Label(top, text=name, bg=CARD, fg=TEXT,
                                 font=F(13, bold=True), anchor="w")
        self.name_lbl.pack(side="left")
        self.word = tk.Label(top, text="", bg=CARD, fg=MUTED,
                             font=F(11, bold=True), anchor="e")
        self.word.pack(side="right", padx=(S(8), 0))
        self.reason = tk.Label(inner, text="", bg=CARD, fg=MUTED, font=F(11),
                               justify="left", anchor="w")
        self.reason.pack(anchor="w", fill="x", pady=(S(4), 0))
        self.act = FlatButton(inner, "", variant="tint", font=F(11, bold=True),
                              padx=S(10), pady=S(3), surface=CARD, command=self._verb)
        for w in (self, inner, top, self.name_lbl, self.word, self.reason):
            w.bind("<Button-1>", self._click, add="+")
            w.bind("<Enter>", self._enter, add="+")
            w.bind("<Leave>", self._leave, add="+")
            try:
                w.configure(cursor="hand2")
            except tk.TclError:
                pass
        self.bind("<Return>", self._click, add="+")
        self.bind("<space>", self._click, add="+")
        self.bind("<FocusIn>", lambda e: self.configure(highlightbackground=BLUE), add="+")
        self.bind("<FocusOut>", lambda e: self.configure(highlightbackground=self._focused_border), add="+")
        self.bind("<Configure>", lambda e: self._sync_wrap(), add="+")

    def _sync_wrap(self) -> None:
        width = self.winfo_width()
        if width <= 1:
            return
        self.reason.configure(wraplength=max(S(120), width - S(2) - S(24)))

    def _enter(self, _evt=None) -> None:
        self._hover = True
        self._paint_border()

    def _leave(self, _evt=None) -> None:
        self._hover = False
        self._paint_border()

    def _paint_border(self) -> None:
        if self._hover and self._focused_border == LINE:
            self.configure(highlightbackground=LINE_STRONG)
        else:
            self.configure(highlightbackground=self._focused_border)

    def _click(self, _evt=None) -> None:
        self.focus_set()
        us = self.item.get("user_status") or "unused"
        if us in ACTION_STATUSES_UI:
            self.app._focus_card(self.key)
        elif us == "blocked":
            self.app._scroll_to(self.app.sec_blocked)
        elif us == "unchecked":
            self.app._pulse_footer()
        else:
            self.app._toggle_evidence(self)
        return "break"

    def _verb(self) -> None:
        us = self.item.get("user_status") or "unused"
        if us == "unchecked":
            self.app._start_full_check()
        elif self.item.get("applicability") == "needs_config":
            self.app.open_settings()
        else:
            self.app._repair_item(self.item)

    def set_busy(self, flag: bool) -> None:
        if self.act.winfo_manager():
            self.act.configure(state="disabled" if flag else "normal")

    def update_item(self, item: dict, busy: bool = False) -> None:
        self.item = item
        us = item.get("user_status") or "unused"
        st = STATUS_STYLE.get(us) or STATUS_STYLE["unused"]
        actionable = us in ACTION_STATUSES_UI
        self._focused_border = st["border"] if actionable else LINE
        self._paint_border()
        dim = us == "unused"
        self.word.configure(text=f"{st['sym']} {st['label']}",
                            fg=FAINT if dim else st["fg"])
        reason_text = item.get("reason_short") or ""
        if len(reason_text) > 52:
            reason_text = reason_text[:52].rstrip("，、（(") + "…"
        self.reason.configure(
            text=reason_text,
            fg=TEXT if us == "need_action" else (FAINT if dim else MUTED),
        )
        self.name_lbl.configure(fg=SLATE if dim else TEXT)
        verb, variant = self.BTN_BY_STATUS.get(us, ("", ""))
        if not verb and item.get("applicability") == "needs_config":
            verb = "打开设置"
            variant = "ghost"
        if verb:
            self.act.set_variant(variant)
            self.act.configure(text=verb,
                               state="disabled" if busy else "normal")
            if not self.act.winfo_manager():
                self.act.pack(side="bottom", anchor="e", pady=(S(7), 0))
        else:
            self.act.pack_forget()
        self.after_idle(self._sync_wrap)


class App(tk.Tk):
    MAX_LOG_ROWS = 800

    def __init__(self):
        super().__init__()
        apply_sharp_fonts(self)
        self.title("网络检修工具")
        self.configure(bg=BG)
        self._apply_window_icon()
        area = primary_work_area()
        screen_w = area[2] if area else self.winfo_screenwidth()
        screen_h = area[3] if area else self.winfo_screenheight()
        left, top = (area[0], area[1]) if area else (0, 0)
        width = min(S(1120), int(screen_w * 0.94))
        height = min(S(790), int(screen_h * 0.90))
        self.geometry(f"{width}x{height}+{left + max(0, (screen_w - width) // 2)}"
                      f"+{top + max(0, (screen_h - height) // 3)}")
        self.minsize(min(S(880), int(screen_w * 0.78)), min(S(600), int(screen_h * 0.72)))
        cfg, changed = roles.ensure_migrated(load_config())
        if changed:
            save_config(cfg)
        self.cfg = cfg
        self.q: queue.Queue = queue.Queue()
        self.busy = False
        self.snap: dict = {}
        self.expanded: set[str] = set()
        self.expanded_pref: dict[str, bool] = {}
        self.tiles: dict[str, "ModuleTile"] = {}
        self.card_by_key: dict[str, ProblemCard] = {}
        self._ev_tile: "ModuleTile | None" = None
        self._full_checked = False
        self._fitted_height = False
        self.log_filter = ""
        self.log_rows: list[tuple[str, str, str]] = []
        self.cards: list[ProblemCard] = []
        self._fix_enabled = False
        self._last_check = ""
        self._net_buttons: list[FlatButton] = []
        self._pending_button: FlatButton | None = None
        self._logo_img = None
        self.view = "home"
        self._views: dict[str, tk.Frame] = {}
        self._view_job = None
        self._task_gen = 0
        self._task_mode = ""
        self._task_key = ""
        self._task_silent = False
        self._task_started = 0.0
        self._task_phases: list[tuple[str, str]] = []
        self._task_phase_keys: set[str] = set()
        self._task_result: dict | None = None
        self._records_return = "home"
        self._scope_buttons: dict[str, FlatButton] = {}
        self._build()
        self.after(200, lambda: self._run("light", screen=False, silent=True))
        self.after(120, self._poll)
        self.bind("<Prior>", lambda e: self._page(-1))
        self.bind("<Next>", lambda e: self._page(1))

    def _apply_window_icon(self) -> None:
        path = asset_path("app.ico")
        if not path:
            return
        try:
            self.iconbitmap(default=str(path))
        except tk.TclError:
            pass

    def _build(self) -> None:
        self._build_header()
        self._build_footer()
        self.view_host = tk.Frame(self, bg=BG)
        self.view_host.pack(fill="both", expand=True)
        self._build_home()
        self._build_task()
        self._build_records()
        self._show_view("home", animate=False)

    def _build_header(self) -> None:
        header = tk.Frame(self, bg=BG)
        header.pack(fill="x", padx=S(24), pady=(S(14), S(10)))
        left = tk.Frame(header, bg=BG)
        left.pack(side="left")
        logo = self._logo_widget(left)
        if logo is not None:
            logo.pack(side="left", padx=(0, S(10)))
        titles = tk.Frame(left, bg=BG)
        titles.pack(side="left")
        tk.Label(titles, text="网络检修", bg=BG, fg=TEXT, font=F(19, bold=True)).pack(anchor="w")
        self.header_sub = tk.Label(titles, text="正在了解当前网络…", bg=BG, fg=MUTED, font=F(12))
        self.header_sub.pack(anchor="w", pady=(S(1), 0))

        right = tk.Frame(header, bg=BG)
        right.pack(side="right")
        self.btn_settings = FlatButton(right, "设置", variant="quiet", font=F(13), padx=S(10),
                                       surface=BG, command=self.open_settings)
        self.btn_settings.pack(side="right")
        scope = tk.Frame(right, bg=BG, highlightbackground=LINE, highlightthickness=1)
        scope.pack(side="right", padx=(0, S(10)))
        for key, text in (("daily", "日常"), ("wifi", "Wi-Fi 直连"),
                          ("campus_direct", "校园网 + FastABC"), ("lab", "校外实验室")):
            btn = FlatButton(scope, text, variant="ghost", font=F(12), padx=S(11), pady=S(4),
                             surface=BG, command=lambda k=key: self._set_scope(k))
            btn.pack(side="left", padx=S(2), pady=S(2))
            self._scope_buttons[key] = btn
        self._sync_scope_buttons()

    def _build_footer(self) -> None:
        self.footer = tk.Frame(self, bg=BG)
        self.footer.pack(side="bottom", fill="x", padx=S(24), pady=(0, S(12)))
        tk.Frame(self.footer, bg=LINE, height=1).pack(fill="x", pady=(0, S(10)))
        bar = tk.Frame(self.footer, bg=BG)
        bar.pack(fill="x")
        self.btn_fix = FlatButton(bar, "检查", variant="primary", font=F(14, bold=True),
                                  padx=S(22), pady=S(8), surface=BG, command=self._primary_action)
        self.btn_fix.pack(side="right")
        self.btn_check = FlatButton(bar, "重新检查", variant="ghost", font=F(13),
                                    padx=S(14), pady=S(8), surface=BG,
                                    command=self._start_full_check)
        self.btn_check.pack(side="right", padx=(0, S(10)))
        self.btn_more = FlatButton(bar, "更多", variant="quiet", font=F(13), padx=S(9), pady=S(8),
                                   surface=BG, command=self._more_menu)
        self.btn_more.pack(side="left", padx=(0, S(2)))
        self.btn_records = FlatButton(bar, "检查记录", variant="quiet", font=F(13),
                                      padx=S(9), pady=S(8), surface=BG,
                                      command=self._show_records)
        self.btn_records.pack(side="left")
        self.busy_lbl = tk.Label(bar, text="", bg=BG, fg=FAINT, font=F(11))
        self.busy_lbl.pack(side="left", padx=(S(14), 0))

    def _build_home(self) -> None:
        home = tk.Frame(self.view_host, bg=BG)
        self._views["home"] = home
        canvas = tk.Canvas(home, bg=BG, highlightthickness=0, borderwidth=0)
        scroll = ttk.Scrollbar(home, orient="vertical", style="Modern.Vertical.TScrollbar",
                               command=canvas.yview)
        inner = tk.Frame(canvas, bg=BG)
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side="left", fill="both", expand=True, padx=(S(24), 0))
        scroll.pack(side="right", fill="y", padx=(S(6), S(14)), pady=(0, S(8)))
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))

        def on_canvas_width(e, _win=win, _cv=canvas):
            w = min(e.width, S(1040))
            _cv.itemconfigure(_win, width=w)
            _cv.coords(_win, max(0, (e.width - w) // 2), 0)
        canvas.bind("<Configure>", on_canvas_width)
        self._home_canvas = canvas
        self._home_scroll = scroll
        self._home_inner = inner
        self._home_win = win

        # -- 网络状态横幅（单行，浅色底，无描边） --------------------------------
        self.net_box = tk.Frame(inner, bg=GREEN_SOFT)
        self.net_box.pack(fill="x")
        body = tk.Frame(self.net_box, bg=GREEN_SOFT)
        body.pack(fill="x", padx=S(16), pady=S(12))
        self.net_glyph = StatusGlyph(body, size=30, bg=GREEN_SOFT)
        self.net_glyph.pack(side="left", anchor="center")
        self.net_actions = tk.Frame(body, bg=GREEN_SOFT)
        self.net_actions.pack(side="right", anchor="center")
        text = tk.Frame(body, bg=GREEN_SOFT)
        text.pack(side="left", fill="x", expand=True, padx=(S(12), S(10)))
        self.net_title = tk.Label(text, text="正在了解当前网络…", bg=GREEN_SOFT, fg=TEXT,
                                  font=F(14, bold=True), justify="left", anchor="w")
        self.net_title.pack(anchor="w")
        self.net_detail = tk.Label(text, text="", bg=GREEN_SOFT, fg=SLATE,
                                   font=F(11), justify="left", anchor="w")
        self.net_detail.pack(anchor="w", pady=(S(1), 0))

        def sync_wrap(_evt=None):
            width = text.winfo_width()
            if width > 1:
                self.net_title.configure(wraplength=max(S(220), width))
                self.net_detail.configure(wraplength=max(S(220), width))
        text.bind("<Configure>", sync_wrap, add="+")

        # -- 检查总览：8 个模块格，位置固定 --------------------------------------
        self.sec_overview = tk.Frame(inner, bg=BG)
        ov_head = SectionHeader(self.sec_overview, "检查总览", tone="neutral")
        ov_head.count.pack_forget()
        ov_head.pack(fill="x", pady=(S(16), S(4)))
        self.tile_board = tk.Frame(self.sec_overview, bg=BG)
        self.tile_board.pack(fill="x")
        for key, label in problemmod.PROBLEMS:
            self.tiles[key] = ModuleTile(self.tile_board, self, key, label)
        self._tile_cols = 0
        self._tile_keys: tuple[str, ...] = ()
        self.tile_board.bind("<Configure>", self._reflow_tiles, add="+")
        self.evidence_bar = tk.Frame(self.sec_overview, bg=BLUE_SOFT,
                                     highlightbackground=BLUE_BORDER, highlightthickness=1)
        self.ev_text = tk.Label(self.evidence_bar, text="", bg=BLUE_SOFT, fg=TEXT,
                                font=F(11), justify="left", anchor="w")
        self.ev_text.pack(fill="x", padx=S(12), pady=S(8))

        # -- 待处理 -------------------------------------------------------------
        self.sec_action = tk.Frame(inner, bg=BG)
        act_head = SectionHeader(self.sec_action, "待处理", tone="action")
        act_head.pack(fill="x", pady=(S(18), S(2)))
        self._act_head = act_head
        self.issue_count = act_head.count
        self.issue_hint = tk.Label(self.sec_action, text="点「修复」并确认后，才会改动系统设置。",
                                   bg=BG, fg=MUTED, font=F(11), anchor="w")
        self.issue_hint.pack(anchor="w", pady=(0, S(4)))
        self.issue_box = tk.Frame(self.sec_action, bg=BG)
        self.issue_box.pack(fill="x")

        # -- 待登录 -------------------------------------------------------------
        self.sec_blocked = tk.Frame(inner, bg=BG)
        blocked_head = SectionHeader(self.sec_blocked, "待登录", tone="blocked",
                                     hint="完成网页登录后自动继续")
        blocked_head.pack(fill="x", pady=(S(16), S(4)))
        self.blocked_count = blocked_head.count
        self.blocked_box = tk.Frame(self.sec_blocked, bg=BG)
        self.blocked_box.pack(fill="x")

        self._bind_wheel_tree(inner, canvas)

    def _build_task(self) -> None:
        view = tk.Frame(self.view_host, bg=BG)
        self._views["task"] = view
        wrap = tk.Frame(view, bg=BG)
        wrap.pack(fill="both", expand=True, padx=S(24), pady=(S(4), S(16)))
        card = tk.Frame(wrap, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        card.pack(fill="both", expand=True)
        inner = tk.Frame(card, bg=CARD)
        inner.pack(fill="both", expand=True, padx=S(26), pady=S(24))

        top = tk.Frame(inner, bg=CARD)
        top.pack(fill="x")
        self.task_orb = TaskOrb(top, size=58, bg=CARD)
        self.task_orb.pack(side="left", anchor="n")
        ttext = tk.Frame(top, bg=CARD)
        ttext.pack(side="left", fill="x", expand=True, padx=(S(16), S(10)))
        self.task_kicker = tk.Label(ttext, text="正在检查", bg=CARD, fg=BLUE,
                                    font=F(11, bold=True), anchor="w")
        self.task_kicker.pack(anchor="w")
        self.task_title = tk.Label(ttext, text="检查网络", bg=CARD, fg=TEXT,
                                   font=F(21, bold=True), anchor="w", justify="left")
        self.task_title.pack(anchor="w", pady=(S(1), 0))
        self.task_sub = tk.Label(ttext, text="", bg=CARD, fg=MUTED, font=F(12),
                                 anchor="w", justify="left")
        self.task_sub.pack(anchor="w", pady=(S(3), 0))
        self.task_badge = Pill(top, text="进行中", fg=BLUE_DARK, soft=BLUE_SOFT,
                               border=BLUE_BORDER, font=F(11))
        self.task_badge.pack(side="right", anchor="n")
        self.task_elapsed = tk.Label(top, text="0 秒", bg=CARD, fg=FAINT, font=F(11))
        self.task_elapsed.pack(side="right", anchor="n", padx=(0, S(10)))

        self.task_bar = ProgressBar(inner, height=6, bg=CARD)
        self.task_bar.pack(fill="x", pady=(S(16), S(12)))

        self.task_activity = tk.Label(inner, text="正在准备…", bg=CARD, fg=MUTED,
                                      font=F(12), anchor="w", justify="left")
        self.task_activity.pack(fill="x")
        self.task_steps_title = tk.Label(inner, text="检查过程", bg=CARD, fg=TEXT,
                                         font=F(12, bold=True), anchor="w")
        self.task_steps_title.pack(anchor="w", pady=(S(14), S(4)))
        self.task_steps = tk.Frame(inner, bg=CARD)
        self.task_steps.pack(fill="x")
        self.task_note = tk.Label(inner, text="请保持窗口打开。通常 5–15 秒。",
                                  bg=CARD, fg=FAINT, font=F(11), anchor="w")
        self.task_note.pack(anchor="w", pady=(S(8), 0))

        self.result_box = tk.Frame(inner, bg=CARD)
        self.result_title = tk.Label(self.result_box, text="", bg=CARD, fg=TEXT,
                                     font=F(15, bold=True), anchor="w", justify="left")
        self.result_title.pack(anchor="w")
        self.result_lines = tk.Label(self.result_box, text="", bg=CARD, fg=MUTED,
                                     font=F(12), anchor="w", justify="left")
        self.result_lines.pack(anchor="w", pady=(S(5), 0))

        self.task_actions = tk.Frame(inner, bg=CARD)
        self.task_actions.pack(fill="x", pady=(S(18), 0))
        self.task_primary = FlatButton(self.task_actions, "回到首页", variant="primary",
                                       font=F(13, bold=True), surface=CARD,
                                       command=lambda: self._show_view("home"))
        self.task_primary.pack(side="right")
        self.task_secondary = FlatButton(self.task_actions, "查看记录", variant="tint",
                                         surface=CARD, command=self._show_records)
        self.task_secondary.pack(side="right", padx=(0, S(8)))
        self.task_tertiary = FlatButton(self.task_actions, "再查一次", variant="quiet",
                                        surface=CARD, command=self._start_full_check)
        self.task_tertiary.pack(side="left")
        self.task_actions.pack_forget()

    def _build_records(self) -> None:
        view = tk.Frame(self.view_host, bg=BG)
        self._views["records"] = view
        head = tk.Frame(view, bg=BG)
        head.pack(fill="x", padx=S(24), pady=(S(6), S(8)))
        FlatButton(head, "← 返回", variant="quiet", font=F(12), padx=S(2), surface=BG,
                   command=self._back_from_records).pack(side="left")
        tk.Label(head, text="检查记录", bg=BG, fg=TEXT, font=F(17, bold=True)).pack(side="left", padx=(S(14), 0))
        FlatButton(head, "清空", variant="danger", font=F(12), padx=S(8), pady=S(4),
                   surface=BG, command=self._clear_log).pack(side="right", padx=(S(8), 0))
        FlatButton(head, "复制", variant="quiet", font=F(12), padx=S(8), pady=S(4),
                   surface=BG, command=self._copy_log).pack(side="right", padx=(0, S(2)))

        sub = tk.Frame(view, bg=BG)
        sub.pack(fill="x", padx=S(24), pady=(0, S(8)))
        self.log_filter_lbl = tk.Label(sub, text="按时间记录每次检查与修改。", bg=BG, fg=MUTED, font=F(11))
        self.log_filter_lbl.pack(side="left")
        self.filter_clear = FlatButton(sub, "显示全部", variant="quiet", font=F(11),
                                       padx=S(6), pady=S(2), surface=BG,
                                       command=self._clear_filter)
        self.filter_clear.pack(side="left", padx=(S(8), 0))
        self.filter_clear.pack_forget()

        card = tk.Frame(view, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        card.pack(fill="both", expand=True, padx=S(24), pady=(0, S(16)))
        self.log_box = tk.Text(card, height=8, bg=CARD, fg=TEXT, relief="flat", bd=0,
                               font=F(12), wrap="word", padx=S(14), pady=S(12),
                               spacing1=S(2), spacing3=S(2), highlightthickness=0,
                               insertbackground=TEXT)
        scroll = ttk.Scrollbar(card, orient="vertical", style="Modern.Vertical.TScrollbar",
                               command=self.log_box.yview)
        self.log_box.configure(yscrollcommand=scroll.set)
        self.log_box.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y", padx=(0, S(4)), pady=S(4))
        self.log_box.tag_configure("time", foreground=FAINT)
        self.log_box.tag_configure("error", foreground=RED)
        self.log_box.tag_configure("body", lmargin1=S(58), lmargin2=S(58), spacing3=S(3))
        self.log_box.tag_configure("body_err", foreground=RED, lmargin1=S(58),
                                   lmargin2=S(58), spacing3=S(3))
        self.log_box.configure(state="disabled")

    def _show_view(self, name: str, animate: bool = True) -> None:
        if name not in self._views:
            return
        if name == "records":
            self._records_return = self.view if self.view != "records" else "home"
        old = self._views.get(self.view)
        new = self._views[name]
        if old is new and animate:
            return
        if self._view_job is not None:
            try:
                self.after_cancel(self._view_job)
            except tk.TclError:
                pass
            self._view_job = None
        for other_name, other_view in self._views.items():
            if other_view is not new:
                other_view.place_forget()
        if name == "home":
            if not self.footer.winfo_manager():
                self.footer.pack(side="bottom", fill="x", padx=S(24), pady=(0, S(12)),
                                 before=self.view_host)
        elif self.footer.winfo_manager():
            self.footer.pack_forget()
        new.place(x=0, y=0, relwidth=1, relheight=1)
        self.view = name
        self._sync_scope_buttons()
        if animate:
            self._animate_view(new)
        if name == "home":
            self.after_idle(self._on_list_inner)
        if name == "records":
            self._render_log()
            self.log_box.see("end")

    def _animate_view(self, view: tk.Frame) -> None:
        offsets = (7, 4, 2, 1, 0)

        def step(i: int) -> None:
            if not view.winfo_exists():
                return
            view.place_configure(y=S(offsets[i]))
            if i + 1 < len(offsets):
                self._view_job = self.after(26, lambda: step(i + 1))
            else:
                self._view_job = None

        step(0)

    def _sync_scope_buttons(self) -> None:
        cfg = getattr(self, "cfg", None) or load_config()
        mode = roles.scope_mode(cfg)
        if not self._scope_buttons:
            return
        for key in ("daily", "wifi", "campus_direct", "lab"):
            self._scope_buttons[key].set_tone(key == mode)
        hints = {
            "wifi": "只用电脑 Wi-Fi 上网，共 1 个检查模块",
            "lab": "网络登录、代理、SSH、Y 盘，共 8 个检查模块",
            "campus_direct": "校园网直连实验室，FastABC 负责外网",
            "daily": "网络登录与代理检查，共 5 个检查模块",
        }
        self.header_sub.config(text=hints.get(mode, hints["daily"]))

    def _set_scope(self, mode: str) -> None:
        if self.busy:
            self._toast("先等当前检查结束")
            return
        cfg = load_config()
        if roles.scope_mode(cfg) == mode:
            return
        cfg["wifi_only"] = mode == "wifi"
        cfg["lab_services_enabled"] = mode in ("lab", "campus_direct")
        cfg["campus_direct"] = mode == "campus_direct"
        cfg["need_campus_with_chatgpt"] = mode == "lab"
        save_config(cfg)
        self.cfg = cfg
        self._sync_scope_buttons()
        names = {"wifi": "Wi-Fi 直连", "lab": "校外实验室", "campus_direct": "校园网 + FastABC", "daily": "日常"}
        self.log(f"已切换到{names.get(mode, mode)}模式")
        self.expanded.clear()
        self._run("light", screen=False, silent=True)

    def _toast(self, text: str) -> None:
        self.busy_lbl.config(text=text)
        self.after(2200, lambda: self.busy_lbl.config(text=self._idle_status()))

    def _back_from_records(self) -> None:
        self._show_view(self._records_return or "home")

    def _clear_filter(self) -> None:
        self.log_filter = ""
        self._render_log()

    def _logo_widget(self, parent):
        path = asset_path("app-256.png")
        if path:
            try:
                image = tk.PhotoImage(file=str(path))
                target = S(36)
                factor = max(1, int(round(image.width() / target)))
                if factor > 1:
                    image = image.subsample(factor)
                self._logo_img = image
                return tk.Label(parent, image=image, bg=BG, bd=0)
            except tk.TclError:
                pass
        holder = tk.Canvas(parent, width=S(36), height=S(36), bg=BG, highlightthickness=0)
        holder.create_rectangle(0, 0, S(36), S(36), fill=BLUE, outline="")
        holder.create_text(S(18), S(18), text="网", fill="#FFFFFF", font=F(16, bold=True))
        return holder

    def _page(self, direction: int) -> str:
        focus = self.focus_get()
        if isinstance(focus, (tk.Entry, tk.Text)):
            return ""
        if self.view == "home":
            self._home_canvas.yview_scroll(direction * 8, "units")
        return "break"

    def _on_list_inner(self, _evt=None) -> None:
        if hasattr(self, "_home_canvas"):
            self._home_canvas.configure(scrollregion=self._home_canvas.bbox("all") or (0, 0, 0, 0))

    def _on_list_canvas(self, evt) -> None:
        if hasattr(self, "_home_win"):
            self._home_canvas.itemconfigure(self._home_win, width=evt.width)

    def _bind_wheel_tree(self, widget: tk.Widget, canvas: tk.Canvas) -> None:
        def wheel(evt):
            step = -1 if evt.delta > 0 else 1
            canvas.yview_scroll(step, "units")
            return "break"

        def walk(w):
            if not getattr(w, "_nrt_wheel", False):
                try:
                    w.bind("<MouseWheel>", wheel, add="+")
                    w._nrt_wheel = True
                except tk.TclError:
                    pass
            for child in w.winfo_children():
                walk(child)

        walk(widget)

    def _more_menu(self) -> None:
        menu = tk.Menu(self, tearoff=0, font=F(12))
        menu.add_command(label="检查记录", command=self._show_records)
        menu.add_command(label="粘贴登录页地址…", command=self._ask_portal_url)
        menu.add_separator()
        if roles.lab_services_enabled(load_config()):
            menu.add_command(label="Codex 界面无法启动…", command=self._codex_ui_help)
        menu.add_command(label="停止后台加速与连接…", command=self._confirm_stop)
        try:
            menu.tk_popup(self.btn_more.winfo_rootx(),
                          self.btn_more.winfo_rooty() + self.btn_more.winfo_height())
        finally:
            menu.grab_release()

    def log(self, msg: str, key: str = "") -> None:
        follow = True
        try:
            follow = float(self.log_box.yview()[1]) >= 0.995
        except Exception:
            follow = True
        row = (_now(), key, msg)
        self.log_rows.append(row)
        if len(self.log_rows) > self.MAX_LOG_ROWS:
            del self.log_rows[: len(self.log_rows) - self.MAX_LOG_ROWS]
        if self.log_filter and key and key != self.log_filter:
            return
        self.log_box.configure(state="normal")
        self.log_box.insert("end", f"{row[0]}  ", ("time",))
        tag = ("error",) if "错误" in msg else ()
        self.log_box.insert("end", msg + "\n", tag)
        if follow:
            self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _render_log(self) -> None:
        follow = True
        try:
            follow = float(self.log_box.yview()[1]) >= 0.995
        except Exception:
            follow = True
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        for ts, key, msg in self.log_rows:
            if self.log_filter and key and key != self.log_filter:
                continue
            self.log_box.insert("end", f"{ts}  ", ("time",))
            tag = ("body_err",) if "错误" in msg else ("body",)
            self.log_box.insert("end", msg + "\n", tag)
        if follow:
            self.log_box.see("end")
        self.log_box.configure(state="disabled")
        if self.log_filter:
            label = dict(problemmod.PROBLEMS).get(self.log_filter, self.log_filter)
            self.log_filter_lbl.config(text=f"仅看「{label}」")
            self.filter_clear.pack(side="left", padx=(S(8), 0))
        else:
            self.log_filter_lbl.config(text="按时间记录每次检查与修改。")
            self.filter_clear.pack_forget()

    def _clear_log(self) -> None:
        if not messagebox.askokcancel("清空记录", "将删除当前窗口里的全部检查记录，且无法恢复。"):
            return
        self.log_rows.clear()
        self.log_filter = ""
        self._render_log()
        self._toast("记录已清空")

    def _copy_log(self) -> None:
        text = "\n".join(f"{t}  {m}" for t, k, m in self.log_rows
                         if not self.log_filter or not k or k == self.log_filter)
        self.clipboard_clear()
        self.clipboard_append(text)
        self._toast("记录已复制")

    def _show_records(self, key: str = "") -> None:
        if key:
            self.log_filter = key
        self._show_view("records")
        self._render_log()
        self.log_box.see("end")

    def _toggle_log(self) -> None:
        if self.view == "records":
            self._back_from_records()
        else:
            self._show_records()

    def _idle_status(self) -> str:
        if self.busy:
            return "正在执行…"
        return f"上次检查 {self._last_check}" if self._last_check else "还没检查"

    def _set_busy(self, flag: bool) -> None:
        self.busy = flag
        state = "disabled" if flag else "normal"
        self.btn_fix.configure(state="disabled" if flag or not self._fix_enabled else "normal")
        for button in (self.btn_check, self.btn_more, self.btn_records,
                       self.btn_settings, *self._scope_buttons.values()):
            button.configure(state=state)
        if self._pending_button is not None:
            self._pending_button.configure(state=state)
        for button in self._net_buttons:
            if button.winfo_exists():
                button.configure(state=state)
        for card in self.cards:
            if card.winfo_exists():
                card.set_busy(flag)
        for tile in self.tiles.values():
            try:
                tile.set_busy(flag)
            except tk.TclError:
                pass
        self.busy_lbl.config(text="正在执行…" if flag else self._idle_status())

    def _run(self, mode: str, key: str | None = None, extra: str | None = None,
             screen: bool = True, silent: bool = False) -> None:
        if self.busy:
            return
        self._task_gen += 1
        gen = self._task_gen
        self._task_mode = mode
        self._task_key = key or ""
        self._task_silent = silent or not screen
        self._task_result = None
        self._task_phases = []
        self._task_phase_keys = set()
        self._task_started = time.monotonic()
        cfg = load_config()
        self.cfg = cfg
        if not self._task_silent:
            self._prepare_task_view(mode, key or "")
            self._show_view("task")
        self._set_busy(True)
        if not self._task_silent:
            self.after_idle(self.task_bar.start)
            self.task_orb.working()
            self._tick_elapsed()
        log_key = "cafe" if mode == "portal_url" else (key or "")
        current_snap = self.snap if self.snap else None

        def work():
            def lg(m: str) -> None:
                self.q.put(("log", (m, log_key, gen)))

            try:
                if mode == "light":
                    snap = engine.lightweight_check(cfg, lg)
                elif mode == "diagnose":
                    snap = engine.snapshot(cfg, lg)
                elif mode == "repair":
                    snap = engine.repair_all(cfg, lg, current_snap=current_snap)
                elif mode == "one":
                    snap = engine.repair_one(cfg, key or "", lg, current_snap=current_snap)
                elif mode == "portal_url":
                    snap = engine.apply_user_portal(cfg, extra or "", lg)
                else:
                    engine.stop_all(cfg, lg)
                    snap = engine.snapshot(cfg, lg)
                self.q.put(("done", (snap, gen, None)))
            except Exception as exc:
                lg(f"错误: {exc}")
                self.q.put(("done", (None, gen, str(exc))))

        threading.Thread(target=work, daemon=True).start()

    def _poll(self) -> None:
        try:
            while True:
                try:
                    kind, payload = self.q.get_nowait()
                except queue.Empty:
                    break
                if kind == "log":
                    msg, key, gen = payload
                    self.log(msg, key)
                    if gen == self._task_gen and self.busy:
                        self._task_log(msg)
                elif kind == "done":
                    snap, gen, error = payload
                    if gen == self._task_gen:
                        self._finish_task(snap, error)
        except Exception as exc:
            self.log(f"错误: 界面刷新失败（{type(exc).__name__}）")
            self._set_busy(False)
        finally:
            self.after(120, self._poll)

    def _tick_elapsed(self) -> None:
        if not self.busy or not getattr(self, "task_elapsed", None):
            return
        if self.view == "task":
            seconds = int(max(0, time.monotonic() - self._task_started))
            self.task_elapsed.config(text=f"{seconds} 秒")
        self.after(1000, self._tick_elapsed)

    def _prepare_task_view(self, mode: str, key: str) -> None:
        summary = self.snap.get("network_summary") or {}
        cap = (self.snap.get("captive_info") or {})
        portal = (summary.get("kind") == "need_login" or cap.get("needs_release")
                  or cap.get("awaiting_user_login"))
        if mode == "light":
            kicker, title, sub = "正在检查", "正在确认能不能上网", "只读检查，不会改动系统设置。"
        elif mode in ("repair", "one", "portal_url") and (portal or key == "cafe"):
            kicker, title, sub = "正在处理", "清理挡住登录页的配置", "完成后请在浏览器里完成验证。"
        elif mode in ("repair", "one"):
            label = dict(problemmod.PROBLEMS).get(key, "需要处理的问题")
            kicker = "正在修复"
            title = f"正在处理：{label}" if key else "按顺序处理问题"
            sub = "完成后会自动复查，通常 10 秒内结束。"
        elif mode == "stop":
            kicker, title, sub = "正在停止", "停止后台加速与连接", "FastABC 客户端会保持运行。"
        else:
            kicker, title, sub = "正在完整检查", "逐项确认网络和连接", "只读检查，不会改动系统设置。"
        self.task_kicker.config(text=kicker, fg=BLUE)
        self.task_title.config(text=title)
        self.task_sub.config(text=sub)
        self.task_badge.set_style(BLUE_DARK, BLUE_SOFT, BLUE_BORDER)
        self.task_badge.set_text("进行中")
        self.task_elapsed.config(text="0 秒")
        self.task_activity.config(text="正在准备…", fg=MUTED)
        self.task_note.config(text="请保持窗口打开。通常 5–15 秒。")
        self.task_steps_title.config(text="检查过程" if mode != "repair" else "处理过程")
        for child in list(self.task_steps.winfo_children()):
            child.destroy()
        self.result_box.pack_forget()
        self.task_actions.pack_forget()
        self.task_tertiary.pack_forget()
        self.task_orb.stop()
        self.task_orb.working()

    def _task_log(self, msg: str) -> None:
        if not msg.strip():
            return
        clean = msg.strip()
        if clean.startswith("[耗时]"):
            phase = clean.removeprefix("[耗时]").split("：", 1)[0].strip()
            self._add_step(phase, "ok")
            self.task_activity.config(text=f"完成：{phase}")
            return
        if clean.startswith("——"):
            phase = clean.strip("— ").strip()
            self._mark_working_done()
            self._add_step(phase, "work")
            self.task_activity.config(text=phase)
            return
        if len(clean) > 120:
            clean = clean[:118] + "…"
        self.task_activity.config(text=clean)

    def _add_step(self, text: str, state: str) -> None:
        key = text.strip()
        if not key or key in self._task_phase_keys:
            return
        self._task_phase_keys.add(key)
        row = tk.Frame(self.task_steps, bg=CARD)
        row.pack(fill="x", pady=(0, S(3)))
        sym = "✓" if state == "ok" else "●"
        color = GREEN if state == "ok" else BLUE
        mark = tk.Label(row, text=sym, bg=CARD, fg=color, font=F(12, bold=True), width=2)
        mark.pack(side="left")
        label = tk.Label(row, text=key, bg=CARD, fg=TEXT if state == "work" else MUTED,
                         font=F(12), anchor="w")
        label.pack(side="left", fill="x", expand=True)
        row._state = state
        rows = self.task_steps.winfo_children()
        if len(rows) > 9:
            rows[0].destroy()
        self.after_idle(self._on_list_inner)

    def _mark_working_done(self) -> None:
        for row in self.task_steps.winfo_children():
            if getattr(row, "_state", "") == "work":
                for child in row.winfo_children()[:1]:
                    child.configure(text="✓", fg=GREEN)
                for child in row.winfo_children()[1:]:
                    child.configure(fg=MUTED)
                row._state = "ok"

    def _finish_task(self, snap: dict | None, error: str | None) -> None:
        self.task_bar.stop()
        self.task_orb.stop()
        self._mark_working_done()
        if snap:
            try:
                self._apply_snap(snap)
            except Exception as exc:
                self.log(f"错误: 结果刷新失败（{type(exc).__name__}: {exc}）")
                self._set_busy(False)
                return
        self._set_busy(False)
        if self._task_silent:
            if error:
                self._toast("基础检查没完成，点「重新检查」再试")
            return
        if error:
            self._show_task_result("fail", "没有完成", "这次没有跑完，可以再试一次。",
                                   f"原因：{error}")
            return

        summary = (self.snap or {}).get("network_summary") or {}
        info = (self.snap or {}).get("captive_info") or {}
        items = [p for p in ((self.snap or {}).get("problems") or []) if p.get("visible", True)]
        need = [p for p in items if p.get("user_status") in ("need_action", "check_suggested")]
        pending = [p for p in items if p.get("user_status") == "unchecked"]
        awaiting_cafe = any(p.get("key") == "cafe" and p.get("user_status") == "awaiting_user"
                            for p in items)
        kind = summary.get("kind") or ""
        login_pending = (kind == "need_login" or info.get("awaiting_user_login")
                         or info.get("needs_release") or awaiting_cafe)
        if login_pending:
            portal_url = info.get("portal_url") or ""
            if info.get("login_page_ok") or portal_url:
                title = "登录页已打开"
                line = "请在浏览器完成验证。登录好了以后，点下面的按钮再查一次。"
            else:
                title = "挡登录页的配置已清理"
                line = "请自己打开浏览器完成验证；完成后点下面的按钮再查一次。"
            self._show_task_result(
                "warn", title, line,
                "Wi-Fi 直连模式下不会连接 VPN 或 FastABC。"
                if roles.wifi_only(load_config())
                else "登录完成前，FastABC 和服务器连接会先跳过。",
            )
            self.task_tertiary.configure(text="登录好了，再查一次",
                                         command=lambda: self._run("light", screen=True))
            self.task_tertiary.pack(side="left")
            return

        if need:
            if self._task_mode == "one":
                target = next((p for p in items if p.get("key") == self._task_key), None)
                if target and target.get("user_status") in ("need_action", "check_suggested"):
                    self._show_task_result(
                        "warn",
                        f"{target.get('label')} 还没通过",
                        target.get("reason_short") or "修复已经执行，但复查仍未通过。",
                        "回到首页点开这一项可以看证据；也可以查看检查记录。",
                    )
                    self.task_tertiary.configure(
                        text="再试一次",
                        command=lambda: self._run("one", key=self._task_key, screen=True),
                    )
                    self.task_tertiary.pack(side="left")
                    return
            names = "、".join((p.get("label") or "") for p in need[:3])
            more = f" 等 {len(need)} 项" if len(need) > 3 else ""
            self._show_task_result("warn", "还有需要处理的项目",
                                   f"{names}{more} 还没通过。可以回首页单独修复。",
                                   "这次没有改动它们的设置。")
            self.task_tertiary.configure(text="再查一次", command=self._start_full_check)
            self.task_tertiary.pack(side="left")
            return
        if pending:
            self._show_task_result("warn", "检查完成，还有项目没查",
                                   f"还有 {len(pending)} 项没有检查。",
                                   "点「继续检查」把剩下的项目查完。")
            self.task_tertiary.configure(text="继续检查", command=self._start_full_check)
            self.task_tertiary.pack(side="left")
            return

        if self._task_mode == "one":
            label = dict(problemmod.PROBLEMS).get(self._task_key, "这一项")
            title = f"{label} 已处理"
            line = "复查已通过，没有留下需要继续处理的问题。"
        elif self._task_mode == "stop":
            title = "后台连接已停止"
            line = "Codex 隧道、本机转发和失效代理已停；FastABC 客户端保持运行。"
        elif self._task_mode in ("repair", "portal_url"):
            title = "已经处理好了"
            line = "当前检查到的项目都正常。"
        else:
            title = "检查完成，一切正常"
            line = ("电脑 Wi-Fi 上网正常，不需要 VPN 或校园网。"
                    if roles.wifi_only(load_config())
                    else "网络、FastABC 和需要用的项目都正常。")
        self._show_task_result("ok", title, line,
                               "改过的设置会留在「检查记录」里。")
        self.task_tertiary.configure(text="再查一次", command=self._start_full_check)
        self.task_tertiary.pack(side="left")

    def _show_task_result(self, state: str, title: str, line: str, note: str = "") -> None:
        self.task_orb.result(state)
        ok = state == "ok"
        warn = state == "warn"
        color = GREEN if ok else (YELLOW if warn else RED)
        soft = GREEN_SOFT if ok else (YELLOW_SOFT if warn else RED_SOFT)
        border = GREEN_BORDER if ok else (YELLOW_BORDER if warn else RED_BORDER)
        label = "完成" if ok else ("需要你操作" if warn else "失败")
        self.task_badge.set_style(color, soft, border)
        self.task_badge.set_text(label)
        self.task_kicker.config(text="结果", fg=color)
        self.task_title.config(text=title)
        self.task_sub.config(text=line)
        self.task_activity.config(text="")
        self.task_note.config(text=note)
        self.task_bar.finish(ok)
        self.result_box.pack_forget()
        self.task_actions.pack(fill="x", pady=(S(16), 0))
        self.task_primary.configure(text="回到首页", command=lambda: self._show_view("home"))

    def _visible_items(self) -> list[dict]:
        return [p for p in (self.snap.get("problems") or []) if p.get("visible", True)]

    def _fallback_item(self, key: str) -> dict:
        return {
            "key": key,
            "label": dict(problemmod.PROBLEMS).get(key, key),
            "title": dict(problemmod.PROBLEMS).get(key, key),
            "user_status": "unused",
            "applicability": "off",
            "reason_short": "未启用，本次不涉及。",
            "actionable": False,
            "visible": False,
            "evidence": [],
        }

    def _tile_visible_keys(self) -> tuple[str, ...]:
        if not self.snap:
            return tuple(key for key, _ in problemmod.PROBLEMS)
        visible = {p.get("key") for p in (self.snap.get("problems") or []) if p.get("visible", True)}
        return tuple(key for key, _ in problemmod.PROBLEMS if key in visible)

    def _reflow_tiles(self, _evt=None, *, force: bool = False) -> None:
        w = self.tile_board.winfo_width()
        if w <= 1:
            return
        keys = self._tile_visible_keys()
        if not keys:
            for tile in self.tiles.values():
                tile.grid_forget()
            self._tile_cols = 0
            self._tile_keys = ()
            return
        base_cols = 4 if w >= S(760) else 2
        cols = max(1, min(base_cols, len(keys)))
        if not force and cols == self._tile_cols and keys == self._tile_keys:
            return
        self._tile_cols = cols
        self._tile_keys = keys
        for key, tile in self.tiles.items():
            if key not in keys:
                tile.grid_forget()
        for i, key in enumerate(keys):
            tile = self.tiles.get(key)
            if tile is None:
                continue
            tile.grid(row=i // cols, column=i % cols, sticky="nsew",
                      padx=(0 if i % cols == 0 else S(8), 0),
                      pady=(0 if i < cols else S(8), 0))
        for c in range(4):
            self.tile_board.columnconfigure(c, weight=1 if c < cols else 0,
                                            uniform="tile" if c < cols else "")

    def _scroll_to(self, widget: tk.Widget, pad: int = 12) -> None:
        try:
            canvas = self._home_canvas
            inner = self._home_inner
            canvas.update_idletasks()
            content_h = inner.winfo_height()
            if content_h <= 1 or canvas.winfo_height() <= 1:
                return
            y = widget.winfo_rooty() - inner.winfo_rooty()
            canvas.yview_moveto(max(0.0, (y - S(pad)) / content_h))
        except tk.TclError:
            pass

    def _focus_card(self, key: str) -> None:
        card = self.card_by_key.get(key)
        if card is None or not card.winfo_exists():
            return
        self.expanded_pref[key] = True
        card.set_expanded(True)
        self._scroll_to(card)
        card.focus_set()

    def _toggle_evidence(self, tile) -> None:
        if self._ev_tile is tile:
            self.evidence_bar.pack_forget()
            self._ev_tile = None
            self._on_list_inner()
            return
        if self._ev_tile is not None and self._ev_tile.winfo_exists():
            self._ev_tile.configure(highlightbackground=self._ev_tile._focused_border)
        item = tile.item
        evidence = [e for e in (item.get("evidence") or []) if e][:3]
        text = "；".join(evidence) or item.get("next_action") or item.get("reason_short") or ""
        name = tile.name_lbl.cget("text")
        self.ev_text.configure(
            text=f"{name}：{text}" if text else f"{name}：本轮检查未留下细节。",
            wraplength=max(S(320), self.sec_overview.winfo_width() - S(28)),
        )
        self.evidence_bar.pack(fill="x", pady=(S(8), 0), after=self.tile_board)
        tile.configure(highlightbackground=BLUE_BORDER)
        self._ev_tile = tile
        self._on_list_inner()

    def _relayout_sections(self, visible: dict) -> None:
        secs = (self.net_box, self.sec_overview, self.sec_action, self.sec_blocked)
        for sec in secs:
            try:
                sec.pack_forget()
            except tk.TclError:
                pass
        for sec in secs:
            if visible.get(sec, False):
                try:
                    sec.pack(fill="x")
                except tk.TclError:
                    pass
        self.evidence_bar.pack_forget()
        if self._ev_tile is not None:
            self.evidence_bar.pack(fill="x", pady=(S(8), 0), after=self.tile_board)

    def _apply_snap(self, snap: dict) -> None:
        self.snap = snap
        self._last_check = _now()
        all_items = snap.get("problems") or []
        items = [p for p in all_items if p.get("visible", True)]
        by_key = {p.get("key"): p for p in all_items}
        primary = [p for p in items if p.get("user_status") in ACTION_STATUSES_UI
                   or p.get("applicability") == "needs_config"]
        blocked = [p for p in items if p.get("user_status") == "blocked"]
        pending = [p for p in items if p.get("user_status") == "unchecked"]
        summary = snap.get("network_summary") or {}
        kind = summary.get("kind") or ""

        self._render_net(snap)

        # 模块总览：只显示当前模式相关的格子
        for key, tile in self.tiles.items():
            tile.update_item(by_key.get(key) or self._fallback_item(key), busy=self.busy)
        self._reflow_tiles(force=True)

        # 待处理卡片：默认展开，用户手动收起的除外
        for child in list(self.issue_box.winfo_children()):
            child.destroy()
        self.cards.clear()
        self.card_by_key.clear()
        auto_expand = len(primary) <= 3
        for item in primary:
            key = item.get("key") or ""
            card = ProblemCard(self.issue_box, self._repair_item, self._tech_item,
                               self._card_expand, self._extra_item)
            card.pack(fill="x", pady=(0, S(8)))
            if key in self.expanded_pref:
                exp = self.expanded_pref[key]
            else:
                exp = auto_expand
            card.update_item(item, expanded=exp)
            card.set_busy(self.busy)
            self.cards.append(card)
            self.card_by_key[key] = card
        has_red = any(p.get("user_status") == "need_action" for p in primary)
        self.issue_count.set_style(*((RED, RED_SOFT, RED_BORDER) if has_red
                                     else (YELLOW, YELLOW_SOFT, YELLOW_BORDER)))
        self.issue_count.set_text(str(len(primary)))

        self._render_blocked(blocked)
        self.blocked_count.set_text(str(len(blocked)))

        visible = {
            self.net_box: True,
            self.sec_overview: bool(self._tile_visible_keys()),
            self.sec_action: bool(primary),
            self.sec_blocked: bool(blocked),
        }
        self._relayout_sections(visible)

        n = len(problemmod.actionable_keys(all_items))
        awaiting = any(p.get("key") == "cafe" and p.get("user_status") == "awaiting_user"
                       for p in items)
        setup_needed = [p for p in items if p.get("applicability") == "needs_config"]
        if awaiting:
            self._primary_kind = "awaiting"
            self.btn_fix.configure(text="登录后重新检查")
        elif kind == "need_login":
            self._primary_kind = "portal"
            self.btn_fix.configure(text="打开登录页")
        elif n:
            self._primary_kind = "repair"
            self.btn_fix.configure(text=f"修复 {n} 项")
        elif setup_needed:
            self._primary_kind = "setup"
            self.btn_fix.configure(text="打开设置")
        elif pending or (snap.get("light") and kind == "online"):
            self._primary_kind = "check"
            if not self._full_checked:
                self.btn_fix.configure(text=f"检查剩余 {len(pending)} 项" if pending else "开始检查")
            else:
                self.btn_fix.configure(text="重新检查")
        else:
            self._primary_kind = "check"
            self.btn_fix.configure(text="再查一次")
        self._fix_enabled = True
        self.btn_fix.configure(state="disabled" if self.busy else "normal")
        if self._primary_kind in ("portal", "repair", "awaiting", "setup"):
            if not self.btn_check.winfo_manager():
                self.btn_check.pack(side="right", padx=(0, S(10)))
            self.btn_check.configure(text="重新检查")
        else:
            self.btn_check.pack_forget()
        self.busy_lbl.config(text=self._idle_status())
        self.after_idle(self._finish_list_layout)

    def _finish_list_layout(self) -> None:
        self._on_list_inner()
        self._bind_wheel_tree(self._home_inner, self._home_canvas)
        self._fit_window_height()
        self.after(280, self._fit_window_height)

    def _fit_window_height(self) -> None:
        try:
            canvas = self._home_canvas
            content_h = self._home_inner.winfo_reqheight()
            view_h = canvas.winfo_height()
            if content_h <= view_h + S(4):
                if self._home_scroll.winfo_manager():
                    self._home_scroll.pack_forget()
            elif not self._home_scroll.winfo_manager():
                self._home_scroll.pack(side="right", fill="y", padx=(S(6), S(14)), pady=(0, S(8)))
        except Exception:
            pass
        if not self.snap:
            return
        try:
            self.update_idletasks()
            content_h = self._home_inner.winfo_reqheight()
            chrome = self.winfo_height() - self._home_canvas.winfo_height()
            want = content_h + chrome + S(4)
            limit = int(self.winfo_screenheight() * 0.9)
            if not self._fitted_height:
                self._fitted_height = True
                if want > S(400):
                    self.geometry(f"{self.winfo_width()}x{min(want, limit)}")
            elif self.winfo_height() < want <= limit:
                self.geometry(f"{self.winfo_width()}x{want}")
        except Exception:
            pass

    def _render_blocked(self, blocked: list[dict]) -> None:
        for child in list(self.blocked_box.winfo_children()):
            child.destroy()
        if not blocked:
            return
        card = tk.Frame(self.blocked_box, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        card.pack(fill="x")
        for index, item in enumerate(blocked):
            if index:
                tk.Frame(card, bg=BG_SOFT, height=1).pack(fill="x")
            row = tk.Frame(card, bg=CARD)
            row.pack(fill="x", padx=S(14), pady=S(9))
            tk.Label(row, text="‖", bg=CARD, fg=SLATE, font=F(12, bold=True)).pack(side="left")
            text_box = tk.Frame(row, bg=CARD)
            text_box.pack(side="left", fill="x", expand=True, padx=(S(10), 0))
            tk.Label(text_box, text=item.get("label") or "", bg=CARD, fg=TEXT,
                     font=F(12, bold=True), anchor="w").pack(anchor="w")
            tk.Label(text_box, text=item.get("reason_short") or "", bg=CARD, fg=MUTED,
                     font=F(11), anchor="w", justify="left").pack(anchor="w", pady=(S(1), 0))

    def _clear_net_actions(self) -> None:
        for child in list(self.net_actions.winfo_children()):
            child.destroy()
        self._net_buttons.clear()

    def _net_btn(self, text: str, cmd, quiet: bool = False) -> None:
        button = FlatButton(
            self.net_actions, text=text, variant="quiet" if quiet else "tint",
            font=F(11), padx=S(9), pady=S(4), surface=CARD, command=cmd,
        )
        button.pack(side="left", padx=(0, S(6)))
        if self.busy:
            button.configure(state="disabled")
        self._net_buttons.append(button)

    def _pulse_footer(self) -> None:
        btn = self.btn_fix
        try:
            state = btn.cget("state")
        except tk.TclError:
            return
        if state == "disabled":
            return

        def flash(i):
            if not btn.winfo_exists():
                return
            btn.configure(highlightbackground=BLUE_DARK if i % 2 == 0 else BG)
            if i < 5:
                btn.after(220, lambda: flash(i + 1))
            else:
                btn.configure(highlightbackground=BG)

        flash(0)

    def _render_net(self, snap: dict) -> None:
        summary = snap.get("network_summary") or {}
        kind = summary.get("kind") or ""
        ssid = summary.get("ssid") or ""
        themes = {
            "online": (GREEN, GREEN_SOFT, "#166534"),
            "need_login": (YELLOW, YELLOW_SOFT, "#92400E"),
            "offline": (RED, RED_SOFT, RED),
            "unknown": (SLATE, SLATE_SOFT, TEXT),
        }
        fg, soft, title_fg = themes.get(kind, (BLUE, BLUE_SOFT, TEXT))
        for widget in (self.net_box, self.net_glyph.master, self.net_glyph,
                       self.net_title, self.net_detail, self.net_actions):
            try:
                widget.configure(bg=soft)
            except tk.TclError:
                pass
        self.net_glyph.set_kind(kind or "unknown", soft)
        titles = {
            "online": "网络已连接",
            "need_login": "先登录 Wi-Fi",
            "offline": "没连上网络",
            "unknown": "状态不确定",
        }
        self.net_title.config(text=titles.get(kind, "网络状态"), fg=title_fg)
        info = snap.get("captive_info") or {}
        if kind == "online":
            detail = f"{ssid or '当前网络'} · 能打开外网网页" if ssid else "能打开外网网页"
        elif kind == "need_login":
            if info.get("awaiting_user_login"):
                detail = "挡登录页的配置已处理，请在浏览器完成验证。"
            elif ssid:
                detail = f"{ssid} 需要先完成网页登录。"
            else:
                detail = "当前网络需要先完成网页登录。"
        elif kind == "offline":
            detail = summary.get("detail") or "请先连接 Wi-Fi 或网线。"
        else:
            detail = "还不能判断是否需要登录；不会自动清理代理。"
        self.net_detail.config(text=detail)
        self._clear_net_actions()
        portal_url = info.get("portal_url") or ""
        if kind == "need_login":
            if portal_url:
                self._net_btn("打开登录页", self._open_portal, quiet=False)
            self._net_btn("粘贴登录页地址", self._ask_portal_url, quiet=True)
        elif kind == "unknown":
            self._net_btn("粘贴登录页地址", self._ask_portal_url, quiet=True)
        if self._net_buttons:
            self.net_actions.pack(side="right", anchor="center")
        else:
            self.net_actions.pack_forget()

    def _render_net_loading(self) -> None:
        for widget in (self.net_box, self.net_glyph.master, self.net_glyph,
                       self.net_title, self.net_detail, self.net_actions):
            try:
                widget.configure(bg=SLATE_SOFT)
            except tk.TclError:
                pass
        self.net_glyph.loading(SLATE_SOFT)
        self.net_title.config(text="正在了解当前网络…", fg=TEXT)
        self.net_detail.config(text="只读检查，不会修改系统设置。")
        self._clear_net_actions()
        self.net_actions.pack_forget()

    def _open_portal(self) -> None:
        info = (self.snap or {}).get("captive_info") or {}
        url = info.get("portal_url") or ""
        if not url:
            self._toast("还没有找到登录页，先点「处理网页登录」")
            return
        try:
            webbrowser.open(url)
            self.log(f"已在浏览器打开登录页：{url}")
        except Exception as exc:
            self.log(f"错误: 无法打开浏览器（{exc}）")

    def _primary_action(self) -> None:
        kind = getattr(self, "_primary_kind", "check")
        if kind == "awaiting":
            self._run("light", screen=True)
        elif kind == "setup":
            self.open_settings()
        elif kind in ("portal", "repair"):
            self._one_click()
        else:
            self._start_full_check()

    def _start_full_check(self) -> None:
        if self.busy:
            return
        self._full_checked = True
        self._run("diagnose", screen=True)

    def _card_expand(self, key: str, flag: bool) -> None:
        if flag:
            self.expanded.add(key)
        else:
            self.expanded.discard(key)
        self.expanded_pref[key] = flag
        self.after(10, self._on_list_inner)

    def _tech_item(self, item: dict) -> None:
        key = item.get("key") or ""
        self.log_filter = key
        self._show_records()
        self.log(f"查看「{item.get('label')}」的详细说明", key)

    def _extra_item(self, item: dict) -> None:
        if (item.get("key") or "") == "cafe":
            self._ask_portal_url()
        elif (item.get("key") or "") == "codex":
            self._codex_login_help()

    def _dialog(self, title: str, width: int, height: int):
        win = tk.Toplevel(self)
        win.withdraw()
        win.title(title)
        win.configure(bg=BG)
        win.transient(self)
        win.bind("<Escape>", lambda e: win.destroy())
        icon = asset_path("app.ico")
        if icon:
            try:
                win.iconbitmap(str(icon))
            except tk.TclError:
                pass
        area = primary_work_area()
        screen_w = area[2] if area else self.winfo_screenwidth()
        screen_h = area[3] if area else self.winfo_screenheight()
        left, top = (area[0], area[1]) if area else (0, 0)
        width = min(S(width), int(screen_w * 0.92))
        height = min(S(height), int(screen_h * 0.86))
        x = self.winfo_rootx() + max(0, (self.winfo_width() - width) // 2)
        y = self.winfo_rooty() + max(0, (self.winfo_height() - height) // 3)
        x = max(left, min(x, left + screen_w - width))
        y = max(top, min(y, top + screen_h - height))
        win.geometry(f"{width}x{height}+{x}+{y}")
        win.minsize(min(S(480), width), min(S(360), height))
        win.deiconify()
        return win

    def _dialog_header(self, win, title: str, subtitle: str):
        frame = tk.Frame(win, bg=BG)
        frame.pack(fill="x", padx=S(22), pady=(S(20), S(10)))
        if title:
            tk.Label(frame, text=title, bg=BG, fg=TEXT, font=F(18, bold=True),
                     anchor="w").pack(anchor="w")
        hint = tk.Label(frame, text=subtitle, bg=BG, fg=MUTED, font=F(13), justify="left", anchor="w")
        hint.pack(anchor="w", fill="x", pady=((S(4), 0) if title else (0, 0)))
        frame.bind("<Configure>", lambda e, lbl=hint: lbl.configure(wraplength=max(S(260), e.width)), add="+")
        return frame

    def _codex_ui_help(self) -> None:
        if self.busy:
            messagebox.showinfo("Codex 界面检查", "请等当前检查结束后再打开此工具。")
            return
        from engine import codex_ide

        win = self._dialog("VS Code 远程 Codex 界面检查", 900, 660)
        self._dialog_header(
            win, "Codex 界面无法启动",
            "先只读检查。选择「停止 Codex 并修复」会中断当前 SSH 用户的 Codex 任务，不停止其他服务。",
        )
        card = tk.Frame(win, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        card.pack(fill="both", expand=True, padx=S(22), pady=(0, S(12)))
        box = tk.Text(card, wrap="word", bg=CARD, fg=TEXT, font=F(13), relief="flat", bd=0,
                      padx=S(14), pady=S(12), spacing1=S(2), spacing3=S(2),
                      highlightthickness=0)
        scroll = ttk.Scrollbar(card, orient="vertical", style="Modern.Vertical.TScrollbar", command=box.yview)
        box.configure(yscrollcommand=scroll.set)
        box.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y", padx=(0, S(4)), pady=S(4))
        events = queue.Queue()
        last_report = {}
        buttons: list[FlatButton] = []

        def show(text):
            box.configure(state="normal")
            box.delete('1.0', 'end')
            box.insert('1.0', text)
            box.configure(state="disabled")

        def start(mode):
            if self.busy:
                return
            cfg = load_config()
            account = (last_report.get('remote') or {}).get('login_user')
            uid = (last_report.get('remote') or {}).get('login_uid')
            if mode == 'remote' and not account:
                messagebox.showinfo('先确认服务器账号', '请先只读检查，确认实际登录用户名后再修复。', parent=win)
                return
            if mode == 'remote' and not messagebox.askokcancel(
                '停止 Codex 会话并修复',
                f'SSH 目标：{ssh_target(cfg)}\n'
                f'本次只处理服务器账号 {account}（UID {uid}）所属的 Codex 进程。\n'
                '核对账号和进程身份，确认退出后直接覆盖安装扩展，不创建备份。\n\n'
                '这些 Codex 进程正在执行的任务会被中断。\n'
                '不会停止其他用户进程、SSH、代理隧道或 VS Code Server。\n'
                '进程无法确认或未能退出时，不继续安装。\n\n是否执行？', parent=win
            ):
                return
            self._set_busy(True)
            for button in buttons:
                button.configure(state="disabled")
            show('正在检查…' if mode == 'check' else '正在执行…')

            def worker():
                def log(message):
                    self.q.put(('log', (message, 'codex')))
                try:
                    if mode == 'check':
                        result = codex_ide.diagnose(cfg, log)
                    elif mode == 'cache':
                        result = {'local': codex_ide.repair_local_cache(), 'remote': last_report.get('remote', {})}
                    else:
                        result = {'local': last_report.get('local', {}),
                                  'remote': codex_ide.remote_action(cfg, 'repair-stop-codex-no-backup', log, expected_user=account)}
                    events.put(('done', result))
                except Exception as exc:
                    events.put(('error', type(exc).__name__ + '：操作未完成，请查看检查结果后再处理。'))

            def poll():
                try:
                    kind, result = events.get_nowait()
                except queue.Empty:
                    self.after(150, poll)
                    return
                self._set_busy(False)
                if not win.winfo_exists():
                    return
                for button in buttons:
                    button.configure(state="normal")
                if kind == 'done':
                    last_report.clear()
                    last_report.update(result)
                    remote = result.get('remote') or {}
                    if not remote.get('can_repair_no_backup') or not remote.get('login_user'):
                        buttons[2].configure(state="disabled")
                    show(codex_ide.format_report(result))
                else:
                    for button in buttons[1:]:
                        button.configure(state="disabled")
                    show(result)

            threading.Thread(target=worker, daemon=True).start()
            self.after(150, poll)

        bar = tk.Frame(win, bg=BG)
        bar.pack(fill="x", padx=S(22), pady=(0, S(18)))
        variants = {"check": "primary", "cache": "tint", "remote": "danger"}
        for label, mode in (("只读检查", 'check'), ("备份并重建本机界面缓存", 'cache'),
                            ("停止 Codex 并修复服务器扩展", 'remote')):
            button = FlatButton(bar, label, variant=variants[mode], font=F(13, bold=(mode == 'check')),
                                surface=BG, command=lambda selected=mode: start(selected))
            button.pack(side="left", padx=(0, S(9)))
            buttons.append(button)
        for button in buttons[1:]:
            button.configure(state="disabled")
        show('此提示通常对应 renderer_ready_timeout：VS Code 内嵌界面没有完成初始化。\n\n'
             '点击「只读检查」定位本机缓存信号与服务器扩展缺失。\n'
             '缓存修复要求 VS Code 已关闭，且只备份可再生缓存；不会清除账号、设置或会话记录。\n'
             '服务器修复先核对实际用户名和进程身份，只停止该账号的 Codex 会话；确认退出后直接覆盖安装，不创建备份。当前任务会被中断。\n'
             '无法确认进程身份、退出失败或出现新 Codex 进程时，不继续安装，也不会扩大到停止整个 VS Code Server。\n'
             '安装后仍需手动重载窗口并打开侧栏，才能确认恢复。')

    def _codex_login_help(self) -> None:
        win = self._dialog("服务器 Codex 登录", 720, 540)
        self._dialog_header(
            win, "服务器 Codex 登录",
            "Codex 正常使用或正在运行任务时，无需重建隧道、重新登录或重启会话。以下仅用于无法登录时。",
        )
        text = (
            "确认隧道故障后，在服务器终端运行：\n\n"
            '. "$HOME/.config/codex-network/env.sh"\n'
            "codex login --device-auth\n\n"
            "按终端提示在本机浏览器打开官方链接并输入一次性代码。"
            "如提示未启用设备代码登录，请先到 ChatGPT 安全设置或工作区权限中启用。\n\n"
            "如果使用普通浏览器登录，需要另建 SSH 本地端口转发：\n"
            "ssh -L 1455:localhost:1455 你的SSH主机别名\n"
            "然后在该 SSH 会话加载上面的 env.sh，执行 codex login。"
            "若本机 1455 被占用，先处理端口冲突。反向代理隧道不能代替登录回调转发。\n\n"
            "已有 SSH/tmux 终端需要重新加载 env.sh 并重启 Codex；"
            "Cursor / VS Code 远程插件需要重启远端扩展宿主后再登录。\n\n"
            "隧道的 HTTPS 检测通过只说明网络可达，不能确认账号已登录。"
            "出现 403 时还需检查浏览器验证或代理节点；不要反复重建隧道。"
        )
        card = tk.Frame(win, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        card.pack(fill="both", expand=True, padx=S(22), pady=(0, S(12)))
        box = tk.Text(card, wrap="word", bg=CARD, fg=TEXT, font=F(13), relief="flat", bd=0,
                      padx=S(14), pady=S(12), spacing1=S(2), spacing3=S(2), highlightthickness=0)
        scroll = ttk.Scrollbar(card, orient="vertical", style="Modern.Vertical.TScrollbar", command=box.yview)
        box.configure(yscrollcommand=scroll.set)
        box.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y", padx=(0, S(4)), pady=S(4))
        box.insert("1.0", text)
        box.configure(state="disabled")

        def copy_command() -> None:
            self.clipboard_clear()
            self.clipboard_append('. "$HOME/.config/codex-network/env.sh"\ncodex login --device-auth')

        bar = tk.Frame(win, bg=BG)
        bar.pack(fill="x", padx=S(22), pady=(0, S(18)))
        FlatButton(bar, "关闭", variant="quiet", font=F(13), surface=BG,
                   command=win.destroy).pack(side="right")
        FlatButton(bar, "复制服务器登录命令", variant="primary", font=F(13, bold=True),
                   surface=BG, command=copy_command).pack(side="right", padx=(0, S(9)))

    def _ask_portal_url(self) -> None:
        if self.busy:
            return
        from engine.captive import hint_for_ssid, normalize_user_url, parse_user_hints

        win = self._dialog("手动填写登录网址", 620, 500)
        self._dialog_header(
            win, "粘贴浏览器里弹出的网址",
            "这段文字只当线索，不必精确。软件会自行去掉多余参数，查找真正的登录页，"
            "并清掉挡住它的系统代理、FastABC 或校园 VPN。端口和登录地址都不需要手填。",
        )
        card = tk.Frame(win, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        card.pack(fill="both", expand=True, padx=S(22), pady=(0, S(12)))
        box = tk.Text(card, height=6, wrap="word", relief="flat", bd=0, font=F(13),
                      bg=CARD, fg=TEXT, padx=S(12), pady=S(10), highlightthickness=0,
                      insertbackground=TEXT)
        box.pack(fill="both", expand=True, padx=S(2), pady=S(2))
        cap = self.snap.get("captive_info") or {}
        prefill = ""
        try:
            clip = (self.clipboard_get() or "").strip()
            if parse_user_hints(clip).get("raw") or normalize_user_url(clip):
                prefill = clip
        except tk.TclError:
            prefill = ""
        if not prefill:
            prefill = cap.get("hint_url") or ""
            if not prefill:
                prefill = hint_for_ssid(load_config(), cap.get("ssid") or "")
        if prefill:
            box.insert("1.0", prefill)
        box.focus_set()

        def paste_clip() -> None:
            try:
                text = (self.clipboard_get() or "").strip()
            except tk.TclError:
                text = ""
            if text:
                box.delete("1.0", "end")
                box.insert("1.0", text)

        def go() -> None:
            raw = box.get("1.0", "end").strip()
            if not raw:
                err_lbl.config(text="请先粘贴浏览器地址栏里的内容。")
                box.focus_set()
                return
            win.destroy()
            self.log("已收到登录网址线索，开始自动确认登录页并调整本机配置", "cafe")
            self._run("portal_url", extra=raw, screen=True)

        err_lbl = tk.Label(win, text="", bg=BG, fg=RED, font=F(11), anchor="w")
        err_lbl.pack(fill="x", padx=S(22), pady=(0, S(6)))
        btns = tk.Frame(win, bg=BG)
        btns.pack(fill="x", padx=S(22), pady=(0, S(18)))
        FlatButton(btns, "从剪贴板粘贴", variant="tint", surface=BG, command=paste_clip).pack(side="left")
        FlatButton(btns, "查找登录页并处理", variant="primary", font=F(13, bold=True),
                   surface=BG, command=go).pack(side="right")
        FlatButton(btns, "取消", variant="quiet", surface=BG,
                   command=win.destroy).pack(side="right", padx=(0, S(9)))

    def _confirm_dialog(self, title: str, intro: str, bullets: list[str],
                        ok_text: str = "开始修复", note: str = "") -> bool:
        win = self._dialog(title, 600, 500)
        self._dialog_header(win, title, intro)
        card = tk.Frame(win, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        card.pack(fill="both", expand=True, padx=S(22), pady=(0, S(10)))
        body = tk.Frame(card, bg=CARD)
        body.pack(fill="both", expand=True, padx=S(16), pady=S(14))
        for text in bullets:
            row = tk.Frame(body, bg=CARD)
            row.pack(fill="x", pady=(0, S(8)))
            tk.Label(row, text="•", bg=CARD, fg=BLUE, font=F(13, bold=True)).pack(side="left", anchor="n")
            label = tk.Label(row, text=text, bg=CARD, fg=TEXT, font=F(12),
                             justify="left", anchor="w")
            label.pack(side="left", fill="x", expand=True, padx=(S(8), 0))
            body.bind("<Configure>",
                      lambda e, l=label: l.configure(wraplength=max(S(220), e.width - S(20))),
                      add="+")
        if note:
            note_lbl = tk.Label(body, text=note, bg=CARD, fg=FAINT, font=F(11),
                                justify="left", anchor="w")
            note_lbl.pack(fill="x", pady=(S(6), 0))
            body.bind("<Configure>",
                      lambda e, l=note_lbl: l.configure(wraplength=max(S(220), e.width - S(6))),
                      add="+")

        answer = {"ok": False}

        def close(ok: bool) -> None:
            answer["ok"] = ok
            win.destroy()

        footer = tk.Frame(win, bg=BG)
        footer.pack(fill="x", padx=S(22), pady=(0, S(18)))
        FlatButton(footer, ok_text, variant="primary", font=F(13, bold=True),
                   surface=BG, command=lambda: close(True)).pack(side="right")
        FlatButton(footer, "先不修", variant="quiet", surface=BG,
                   command=lambda: close(False)).pack(side="right", padx=(0, S(9)))
        win.bind("<Return>", lambda e: close(True))
        win.bind("<Escape>", lambda e: close(False))
        win.protocol("WM_DELETE_WINDOW", lambda: close(False))
        win.grab_set()
        self.wait_window(win)
        return bool(answer["ok"])

    def _confirm_repair(self, item: dict) -> bool:
        effects = [str(e) for e in (item.get("repair_plan") or []) if str(e).strip()]
        if item.get("requires_admin") and not any("管理员" in e for e in effects):
            effects.append("过程中可能弹出管理员权限窗口。")
        return self._confirm_dialog(
            f"修复：{item.get('label') or '这个问题'}",
            "点「开始修复」后，软件会按下面的步骤执行；完成后自动复查。",
            effects,
            "开始修复",
            "原来的网络设置不会自动还原；改了什么会写进「检查记录」。",
        )

    def _repair_item(self, item: dict) -> None:
        if self.busy:
            return
        key = item.get("key") or ""
        if item.get("applicability") == "needs_config":
            self.log(f"「{item.get('label')}」需要先补全设置", key)
            self.open_settings()
            return
        if item.get("user_status") == "awaiting_user":
            self._run("light", screen=True)
            return
        if not item.get("actionable"):
            return
        self.expanded.add(key)
        if item.get("confirm") and not self._confirm_repair(item):
            return
        self.log(f"开始修复：{item.get('label')}", key)
        self._run("one", key=key, screen=True)

    def _one_click(self) -> None:
        if self.busy:
            return
        snap = self.snap or {}
        summary = snap.get("network_summary") or {}
        info = snap.get("captive_info") or {}
        kind = summary.get("kind") or ""
        if kind == "unknown":
            self._toast("还判断不了是不是登录问题，先重新检查")
            return
        items = [p for p in (snap.get("problems") or []) if p.get("visible", True)]
        setup = [p for p in items if p.get("applicability") == "needs_config"]
        if kind == "need_login" or info.get("needs_release"):
            effects = [str(e) for e in (problemmod.PLANS.get("cafe") or {}).get("effects") or []]
            if not self._confirm_dialog(
                "处理网页登录",
                "本次只处理挡住登录页的配置，不会继续改 FastABC 或服务器连接。",
                effects,
                "开始处理",
                "登录页会在浏览器打开；验证需要你自己完成。原来的网络设置不会自动还原。",
            ):
                return
            self.log("本次一键修复只处理网页登录", "cafe")
            self._run("repair", screen=True)
            return
        keys = problemmod.actionable_keys(items)
        if not keys:
            if setup:
                self._toast("先到设置里补全信息")
                self.open_settings()
            else:
                self._toast("现在没有需要修复的项目")
            return
        by_key = {p.get("key"): p for p in items}
        bullets: list[str] = []
        admin = False
        for key in keys:
            name = str((by_key.get(key) or {}).get("label")
                       or dict(problemmod.PROBLEMS).get(key, key))
            plan = problemmod.PLANS.get(key) or {}
            effects = [str(e) for e in (plan.get("effects") or []) if "管理员" not in str(e)]
            admin = admin or bool(plan.get("requires_admin"))
            bullets.append(f"{name}：" + ("；".join(effects) if effects else "自动修复。"))
        if admin:
            bullets.append("过程中可能弹出管理员权限窗口。")
        if setup:
            bullets.append("还有 " + "、".join(str(p.get("label") or "") for p in setup)
                           + " 需要先在设置里补全信息，本次跳过。")
        if not self._confirm_dialog(
            f"一键修复 {len(keys)} 项",
            "将按顺序处理下面这些问题，全部完成后自动复查。",
            bullets,
            "开始修复",
            "原来的网络设置不会自动还原；改了什么会写进「检查记录」。",
        ):
            return
        self._run("repair", screen=True)

    def _confirm_stop(self) -> None:
        if self.busy:
            return
        ok = self._confirm_dialog(
            "停止后台加速与连接",
            "会停止软件启动的这些后台连接，FastABC 客户端本身不会被关闭。",
            [
                "Codex 隧道监控（如果已启用）",
                "本机 HTTP→SOCKS 转发",
                "失效的系统代理",
            ],
            "停止",
            "ChatGPT 或服务器连接可能暂时中断；需要时可以再点修复重新建立。",
        )
        if ok:
            self.log("正在停止后台加速与连接")
            self._run("stop", screen=True)

    def open_settings(self) -> None:
        win = self._dialog("设置", 660, 720)
        self._dialog_header(
            win, "",
            "「SSH 与 Cursor 连接」「Codex 隧道」「Y 盘挂载」需要先连上实验室服务器；不勾选「连接实验室服务器」时，这些模块会跳过。",
        )
        cfg = load_config()
        guessed = guess_ssh_host()

        body = tk.Frame(win, bg=BG)
        body.pack(fill="both", expand=True)
        canvas = tk.Canvas(body, bg=BG, highlightthickness=0)
        scroll = ttk.Scrollbar(body, orient="vertical", style="Modern.Vertical.TScrollbar",
                               command=canvas.yview)
        inner = tk.Frame(canvas, bg=BG)
        inner_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side="left", fill="both", expand=True, padx=(S(22), 0))
        scroll.pack(side="right", fill="y", padx=(S(6), S(14)), pady=(0, S(8)))
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(inner_id, width=e.width))

        def section(title: str, hint: str = "") -> tk.Frame:
            card = tk.Frame(inner, bg=CARD, highlightbackground=LINE, highlightthickness=1)
            card.pack(fill="x", padx=(0, S(4)), pady=(0, S(14)))
            tk.Label(card, text=title, bg=CARD, fg=TEXT, font=F(15, bold=True),
                     anchor="w").pack(anchor="w", padx=S(18), pady=(S(14), 0))
            if hint:
                lbl = tk.Label(card, text=hint, bg=CARD, fg=MUTED, font=F(12),
                               justify="left", anchor="w")
                lbl.pack(anchor="w", fill="x", padx=S(18), pady=(S(3), 0))
                card.bind("<Configure>",
                          lambda e, l=lbl: l.configure(wraplength=max(S(240), e.width - S(36))),
                          add="+")
            box = tk.Frame(card, bg=CARD)
            box.pack(fill="x", padx=S(18), pady=(S(10), S(14)))
            return box

        vars_: dict[str, tk.StringVar] = {}

        def row(parent, label: str, key: str, hint: str = "") -> None:
            block = tk.Frame(parent, bg=CARD)
            block.pack(fill="x", pady=(0, S(10)))
            tk.Label(block, text=label, bg=CARD, fg=TEXT, font=F(13), anchor="w").pack(anchor="w")
            v = tk.StringVar(value=str(cfg.get(key) or ""))
            vars_[key] = v
            shell = tk.Frame(block, bg=CARD, highlightbackground=LINE_STRONG, highlightthickness=1)
            shell.pack(fill="x", pady=(S(4), 0))
            entry = tk.Entry(shell, textvariable=v, relief="flat", bd=0, bg=CARD, fg=TEXT,
                             insertbackground=TEXT, font=F(13), highlightthickness=0)
            entry.pack(fill="x", padx=S(9), pady=S(7))
            entry.bind("<FocusIn>", lambda e, s=shell: s.configure(highlightbackground=BLUE), add="+")
            entry.bind("<FocusOut>", lambda e, s=shell: s.configure(highlightbackground=LINE_STRONG), add="+")
            if hint:
                lbl = tk.Label(block, text=hint, bg=CARD, fg=MUTED, font=F(12),
                               justify="left", anchor="w")
                lbl.pack(anchor="w", fill="x", pady=(S(4), 0))
                block.bind("<Configure>",
                           lambda e, l=lbl: l.configure(wraplength=max(S(220), e.width)), add="+")

        mode_box = section(
            "上网方式",
            "顶部可切换日常、Wi-Fi 直连、校园网 + FastABC 和校外实验室。Wi-Fi 直连只检查电脑 Wi-Fi 与外网网页，"
            "不连接 VPN、校园网，也不会启动 FastABC。",
        )
        v_wifi = tk.BooleanVar(value=roles.wifi_only(cfg))
        CheckRow(mode_box, "只用电脑 Wi-Fi（不需要 VPN / 校园网）", v_wifi, bg=CARD).pack(fill="x")

        basic = section("检查模块", "不勾选的模块不会检查，也不会出现在首页。Wi-Fi 直连模式下，ChatGPT、Antigravity 与实验室项都会跳过。")
        v_gpt = tk.BooleanVar(value=roles.chatgpt_desktop_enabled(cfg))
        CheckRow(basic, "ChatGPT 代理", v_gpt, bg=CARD).pack(fill="x", pady=(0, S(10)))
        v_ag = tk.BooleanVar(value=antigravity_diag.antigravity_enabled(cfg))
        CheckRow(basic, "Antigravity 代理", v_ag, bg=CARD).pack(fill="x", pady=(0, S(12)))
        row(basic, "FastABC 程序路径", "abc_exe", "留空时自动查找 abcfast.exe。ChatGPT 与 Antigravity 的检查依赖此程序。")

        lab = section(
            "实验室连接",
            "开启后才会检查上面列出的实验室模块。",
        )
        v_lab = tk.BooleanVar(value=roles.lab_services_enabled(cfg))
        v_split = tk.BooleanVar(value=roles.need_campus_with_chatgpt(cfg))
        v_cursor = tk.BooleanVar(value=bool(cfg.get("cursor_ssh_enabled", True)))
        v_codex = tk.BooleanVar(value=bool(cfg.get("codex_enabled")))
        v_y = tk.BooleanVar(value=bool(cfg.get("ydrive_enabled")))
        check_lab = CheckRow(lab, "连接实验室服务器", v_lab, bg=CARD)
        check_lab.pack(fill="x", pady=(0, S(10)))
        lab_warn = tk.Label(lab, text="", bg=CARD, fg=YELLOW, font=F(11),
                            justify="left", anchor="w")
        lab_detail = tk.Frame(lab, bg=CARD)
        vpn = vpnmod.cisco_status()
        if vpn.get("up"):
            vpn_text = f"已检测到 {vpn.get('client') or '校园 VPN'}：{vpn.get('ip') or ''}".rstrip()
            vpn_fg = GREEN
        elif vpn.get("present"):
            vpn_text = f"已安装 {vpn.get('client') or '校园 VPN'}，但当前未连接；校外模式需要登录。"
            vpn_fg = MUTED
        else:
            vpn_text = "未检测到 aTrust / Cisco；校外模式需要校园 VPN，校园网直连不需要。"
            vpn_fg = YELLOW
        tk.Label(lab_detail, text=vpn_text, bg=CARD, fg=vpn_fg, font=F(11),
                 justify="left", anchor="w").pack(fill="x", pady=(0, S(8)))
        CheckRow(lab_detail, "校外使用校园 VPN 与 FastABC", v_split, bg=CARD).pack(fill="x", pady=(0, S(12)))
        host_hint = "SSH 别名、主机名或 IP（与 ~/.ssh/config 一致）"
        if guessed and not str(cfg.get("ssh_host") or "").strip():
            host_hint = f"本机 ~/.ssh/config 里有 {guessed}。不需要实验室请仍留空。"
        row(lab_detail, "SSH 主机", "ssh_host", host_hint)
        row(lab_detail, "SSH 用户名", "ssh_user")
        CheckRow(lab_detail, "启用 Cursor 远程", v_cursor, bg=CARD).pack(fill="x", pady=(S(2), S(10)))
        CheckRow(lab_detail, "启用 Codex 隧道", v_codex, bg=CARD).pack(fill="x", pady=(0, S(10)))
        CheckRow(lab_detail, "启用 Y 盘（需要 SSHFS-Win）", v_y, bg=CARD).pack(fill="x")

        def sync_lab(*_args) -> None:
            if v_lab.get():
                lab_detail.pack(fill="x")
                host = str(vars_.get("ssh_host").get() if "ssh_host" in vars_ else "").strip()
                user = str(vars_.get("ssh_user").get() if "ssh_user" in vars_ else "").strip()
                if not host and not user:
                    lab_warn.config(text="还没有填写 SSH 主机和用户；保存后相关项会提示先补全。")
                    lab_warn.pack(fill="x", pady=(0, S(8)), before=lab_detail)
                else:
                    lab_warn.pack_forget()
            else:
                lab_detail.pack_forget()
                lab_warn.pack_forget()

        def wifi_checked(*_args) -> None:
            if v_wifi.get() and v_lab.get():
                v_lab.set(False)

        def lab_checked(*_args) -> None:
            if v_lab.get() and v_wifi.get():
                v_wifi.set(False)

        v_wifi.trace_add("write", wifi_checked)
        v_lab.trace_add("write", lab_checked)
        v_lab.trace_add("write", sync_lab)
        for key in ("ssh_host", "ssh_user"):
            if key in vars_:
                vars_[key].trace_add("write", sync_lab)
        sync_lab()

        adv_card = tk.Frame(inner, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        tk.Label(adv_card, text="高级设置", bg=CARD, fg=TEXT, font=F(15, bold=True),
                 anchor="w").pack(anchor="w", padx=S(18), pady=(S(14), 0))
        tk.Label(adv_card, text="仅在你明确知道这些值时修改。", bg=CARD, fg=MUTED,
                 font=F(12), anchor="w").pack(anchor="w", padx=S(18), pady=(S(3), 0))
        adv_body = tk.Frame(adv_card, bg=CARD)
        adv_body.pack(fill="x", padx=S(18), pady=(S(10), S(14)))
        row(adv_body, "Codex 远端端口", "codex_remote_port", "留空 = 自适应查找。")
        row(adv_body, "本机绑定地址", "bind_address", "留空 = 自适应。aTrust 在线时会自动绑 VPN 网卡地址。")
        row(adv_body, "Y 盘盘符", "ydrive_letter")
        row(adv_body, "Y 盘远端路径", "ydrive_remote_path", "例如 /mnt/local/home/你的用户名")

        adv_btn = FlatButton(inner, "显示高级设置", variant="tint", surface=BG,
                             command=lambda: toggle_adv())
        adv_btn.pack(anchor="w", pady=(0, S(6)))

        def toggle_adv() -> None:
            if adv_card.winfo_manager():
                adv_card.pack_forget()
                adv_btn.configure(text="显示高级设置")
            else:
                adv_card.pack(fill="x", padx=(0, S(4)), pady=(0, S(14)), before=adv_btn)
                adv_btn.configure(text="隐藏高级设置")

        def save() -> None:
            new = load_config()
            for k, v in vars_.items():
                val = str(v.get()).strip()
                if k == "codex_remote_port":
                    if not val or val.lower() in ("auto", "自适应"):
                        new[k] = ""
                    else:
                        try:
                            port = int(val)
                        except ValueError:
                            messagebox.showerror("设置", "端口请留空（自适应）或填数字", parent=win)
                            return
                        if not 1024 < port < 65536:
                            messagebox.showerror("设置", "端口必须在 1025–65535", parent=win)
                            return
                        new[k] = port
                else:
                    new[k] = val
            new["wifi_only"] = bool(v_wifi.get())
            new["lab_services_enabled"] = bool(v_lab.get()) and not bool(v_wifi.get())
            new["need_campus_with_chatgpt"] = bool(v_split.get()) and bool(v_lab.get()) and not bool(v_wifi.get())
            new["campus_direct"] = bool(v_lab.get()) and not bool(v_split.get()) and not bool(v_wifi.get())
            new["chatgpt_desktop_enabled"] = bool(v_gpt.get())
            new["antigravity_enabled"] = bool(v_ag.get())
            new["codex_enabled"] = bool(v_codex.get()) and bool(v_lab.get())
            new["ydrive_enabled"] = bool(v_y.get()) and bool(v_lab.get())
            new["cursor_ssh_enabled"] = bool(v_cursor.get())
            new["profile"] = "auto"
            save_config(new)
            self.cfg = new
            self._sync_scope_buttons()
            win.destroy()
            if v_wifi.get():
                self.log("设置已保存：Wi-Fi 直连模式，不连接 VPN / 校园网，也不检查 FastABC。")
            elif v_lab.get() and not ssh_configured(new):
                self.log("设置已保存。实验室服务已打开，但 SSH 未填写完整；相关项会提示先补全。")
            else:
                self.log("设置已保存，正在重新检查。")
            self.after(80, self._start_full_check)

        self._bind_wheel_tree(inner, canvas)

        footer = tk.Frame(win, bg=BG)
        footer.pack(fill="x", padx=(S(22), S(34)), pady=(S(4), S(18)))
        FlatButton(footer, "保存并重新检查", variant="primary", font=F(13, bold=True),
                   surface=BG, command=save).pack(side="right")
        FlatButton(footer, "取消", variant="quiet", surface=BG,
                   command=win.destroy).pack(side="right", padx=(0, S(9)))


def _dispatch() -> bool:
    if len(sys.argv) >= 2 and sys.argv[1] == "--codex-ide-check":
        import json
        from engine import codex_ide
        report = codex_ide.diagnose(load_config(), lambda message: print(message))
        print('NRT_IDE_DIAG ' + json.dumps(report, ensure_ascii=False))
        return True
    if len(sys.argv) >= 2 and sys.argv[1] == "--elevate-winhttp":
        from engine.abc_local import elevated_winhttp_main
        raise SystemExit(elevated_winhttp_main(sys.argv[2:]))
    if len(sys.argv) >= 2 and sys.argv[1] == "--http-forwarder":
        from engine.common import resource_dir
        sys.argv = [sys.argv[0], *sys.argv[2:]]
        runpy.run_path(str(resource_dir() / "http_to_socks.py"), run_name="__main__")
        return True
    if len(sys.argv) >= 2 and sys.argv[1] == "--codex":
        from engine.common import resource_dir
        sys.argv = [sys.argv[0], *sys.argv[2:]]
        runpy.run_path(str(resource_dir() / "codex-network.py"), run_name="__main__")
        return True
    return False


def main() -> None:
    enable_windows_dpi_awareness()
    if _dispatch():
        return
    App().mainloop()


if __name__ == "__main__":
    main()
