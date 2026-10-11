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
import tkinter as tk
import tkinter.font as tkfont
import uuid  # noqa: F401
from datetime import datetime
from tkinter import messagebox, ttk

UI_FONT = "微软雅黑"
MONO_FONT = "Consolas"
SCALE = 1.0


def F(px: int, *, bold: bool = False, mono: bool = False) -> tuple:
    """Integer pixel fonts. Negative Tk size = pixels, which stay sharp on Windows GDI."""
    size = -max(12, int(round(px * SCALE)))
    family = MONO_FONT if mono else UI_FONT
    return (family, size, "bold") if bold else (family, size)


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
        style.configure(".", font=body)
        style.configure("TButton", font=body)
    except tk.TclError:
        pass


enable_windows_dpi_awareness()

from engine.common import guess_ssh_host, load_config, parse_optional_port, save_config, ssh_configured
from engine import diagnose as engine
from engine import problems as problemmod
from engine import roles

BG = "#F5F7FA"
CARD = "#FFFFFF"
LINE = "#E5E7EB"
TEXT = "#1F2937"
MUTED = "#6B7280"
BLUE = "#2563EB"
RED = "#DC2626"
GREEN = "#16A34A"
YELLOW = "#D97706"
GRAY = "#9CA3AF"


def _now() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _dot_color(item: dict) -> str:
    us = item.get("user_status") or ""
    return {
        "need_action": RED,
        "check_suggested": YELLOW,
        "awaiting_user": YELLOW,
        "blocked": GRAY,
        "unchecked": "#93C5FD",
        "ok": GREEN,
        "unused": GRAY,
    }.get(us, GRAY)


class StatusDot(tk.Canvas):
    def __init__(self, master, size=14, bg=CARD):
        super().__init__(master, width=size, height=size, bg=bg, highlightthickness=0)
        self._id = self.create_oval(2, 2, size - 2, size - 2, fill=GRAY, outline="")

    def set_color(self, color: str) -> None:
        self.itemconfig(self._id, fill=color)


class ProblemCard(tk.Frame):
    def __init__(self, master, on_repair, on_tech, on_expand=None, on_extra=None, wrap=420):
        super().__init__(master, bg=CARD, highlightbackground=LINE, highlightthickness=1, padx=12, pady=10)
        self.item: dict = {}
        self.expanded = False
        self._on_repair = on_repair
        self._on_tech = on_tech
        self._on_expand = on_expand
        self._on_extra = on_extra
        self._wrap = wrap
        self._busy = False
        head = tk.Frame(self, bg=CARD)
        head.pack(fill="x")
        self.dot = StatusDot(head)
        self.dot.pack(side="left", padx=(0, 8))
        self.title = tk.Label(head, text="", bg=CARD, fg=TEXT, font=F(15, bold=True))
        self.title.pack(side="left")
        self.chev = tk.Label(head, text="▾", bg=CARD, fg=MUTED, font=F(14))
        self.chev.pack(side="right")
        self.reason = tk.Label(
            self, text="", bg=CARD, fg=MUTED, font=F(13),
            wraplength=wrap, justify="left",
        )
        self.reason.pack(anchor="w", pady=(4, 0))
        self.body = tk.Frame(self, bg=CARD)
        self.why = tk.Label(self.body, text="", bg=CARD, fg=TEXT, font=F(13), wraplength=wrap, justify="left")
        self.why.pack(anchor="w", pady=(8, 2))
        self.plan = tk.Label(self.body, text="", bg=CARD, fg=MUTED, font=F(13), wraplength=wrap, justify="left")
        self.plan.pack(anchor="w")
        btns = tk.Frame(self.body, bg=CARD)
        btns.pack(anchor="e", pady=(8, 0))
        self.tech_btn = tk.Button(
            btns, text="查看技术详情", bg="#EEF2FF", fg=BLUE, relief="flat", padx=10, pady=4,
            font=F(13), command=self._tech,
        )
        self.tech_btn.pack(side="left", padx=(0, 8))
        self.extra_btn = tk.Button(
            btns, text="手动填写登录网址", bg="#EEF2FF", fg=BLUE, relief="flat", padx=10, pady=4,
            font=F(13), command=self._extra,
        )
        self.fix_btn = tk.Button(
            btns, text="修复此问题", bg=BLUE, fg="white", relief="flat", padx=12, pady=4,
            font=F(13, bold=True), command=self._repair,
        )
        self.fix_btn.pack(side="left")
        for w in (self, head, self.dot, self.title, self.chev, self.reason):
            w.bind("<Button-1>", self.toggle)
            w.configure(cursor="hand2")

    def _tech(self) -> None:
        self._on_tech(self.item)

    def _extra(self) -> None:
        if not self._busy and self._on_extra:
            self._on_extra(self.item)

    def _repair(self) -> None:
        if not self._busy:
            self._on_repair(self.item)

    def set_busy(self, flag: bool) -> None:
        self._busy = flag
        state = "disabled" if flag else "normal"
        self.fix_btn.configure(state=state)
        self.extra_btn.configure(state=state)

    def set_expanded(self, flag: bool) -> None:
        self.expanded = flag
        self.chev.config(text="▴" if flag else "▾")
        if flag:
            self.body.pack(fill="x", pady=(2, 0))
        else:
            self.body.pack_forget()

    def toggle(self, _evt=None) -> None:
        self.set_expanded(not self.expanded)
        key = self.item.get("key") or ""
        if self._on_expand:
            self._on_expand(key, self.expanded)

    def update_item(self, item: dict, expanded: bool = False) -> None:
        self.item = item
        color = _dot_color(item)
        self.dot.set_color(color)
        self.configure(highlightbackground=color if item.get("user_status") in ("need_action", "check_suggested", "awaiting_user") else LINE)
        self.title.config(text=item.get("label") or item.get("title") or "")
        self.reason.config(text=item.get("reason_short") or item.get("detail") or "", fg=color if item.get("user_status") == "need_action" else MUTED)
        evidence = [e for e in (item.get("evidence") or []) if e]
        why_lines = ["检测结果：" + (item.get("reason_short") or "")]
        if item.get("next_action"):
            why_lines.append("下一步：" + item["next_action"])
        if evidence:
            why_lines.append("检测依据：\n- " + "\n- ".join(evidence[:6]))
        self.why.config(text="\n".join(why_lines))
        effects = item.get("repair_plan") or []
        if item.get("actionable") and effects:
            extra = "可能请求管理员权限。" if item.get("requires_admin") else ""
            self.plan.config(text="修复会做什么？\n- " + "\n- ".join(effects) + (("\n" + extra) if extra else ""))
        elif item.get("user_status") == "blocked":
            self.plan.config(text="当前不能执行修复，需要先完成网页登录。")
        else:
            self.plan.config(text="")
        extra = (item.get("extra_button") or "").strip()
        if extra:
            self.extra_btn.config(text=extra)
            self.extra_btn.pack(side="left", padx=(0, 8), before=self.fix_btn)
        else:
            self.extra_btn.pack_forget()
        if item.get("actionable"):
            self.fix_btn.pack(side="left")
            self.fix_btn.config(text=item.get("button") or "修复此问题")
        else:
            self.fix_btn.pack_forget()
        self.set_expanded(expanded)


class Fold(tk.Frame):
    def __init__(self, master, title: str, on_toggle=None):
        super().__init__(master, bg="#EEF2F7", highlightbackground=LINE, highlightthickness=1, cursor="hand2")
        self.open = False
        self._on_toggle = on_toggle
        self.count = 0
        self._base = title
        self.head = tk.Frame(self, bg="#EEF2F7")
        self.head.pack(fill="x")
        self.arrow = tk.Label(self.head, text="▸", bg="#EEF2F7", fg=TEXT, font=F(16))
        self.arrow.pack(side="left", padx=(10, 8), pady=8)
        self.label = tk.Label(self.head, text=title, bg="#EEF2F7", fg=TEXT, font=F(14, bold=True))
        self.label.pack(side="left")
        self.hint = tk.Label(self.head, text="点击展开", bg="#EEF2F7", fg=BLUE, font=F(13))
        self.hint.pack(side="right", padx=10)
        self.body = tk.Frame(master, bg=BG)
        for w in (self, self.head, self.arrow, self.label, self.hint):
            w.bind("<Button-1>", self.toggle)

    def set_title(self, title: str, n: int) -> None:
        self.count = n
        self._base = title
        self.label.config(text=f"{title}（{n}）")
        self.hint.config(text="点击收起" if self.open else "点击展开")
        self.arrow.config(text="▾" if self.open else "▸")

    def toggle(self, _evt=None) -> None:
        self.open = not self.open
        self.hint.config(text="点击收起" if self.open else "点击展开")
        self.arrow.config(text="▾" if self.open else "▸")
        if self.open:
            self.body.pack(fill="x", pady=(0, 8), after=self)
        else:
            self.body.pack_forget()
        if self._on_toggle:
            self._on_toggle()


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        apply_sharp_fonts(self)
        self.title("网络检修工具")
        self.configure(bg=BG)
        self.geometry("1080x720")
        self.minsize(720, 520)
        cfg, changed = roles.ensure_migrated(load_config())
        if changed:
            save_config(cfg)
        self.cfg = cfg
        self.q: queue.Queue = queue.Queue()
        self.busy = False
        self.snap: dict = {}
        self.expanded: set[str] = set()
        self.log_open = False
        self.log_filter = ""
        self.log_rows: list[tuple[str, str, str]] = []
        self.cards: list[ProblemCard] = []
        self._build()
        self.after(200, lambda: self._run("light"))
        self.after(120, self._poll)
        self.bind("<Prior>", lambda e: self._page(-1))
        self.bind("<Next>", lambda e: self._page(1))

    def _build(self) -> None:
        header = tk.Frame(self, bg=BG)
        header.pack(fill="x", padx=20, pady=(14, 4))
        left_h = tk.Frame(header, bg=BG)
        left_h.pack(side="left")
        tk.Label(left_h, text="网络检修工具", bg=BG, fg=TEXT, font=F(22, bold=True)).pack(anchor="w")
        tk.Label(left_h, text="检查并修复电脑上网问题", bg=BG, fg=MUTED, font=F(13)).pack(anchor="w")
        ttk.Button(header, text="设置", command=self.open_settings).pack(side="right")

        footer = tk.Frame(self, bg=BG)
        footer.pack(side="bottom", fill="x", padx=20, pady=(4, 12))
        self.btn_fix = tk.Button(
            footer, text="一键修复", bg=BLUE, fg="white", relief="flat", padx=16, pady=8,
            font=F(15, bold=True), command=self._one_click,
        )
        self.btn_fix.pack(side="left")
        self.btn_check = tk.Button(
            footer, text="重新检查", bg="#EEF2FF", fg=BLUE, relief="flat", padx=16, pady=8,
            font=F(15), command=lambda: self._run("diagnose"),
        )
        self.btn_check.pack(side="left", padx=8)
        self.btn_more = tk.Button(
            footer, text="更多操作 ▾", bg="#F3F4F6", fg=TEXT, relief="flat", padx=12, pady=8,
            font=F(15), command=self._more_menu,
        )
        self.btn_more.pack(side="left")
        self.busy_lbl = tk.Label(footer, text="", bg=BG, fg=MUTED, font=F(13))
        self.busy_lbl.pack(side="right")

        self.net_box = tk.Frame(self, bg="#EEF2FF", highlightbackground="#C7D2FE", highlightthickness=1)
        self.net_box.pack(fill="x", padx=20, pady=(4, 6))
        self.net_title = tk.Label(self.net_box, text="正在检查基础网络…", bg="#EEF2FF", fg=TEXT, font=F(16, bold=True), wraplength=900, justify="left")
        self.net_title.pack(anchor="w", padx=14, pady=(10, 2))
        self.net_detail = tk.Label(self.net_box, text="只读取当前网络，不会修改系统配置。", bg="#EEF2FF", fg=MUTED, font=F(13), wraplength=900, justify="left")
        self.net_detail.pack(anchor="w", padx=14)
        self.net_actions = tk.Frame(self.net_box, bg="#EEF2FF")
        self.net_actions.pack(anchor="w", padx=14, pady=(6, 10))

        mid = tk.Frame(self, bg=BG)
        mid.pack(fill="both", expand=True, padx=20, pady=(0, 4))
        self.mid = mid
        self.list_wrap = tk.Frame(mid, bg=BG)
        self.list_wrap.pack(fill="both", expand=True)
        self._list_canvas = tk.Canvas(self.list_wrap, bg=BG, highlightthickness=0, borderwidth=0)
        self._list_scroll = ttk.Scrollbar(self.list_wrap, orient="vertical", command=self._list_canvas.yview)
        self._list_inner = tk.Frame(self._list_canvas, bg=BG)
        self._list_win = self._list_canvas.create_window((0, 0), window=self._list_inner, anchor="nw")
        self._list_canvas.configure(yscrollcommand=self._list_scroll.set)
        self._list_canvas.pack(side="left", fill="both", expand=True)
        self._list_scroll.pack(side="right", fill="y")
        self._list_inner.bind("<Configure>", self._on_list_inner)
        self._list_canvas.bind("<Configure>", self._on_list_canvas)
        self._bind_wheel(self.list_wrap, self._list_canvas)

        self.issue_head = tk.Label(
            self._list_inner, text="需要处理的问题", bg=BG, fg=TEXT,
            font=F(15, bold=True),
        )
        self.issue_head.pack(anchor="w", pady=(4, 4))
        self.issue_box = tk.Frame(self._list_inner, bg=BG)
        self.issue_box.pack(fill="x")
        self.empty_lbl = tk.Label(self.issue_box, text="正在检查…", bg=BG, fg=MUTED, font=F(14))
        self.empty_lbl.pack(anchor="w")

        self.ok_fold = Fold(self._list_inner, "已正常", on_toggle=self._on_list_inner)
        self.ok_fold.pack(fill="x", pady=(8, 4))
        self.unused_fold = Fold(self._list_inner, "未启用", on_toggle=self._on_list_inner)
        self.unused_fold.pack(fill="x", pady=(0, 4))

        self.log_wrap = tk.Frame(mid, bg=BG)
        log_bar = tk.Frame(self.log_wrap, bg=BG)
        log_bar.pack(fill="x")
        tk.Label(log_bar, text="操作记录", bg=BG, fg=TEXT, font=F(14, bold=True)).pack(side="left")
        tk.Button(log_bar, text="清空", relief="flat", bg="#F3F4F6", command=self._clear_log).pack(side="right")
        tk.Button(log_bar, text="复制", relief="flat", bg="#F3F4F6", command=self._copy_log).pack(side="right", padx=6)
        self.log_filter_lbl = tk.Label(log_bar, text="", bg=BG, fg=MUTED, font=F(12))
        self.log_filter_lbl.pack(side="left", padx=8)
        self.log_box = tk.Text(self.log_wrap, height=10, bg=CARD, fg=TEXT, relief="flat", font=F(14, mono=True), wrap="word")
        self.log_box.pack(fill="both", expand=True, pady=(4, 0))
        self.log_box.configure(state="disabled")

    def _page(self, direction: int) -> str:
        self._list_canvas.yview_scroll(direction * 8, "units")
        return "break"

    def _on_list_inner(self, _evt=None) -> None:
        self._list_canvas.configure(scrollregion=self._list_canvas.bbox("all") or (0, 0, 0, 0))

    def _on_list_canvas(self, evt) -> None:
        self._list_canvas.itemconfigure(self._list_win, width=evt.width)

    def _bind_wheel(self, widget: tk.Widget, canvas: tk.Canvas) -> None:
        def wheel(evt):
            canvas.yview_scroll(int(-1 * (evt.delta / 120)), "units")
            return "break"

        def enter(_e=None):
            canvas.bind_all("<MouseWheel>", wheel)

        def leave(_e=None):
            canvas.unbind_all("<MouseWheel>")

        widget.bind("<Enter>", enter)
        widget.bind("<Leave>", leave)

    def _more_menu(self) -> None:
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="显示操作记录" if not self.log_open else "隐藏操作记录", command=self._toggle_log)
        menu.add_command(label="手动填写登录网址…", command=self._ask_portal_url)
        menu.add_command(label="停止辅助代理 / 隧道…", command=self._confirm_stop)
        try:
            menu.tk_popup(self.btn_more.winfo_rootx(), self.btn_more.winfo_rooty() + self.btn_more.winfo_height())
        finally:
            menu.grab_release()

    def _toggle_log(self) -> None:
        self.log_open = not self.log_open
        self._layout_log()

    def _layout_log(self) -> None:
        self.log_wrap.pack_forget()
        self.list_wrap.pack_forget()
        if not self.log_open:
            self.list_wrap.pack(fill="both", expand=True)
            return
        wide = self.winfo_width() >= 1000
        if wide:
            self.list_wrap.pack(side="left", fill="both", expand=True)
            self.log_wrap.pack(side="left", fill="both", expand=True, padx=(10, 0))
        else:
            self.list_wrap.pack(fill="both", expand=True)
            self.log_wrap.pack(fill="x", pady=(8, 0))

    def log(self, msg: str, key: str = "") -> None:
        follow = True
        try:
            follow = float(self.log_box.yview()[1]) >= 0.995
        except Exception:
            follow = True
        row = (_now(), key, msg)
        self.log_rows.append(row)
        if self.log_filter and key and key != self.log_filter:
            return
        line = f"{row[0]}  {msg}"
        self.log_box.configure(state="normal")
        self.log_box.insert("end", line + "\n")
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
            self.log_box.insert("end", f"{ts}  {msg}\n")
        if follow:
            self.log_box.see("end")
        self.log_box.configure(state="disabled")
        if self.log_filter:
            label = dict(problemmod.PROBLEMS).get(self.log_filter, self.log_filter)
            self.log_filter_lbl.config(text=f"仅看：{label}（再点一次技术详情可取消）")
        else:
            self.log_filter_lbl.config(text="")

    def _clear_log(self) -> None:
        self.log_rows.clear()
        self._render_log()

    def _copy_log(self) -> None:
        text = "\n".join(f"{t}  {m}" for t, k, m in self.log_rows if not self.log_filter or not k or k == self.log_filter)
        self.clipboard_clear()
        self.clipboard_append(text)

    def _set_busy(self, flag: bool) -> None:
        self.busy = flag
        state = "disabled" if flag else "normal"
        self.btn_fix.configure(state=state)
        self.btn_check.configure(state=state)
        self.busy_lbl.config(text="正在执行…" if flag else "")
        for card in self.cards:
            card.set_busy(flag)

    def _run(self, mode: str, key: str | None = None, extra: str | None = None) -> None:
        if self.busy:
            return
        self._set_busy(True)
        cfg = load_config()
        log_key = "cafe" if mode == "portal_url" else (key or "")

        def work():
            def lg(m: str) -> None:
                self.q.put(("log", (m, log_key)))

            try:
                if mode == "light":
                    snap = engine.lightweight_check(cfg, lg)
                elif mode == "diagnose":
                    snap = engine.snapshot(cfg, lg)
                elif mode == "repair":
                    snap = engine.repair_all(cfg, lg)
                elif mode == "one":
                    snap = engine.repair_one(cfg, key or "", lg)
                elif mode == "portal_url":
                    snap = engine.apply_user_portal(cfg, extra or "", lg)
                else:
                    engine.stop_all(cfg, lg)
                    snap = engine.snapshot(cfg, lg)
                self.q.put(("done", snap))
            except Exception as e:
                lg(f"错误: {e}")
                self.q.put(("done", None))

        threading.Thread(target=work, daemon=True).start()

    def _poll(self) -> None:
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    msg, key = payload if isinstance(payload, tuple) else (payload, "")
                    self.log(msg, key)
                elif kind == "done":
                    if payload:
                        self._apply_snap(payload)
                    self._set_busy(False)
        except queue.Empty:
            pass
        self.after(120, self._poll)

    def _visible_items(self) -> list[dict]:
        return [p for p in (self.snap.get("problems") or []) if p.get("visible", True)]

    def _action_items(self) -> list[dict]:
        return [p for p in self._visible_items() if p.get("user_status") in problemmod.ACTION_STATUSES]

    def _apply_snap(self, snap: dict) -> None:
        yview = self._list_canvas.yview()
        self.snap = snap
        self._render_net(snap)
        items = [p for p in (snap.get("problems") or []) if p.get("visible", True)]
        action = [p for p in items if p.get("user_status") in problemmod.ACTION_STATUSES]
        oks = [p for p in items if p.get("user_status") == "ok"]
        unused = [p for p in items if p.get("user_status") == "unused"]

        self.issue_head.config(text=f"需要处理的问题（{len(action)}）" if action else "需要处理的问题")
        for child in list(self.issue_box.winfo_children()):
            child.destroy()
        self.cards.clear()
        if not action:
            kind = (snap.get("network_summary") or {}).get("kind")
            if snap.get("light") and kind == "online":
                text = "基础网络已检查。点「检查 FastABC 与 ChatGPT」查看加速器和 ChatGPT。"
            elif kind == "offline":
                text = "先连上 Wi-Fi 或网线，再检查。"
            else:
                text = "现在没有需要处理的问题。已正常的项在下面折叠里。"
            tk.Label(self.issue_box, text=text, bg=BG, fg=GREEN, font=F(14), wraplength=520, justify="left").pack(anchor="w")
        else:
            for item in action:
                card = ProblemCard(self.issue_box, self._repair_item, self._tech_item, self._card_expand, self._extra_item)
                card.pack(fill="x", pady=(0, 8))
                card.update_item(item, expanded=item.get("key") in self.expanded)
                self.cards.append(card)

        for box in (self.ok_fold.body, self.unused_fold.body):
            for child in list(box.winfo_children()):
                child.destroy()
        for item in oks:
            card = ProblemCard(self.ok_fold.body, self._repair_item, self._tech_item, self._card_expand, self._extra_item)
            card.pack(fill="x", pady=(0, 8))
            card.update_item(item, expanded=item.get("key") in self.expanded)
            self.cards.append(card)
        for item in unused:
            card = ProblemCard(self.unused_fold.body, self._repair_item, self._tech_item, self._card_expand, self._extra_item)
            card.pack(fill="x", pady=(0, 8))
            card.update_item(item, expanded=item.get("key") in self.expanded)
            self.cards.append(card)
        self.ok_fold.set_title("已正常", len(oks))
        self.unused_fold.set_title("未启用", len(unused))
        if oks:
            self.ok_fold.pack(fill="x", pady=(8, 4), after=self.issue_box)
            if self.ok_fold.open:
                self.ok_fold.body.pack(fill="x", pady=(0, 8), after=self.ok_fold)
        else:
            self.ok_fold.pack_forget()
            self.ok_fold.body.pack_forget()
        if unused:
            self.unused_fold.pack(fill="x", pady=(0, 4), after=self.ok_fold if oks else self.issue_box)
            if self.unused_fold.open:
                self.unused_fold.body.pack(fill="x", pady=(0, 8), after=self.unused_fold)
        else:
            self.unused_fold.pack_forget()
            self.unused_fold.body.pack_forget()
        n = len(problemmod.actionable_keys(snap.get("problems") or []))
        summary = snap.get("network_summary") or {}
        if summary.get("kind") == "need_login":
            self.btn_fix.config(text="一键修复（本次只处理网页登录）")
        else:
            self.btn_fix.config(text=f"一键修复（{n} 项）" if n else "一键修复")
        if snap.get("light") and summary.get("kind") == "online":
            self.btn_check.config(text="检查 FastABC 与 ChatGPT")
        else:
            self.btn_check.config(text="重新检查")
        self.after(10, lambda: (self._on_list_inner(), self._list_canvas.yview_moveto(yview[0])))

    def _clear_net_actions(self) -> None:
        for child in list(self.net_actions.winfo_children()):
            child.destroy()

    def _net_btn(self, text: str, cmd, primary: bool = False) -> None:
        tk.Button(
            self.net_actions, text=text, relief="flat", padx=12, pady=5,
            bg=BLUE if primary else "#E0E7FF", fg="white" if primary else BLUE,
            font=F(13, bold=primary),
            command=cmd,
        ).pack(side="left", padx=(0, 8))

    def _render_net(self, snap: dict) -> None:
        summary = snap.get("network_summary") or {}
        kind = summary.get("kind") or ""
        colors = {
            "online": ("#ECFDF5", "#A7F3D0", GREEN),
            "need_login": ("#FFFBEB", "#FDE68A", YELLOW),
            "offline": ("#FEF2F2", "#FECACA", RED),
            "unknown": ("#F3F4F6", "#E5E7EB", MUTED),
        }
        bg, border, fg = colors.get(kind, ("#EEF2FF", "#C7D2FE", TEXT))
        self.net_box.configure(bg=bg, highlightbackground=border)
        for w in (self.net_title, self.net_detail, self.net_actions):
            w.configure(bg=bg)
        self.net_title.config(text=summary.get("title") or "基础网络", fg=fg)
        extra = summary.get("next_step") or ""
        detail = summary.get("detail") or ""
        self.net_detail.config(text=detail + (("\n" + extra) if extra else ""))
        self._clear_net_actions()
        if kind == "need_login":
            if (snap.get("captive_info") or {}).get("needs_release"):
                self._net_btn("处理网页登录问题", lambda: self._repair_key("cafe"), True)
            self._net_btn("我已完成登录，重新检查", lambda: self._run("diagnose"))
            self._net_btn("手动填写登录网址", self._ask_portal_url)
        elif kind == "online" and snap.get("light"):
            self._net_btn("检查 FastABC 与 ChatGPT", lambda: self._run("diagnose"), True)
        elif kind == "unknown":
            self._net_btn("重新检查", lambda: self._run("diagnose"), True)
            self._net_btn("手动填写登录网址", self._ask_portal_url)
        elif kind == "offline":
            self._net_btn("重新检查", lambda: self._run("diagnose"), True)

    def _card_expand(self, key: str, flag: bool) -> None:
        if flag:
            self.expanded.add(key)
        else:
            self.expanded.discard(key)
        self.after(10, self._on_list_inner)

    def _tech_item(self, item: dict) -> None:
        key = item.get("key") or ""
        if self.log_filter == key:
            self.log_filter = ""
        else:
            self.log_filter = key
        if not self.log_open:
            self.log_open = True
            self._layout_log()
        self._render_log()
        self.log(f"查看「{item.get('label')}」的技术详情", key)

    def _extra_item(self, item: dict) -> None:
        if (item.get("key") or "") == "cafe":
            self._ask_portal_url()

    def _ask_portal_url(self) -> None:
        if self.busy:
            return
        from engine.captive import hint_for_ssid, normalize_user_url, parse_user_hints

        win = tk.Toplevel(self)
        win.title("手动填写登录网址")
        win.configure(bg=BG)
        win.geometry("560x420")
        win.transient(self)
        tk.Label(win, text="粘贴浏览器里弹出的网址", bg=BG, fg=TEXT, font=F(16, bold=True)).pack(anchor="w", padx=20, pady=(16, 6))
        tk.Label(
            win,
            text="这段文字只当线索，不必精确。软件会自行去掉多余参数，并在当前网络上查找真正的登录页，再清掉挡住它的系统代理 / FastABC / 校园 VPN。端口和登录地址都不需要你手填。",
            bg=BG, fg=MUTED, font=F(13), wraplength=520, justify="left",
        ).pack(anchor="w", padx=20)
        box = tk.Text(win, height=6, wrap="word", relief="solid", bd=1, font=F(13), bg=CARD, fg=TEXT)
        box.pack(fill="both", expand=True, padx=20, pady=10)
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
            parsed = parse_user_hints(raw)
            if not raw:
                messagebox.showinfo("手动填写登录网址", "请粘贴浏览器地址栏里的内容。即使夹杂其他文字也可以。", parent=win)
                return
            if not parsed.get("seeds") and not parsed.get("detect") and not parsed.get("raw"):
                if not messagebox.askokcancel(
                    "未识别出网址",
                    "没有从粘贴里抽出网址。仍要继续的话，软件会只靠当前 Wi-Fi 自动搜索登录页，并清掉挡弹窗的本机配置。",
                    parent=win,
                ):
                    return
            win.destroy()
            self.log("已收到登录网址线索，开始自动确认登录页并调整本机配置", "cafe")
            self._run("portal_url", extra=raw)

        btns = tk.Frame(win, bg=BG)
        btns.pack(fill="x", padx=20, pady=(0, 16))
        tk.Button(btns, text="从剪贴板粘贴", relief="flat", bg="#EEF2FF", fg=BLUE, padx=12, pady=6, command=paste_clip).pack(side="left")
        tk.Button(btns, text="开始查找并调整", bg=BLUE, fg="white", relief="flat", padx=14, pady=6, font=F(13, bold=True), command=go).pack(side="right")
        tk.Button(btns, text="取消", relief="flat", bg="#F3F4F6", padx=12, pady=6, command=win.destroy).pack(side="right", padx=8)

    def _repair_item(self, item: dict) -> None:
        if self.busy or not item.get("actionable"):
            return
        self.expanded.add(item.get("key") or "")
        if item.get("confirm"):
            if not self._confirm_repair(item):
                return
        self.log(f"开始修：{item.get('label')}", item.get("key") or "")
        self._run("one", key=item.get("key"))

    def _repair_key(self, key: str) -> None:
        items = {p.get("key"): p for p in (self.snap.get("problems") or [])}
        item = items.get(key) or {"key": key, "label": dict(problemmod.PROBLEMS).get(key, key), "actionable": True, "confirm": True, **problemmod.PLANS.get(key, {})}
        item.setdefault("repair_plan", (problemmod.PLANS.get(key) or {}).get("effects") or [])
        item.setdefault("requires_admin", (problemmod.PLANS.get(key) or {}).get("requires_admin"))
        item.setdefault("button", (problemmod.PLANS.get(key) or {}).get("button"))
        self._repair_item(item)

    def _confirm_repair(self, item: dict) -> bool:
        effects = item.get("repair_plan") or []
        admin = "\n可能弹出管理员权限窗口。" if item.get("requires_admin") else ""
        text = (
            f"将处理：{item.get('label')}\n\n"
            "可能发生的变化：\n- " + "\n- ".join(effects)
            + admin
            + "\n\n程序不会自动恢复你原来的网络配置。"
        )
        return bool(messagebox.askokcancel("确认修复", text))

    def _one_click(self) -> None:
        if self.busy:
            return
        summary = (self.snap.get("network_summary") or {})
        if summary.get("kind") == "unknown":
            messagebox.showinfo("无法一键修复", "当前还不能确认是否需要网页登录，不会自动清理代理。请先点「重新检查」。")
            return
        items = self.snap.get("problems") or []
        if summary.get("kind") == "need_login":
            cafe = next((p for p in items if p.get("key") == "cafe"), {})
            if not self._confirm_repair({
                **(problemmod.PLANS.get("cafe") or {}),
                "label": "网页登录 / 访客 Wi-Fi",
                "repair_plan": (problemmod.PLANS.get("cafe") or {}).get("effects"),
                "requires_admin": True,
            } | cafe):
                return
            self.log("本次一键修复只处理网页登录")
            self._run("repair")
            return
        keys = problemmod.actionable_keys(items)
        if not keys:
            messagebox.showinfo("一键修复", "现在没有可修复的项。")
            return
        names = [dict(problemmod.PROBLEMS).get(k, k) for k in keys]
        risky = any((problemmod.PLANS.get(k) or {}).get("confirm") for k in keys)
        if risky:
            if not messagebox.askokcancel("确认一键修复", "将依次处理：\n- " + "\n- ".join(names) + "\n\n可能调整代理、VPN 或 SSH 相关配置。"):
                return
        self._run("repair")

    def _confirm_stop(self) -> None:
        if self.busy:
            return
        ok = messagebox.askokcancel(
            "停止辅助代理 / 隧道",
            "将停止：\n"
            "- Codex 隧道监控（如果已启用）\n"
            "- 本机 HTTP→SOCKS 转发\n"
            "- 失效的系统代理\n\n"
            "不会关闭 FastABC 客户端本身。ChatGPT 或服务器连接可能暂时中断。",
        )
        if ok:
            self._run("stop")

    def open_settings(self) -> None:
        win = tk.Toplevel(self)
        win.title("设置")
        win.configure(bg=BG)
        win.geometry("560x640")
        win.minsize(480, 420)
        cfg = load_config()
        guessed = guess_ssh_host()
        canvas = tk.Canvas(win, bg=BG, highlightthickness=0)
        scroll = ttk.Scrollbar(win, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg=BG)
        inner_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(inner_id, width=e.width))
        self._bind_wheel(inner, canvas)

        def section(title, hint=""):
            tk.Label(inner, text=title, bg=BG, fg=TEXT, font=F(16, bold=True)).pack(anchor="w", padx=20, pady=(16, 4))
            if hint:
                tk.Label(inner, text=hint, bg=BG, fg=MUTED, font=F(12), wraplength=500, justify="left").pack(anchor="w", padx=20)

        vars_: dict[str, tk.Variable] = {}

        def row(parent, label, key, hint=""):
            block = tk.Frame(parent, bg=BG)
            block.pack(fill="x", padx=20, pady=4)
            tk.Label(block, text=label, bg=BG, fg=TEXT, width=16, anchor="w").pack(side="left")
            v = tk.StringVar(value=str(cfg.get(key) or ""))
            vars_[key] = v
            tk.Entry(block, textvariable=v, relief="solid", bd=1).pack(side="left", fill="x", expand=True)
            if hint:
                tk.Label(parent, text=hint, bg=BG, fg=MUTED, font=F(12), wraplength=500, justify="left").pack(anchor="w", padx=20)

        section("基本设置", "普通同学只需关心这一段。不填 SSH 就不会改实验室相关配置。")
        v_gpt = tk.BooleanVar(value=roles.chatgpt_desktop_enabled(cfg))
        tk.Checkbutton(inner, text="检查 ChatGPT 桌面版代理", variable=v_gpt, bg=BG, fg=TEXT, selectcolor=CARD, activebackground=BG).pack(anchor="w", padx=20)
        row(inner, "ABC 路径", "abc_exe", "可留空，自动查找 abcfast.exe")

        section("实验室连接", "默认关闭。只有要用 SSH / Cursor / 校园 VPN 时才打开。")
        v_lab = tk.BooleanVar(value=roles.lab_services_enabled(cfg))
        v_split = tk.BooleanVar(value=roles.need_campus_with_chatgpt(cfg))
        v_cursor = tk.BooleanVar(value=bool(cfg.get("cursor_ssh_enabled", True)))
        v_codex = tk.BooleanVar(value=bool(cfg.get("codex_enabled")))
        v_y = tk.BooleanVar(value=bool(cfg.get("ydrive_enabled")))
        lab_box = tk.Frame(inner, bg=BG)
        tk.Checkbutton(
            inner, text="使用实验室服务", variable=v_lab, bg=BG, fg=TEXT, selectcolor=CARD, activebackground=BG,
            command=lambda: lab_box.pack(fill="x") if v_lab.get() else lab_box.pack_forget(),
        ).pack(anchor="w", padx=20)
        tk.Checkbutton(lab_box, text="我需要同时使用校园 VPN 和 ChatGPT", variable=v_split, bg=BG, fg=TEXT, selectcolor=CARD, activebackground=BG).pack(anchor="w", padx=20, pady=(4, 0))
        host_hint = "例如 lf2。没有服务器请留空。"
        if guessed and not str(cfg.get("ssh_host") or "").strip():
            host_hint = f"本机 ~/.ssh/config 里有 {guessed}。不需要实验室请仍留空。"
        row(lab_box, "SSH 主机", "ssh_host", host_hint)
        row(lab_box, "SSH 用户", "ssh_user")
        tk.Checkbutton(lab_box, text="启用 Cursor 远程", variable=v_cursor, bg=BG, fg=TEXT, selectcolor=CARD, activebackground=BG).pack(anchor="w", padx=20)
        tk.Checkbutton(lab_box, text="启用 Codex 隧道", variable=v_codex, bg=BG, fg=TEXT, selectcolor=CARD, activebackground=BG).pack(anchor="w", padx=20)
        tk.Checkbutton(lab_box, text="启用 Y 盘（需要 SSHFS-Win）", variable=v_y, bg=BG, fg=TEXT, selectcolor=CARD, activebackground=BG).pack(anchor="w", padx=20)
        if v_lab.get():
            lab_box.pack(fill="x")

        adv = tk.Frame(inner, bg=BG)
        shown = {"on": False}

        def toggle_adv():
            shown["on"] = not shown["on"]
            if shown["on"]:
                adv.pack(fill="x")
                adv_btn.config(text="隐藏高级设置")
            else:
                adv.pack_forget()
                adv_btn.config(text="显示高级设置")

        adv_btn = tk.Button(inner, text="显示高级设置", relief="flat", bg="#F3F4F6", command=toggle_adv)
        adv_btn.pack(anchor="w", padx=20, pady=10)
        tk.Label(adv, text="高级设置", bg=BG, fg=TEXT, font=F(16, bold=True)).pack(anchor="w", padx=20)
        tk.Label(adv, text="仅在你明确知道这些值时修改。", bg=BG, fg=MUTED, font=F(12)).pack(anchor="w", padx=20)
        row(adv, "Codex 远端端口", "codex_remote_port", "留空=自适应查找。")
        row(adv, "本机绑定地址", "bind_address", "留空=自适应。宿舍 AnyConnect 会绑 Cisco 网卡。")
        row(adv, "Y 盘盘符", "ydrive_letter")
        row(adv, "Y 盘远端路径", "ydrive_remote_path", "例如 /mnt/local/home/你的用户名")

        def save():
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
                            messagebox.showerror("设置", "端口请留空（自适应）或填数字")
                            return
                        if not 1024 < port < 65536:
                            messagebox.showerror("设置", "端口必须在 1025–65535")
                            return
                        new[k] = port
                else:
                    new[k] = val
            new["lab_services_enabled"] = bool(v_lab.get())
            new["need_campus_with_chatgpt"] = bool(v_split.get()) and bool(v_lab.get())
            new["chatgpt_desktop_enabled"] = bool(v_gpt.get())
            new["codex_enabled"] = bool(v_codex.get()) and bool(v_lab.get())
            new["ydrive_enabled"] = bool(v_y.get()) and bool(v_lab.get())
            new["cursor_ssh_enabled"] = bool(v_cursor.get())
            new["profile"] = "auto"
            if (new["codex_enabled"] or new["ydrive_enabled"] or new["lab_services_enabled"]) and not ssh_configured(new) and v_lab.get():
                messagebox.showwarning("设置", "实验室服务已打开，但还没有填写 SSH。相关项会等到填好后再检查。")
            save_config(new)
            self.cfg = new
            win.destroy()
            self.log("设置已保存。请点「重新检查」查看相关项目。")
            self._run("light")

        tk.Button(inner, text="保存", bg=BLUE, fg="white", relief="flat", padx=20, pady=6, command=save).pack(pady=16)


def _dispatch() -> bool:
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
