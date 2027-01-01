# -*- coding: utf-8 -*-
"""WD40 — 抖音 & 微信视频号 二合一桌面下载器。

- 单窗口双图标纯图形切换（抖音 | 视频号）
- 右上角 ↓ 悬浮卡片统一管理保存目录（同步抖音配置与视频号 config.yaml）
- 无 Clash 自动启内置动态端口 PAC 按域名分流；有 Clash 自动切防抢代理
- 目录 + data.db + data.db-wal 三层自动刷新；两边统一安全「清空」（绝不删真实文件）
- 首次运行自动释放视频号内核、检查根证书、崩溃恢复残留代理
"""

from __future__ import annotations

import os
import queue
import subprocess
import threading
import time
import tkinter as tk
import webbrowser
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox
from typing import Callable, Optional

from PIL import Image, ImageDraw, ImageTk

from core.config import DATA_DIR, AppConfig, load_history, save_history
from core.engine import (
    DownloadResult,
    download_douyin_url,
    get_f2_version,
    install_or_upgrade_f2,
)
from core.link_extractor import extract_douyin_urls
from ui_kit import (
    ACCENT_BLUE,
    ACCENT_BLUE_BG,
    ACCENT_DARK,
    ACCENT_DARK_HOVER,
    BG_HOVER,
    BG_SCREEN,
    BG_SUBTLE,
    BG_SURFACE,
    BORDER,
    FONT_FAMILY,
    GREEN,
    ORANGE,
    TEXT_HINT,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    TEXT_TERTIARY,
    FadeDivider,
    IconTabSwitcher,
    IOSToggle,
    PillButton,
    RoundedDock,
    compose_blur_cover_with_luma,
    enable_dpi_awareness,
    extract_windows_thumb,
    make_placeholder_cover,
    make_rounded_image,
    open_path,
    resource_path,
    reveal_in_folder,
    strip_mp4_ext,
)
from wx_backend import (
    PAC_PATH,
    WX_CORE_DIR,
    WX_EXE,
    check_root_cert_installed,
    compute_wx_watch_fingerprint,
    enable_direct_proxy,
    enable_pac_proxy,
    ensure_wx_core,
    export_clash_yaml,
    get_process_state,
    install_root_cert,
    kill_stray_wx_cores,
    read_autoconfig_url,
    read_system_proxy,
    recover_crash_proxy,
    restore_pac_proxy,
    restore_system_proxy,
    save_proxy_crash_marker,
    scan_and_fix_engine_configs,
    scan_wx_videos,
    sync_wx_download_dir,
)

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
THUMB_CACHE_DIR = DATA_DIR / "thumbs"


class DownloadTrayIcon(tk.Canvas):
    """右上角 ↓ 下载位置图标按钮（ALD 风格，展开时呈浅蓝激活态）。"""

    def __init__(self, master: tk.Misc, size: int, command: Callable[[], None], parent_bg: str = BG_SCREEN) -> None:
        super().__init__(
            master, width=size, height=size, bg=parent_bg, highlightthickness=0, bd=0, cursor="hand2"
        )
        self._size = size
        self._parent_bg = parent_bg
        self._cmd = command
        self._active = False
        self._hover = False
        self._bg_photo: Optional[ImageTk.PhotoImage] = None
        self._render()
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self.bind("<ButtonRelease-1>", lambda _e: self._cmd())

    def set_active(self, active: bool) -> None:
        if self._active != active:
            self._active = active
            self._render()

    def _set_hover(self, h: bool) -> None:
        if self._hover != h:
            self._hover = h
            self._render()

    def _render(self) -> None:
        self.delete("all")
        s = self._size
        if self._active:
            bg = ACCENT_BLUE_BG
            fg = ACCENT_BLUE
        elif self._hover:
            bg = BG_HOVER
            fg = TEXT_PRIMARY
        else:
            bg = self._parent_bg
            fg = "#3A3F47"
        if bg != self._parent_bg:
            self._bg_photo = make_rounded_image(s, s, max(6, s // 4), bg, self._parent_bg)
            self.create_image(0, 0, anchor="nw", image=self._bg_photo)

        # Crisp vector downward tray icon
        cx = s / 2.0
        lw = max(2, round(s * 0.06))
        top_y = s * 0.24
        tip_y = s * 0.62
        arm = s * 0.16
        tray_y = s * 0.76
        self.create_line(cx, top_y, cx, tip_y, fill=fg, width=lw, capstyle="round")
        self.create_line(cx - arm, tip_y - arm, cx, tip_y, cx + arm, tip_y - arm, fill=fg, width=lw, capstyle="round", joinstyle="round")
        self.create_line(s * 0.24, tray_y, s * 0.76, tray_y, fill=fg, width=lw, capstyle="round")


class WD40App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        try:
            self._dpi = max(1.0, float(root.winfo_fpixels("1i")) / 96.0)
        except Exception:
            self._dpi = 1.0

        self.cfg = AppConfig.load()
        Path(self.cfg.download_dir).mkdir(parents=True, exist_ok=True)

        # Layout metrics (matching merged_preview.html 1120x740 4-column grid)
        self.PAD_X = self._px(28)
        self.GAP = self._px(18)
        self.WIN_W = self._px(1120)
        self.WIN_H = self._px(740)
        self.COLS = 4
        self.CARD_W = (self.WIN_W - self.PAD_X * 2 - self.GAP * (self.COLS - 1)) // self.COLS
        self.COVER_W = self.CARD_W
        self.COVER_H = self.CARD_W

        # State
        self._active_tab = "dd"
        self._ui_queue: queue.Queue = queue.Queue()
        self._stop_bg = False
        self._log_lines: list[str] = []
        self._photo_refs: dict[str, ImageTk.PhotoImage] = {}
        self._photo_lumas: dict[str, float] = {}
        self._thumb_pending: set[str] = set()
        self._last_clip = ""
        self._is_downloading = False
        self._popover_frame: Optional[tk.Frame] = None
        self._settings_win: Optional[tk.Toplevel] = None
        self._settings_log_text: Optional[tk.Text] = None

        # Douyin history
        self.dd_history: list[dict] = load_history(limit=32)

        # WeChat backend state
        self.wx_history: list[dict] = []
        self.owned_proc: Optional[subprocess.Popen] = None
        self._cached_pids: list[int] = []
        self._cached_clash_on: bool = False
        self._cached_wx_on: bool = False
        self._pac_active: bool = False
        self._config_total: int = 0
        self._last_wx_fp: tuple = ()
        self._wx_dirty: bool = False
        self.saved_proxy: Optional[tuple[int, str]] = None
        self.saved_autoconfig_url: str = ""

        # Startup crash recovery
        if recover_crash_proxy():
            self._append_log("已清理上次异常退出遗留的代理/PAC 设置")
        cur_p = read_system_proxy()
        self.saved_proxy = cur_p if (cur_p and "2023" not in cur_p[1]) else (0, "")
        cur_ac = read_autoconfig_url()
        self.saved_autoconfig_url = "" if (PAC_PATH in cur_ac or "/wxdown.pac" in cur_ac) else cur_ac

        self._setup_window()
        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.bind("<FocusIn>", self._on_focus_in)
        self.root.bind_all("<MouseWheel>", self._on_global_wheel)

        # Initial async bootstrap (non-blocking)
        threading.Thread(target=self._bootstrap_wx_core, daemon=True).start()
        threading.Thread(target=self._bg_poll_loop, daemon=True).start()
        self.root.after(120, self._drain_ui_queue)
        self.root.after(300, self._poll_clipboard)
        self.root.after(350, self._refresh_wx_ui)
        self.root.after(200, self._render_dd_grid)
        self.root.after(250, self._reload_wx_videos)

    def _px(self, v: int) -> int:
        return int(round(v * self._dpi))

    def _post_ui(self, fn: Callable[[], None]) -> None:
        self._ui_queue.put(fn)

    def _drain_ui_queue(self) -> None:
        while True:
            try:
                fn = self._ui_queue.get_nowait()
                fn()
            except queue.Empty:
                break
            except Exception:
                pass
        self.root.after(120, self._drain_ui_queue)

    def _append_log(self, msg: str) -> None:
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
        self._log_lines.append(line)
        if len(self._log_lines) > 200:
            self._log_lines = self._log_lines[-200:]
        box = self._settings_log_text
        if box is not None:
            try:
                if box.winfo_exists():
                    box.configure(state="normal")
                    box.insert("end", line + "\n")
                    box.see("end")
                    box.configure(state="disabled")
            except Exception:
                pass

    def _setup_window(self) -> None:
        self.root.title("WD40")
        self.root.configure(bg=BG_SCREEN)
        self.root.resizable(True, True)
        self.root.minsize(self._px(560), self._px(480))
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        x = max(0, (sw - self.WIN_W) // 2)
        y = max(0, (sh - self.WIN_H) // 2 - 20)
        self.root.geometry(f"{self.WIN_W}x{self.WIN_H}+{x}+{y}")

        # Set WD40 native multi-size ICO icon via Win32 WM_SETICON (razor-sharp on Win11 taskbar & titlebar)
        try:
            ico_file = resource_path("assets/wd40.ico")
            if ico_file.exists() and os.name == "nt":
                self.root.iconbitmap(default=str(ico_file))
                self.root.update_idletasks()
                self._apply_win32_icons(str(ico_file))
            else:
                ico_png = resource_path("assets/wd40_icon.png")
                if ico_png.exists():
                    im = Image.open(ico_png).convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS)
                    self._app_icon = ImageTk.PhotoImage(im)
                    self.root.iconphoto(True, self._app_icon)
        except Exception:
            pass

    def _apply_win32_icons(self, ico_path: str) -> None:
        import ctypes
        user32 = ctypes.windll.user32
        hwnd = user32.GetParent(self.root.winfo_id()) or self.root.winfo_id()
        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x0010
        LR_DEFAULTSIZE = 0x0040
        WM_SETICON = 0x0080
        ICON_SMALL = 0
        ICON_BIG = 1
        big_w = max(48, user32.GetSystemMetrics(11))
        big_h = max(48, user32.GetSystemMetrics(12))
        sm_w = max(16, user32.GetSystemMetrics(49))
        sm_h = max(16, user32.GetSystemMetrics(50))
        h_big = user32.LoadImageW(None, ico_path, IMAGE_ICON, big_w, big_h, LR_LOADFROMFILE)
        h_sm = user32.LoadImageW(None, ico_path, IMAGE_ICON, sm_w, sm_h, LR_LOADFROMFILE)
        if not h_big:
            h_big = user32.LoadImageW(None, ico_path, IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE)
        if h_big:
            user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, h_big)
        if h_sm:
            user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, h_sm)
        self._win32_hicons = (h_big, h_sm)

    def _build_ui(self) -> None:
        # Seamless top bar: left wide pill icon switcher | right ↓ save location button
        topbar = tk.Frame(self.root, bg=BG_SCREEN, padx=self.PAD_X, pady=self._px(10))
        topbar.pack(fill="x")

        self._switcher = IconTabSwitcher(
            topbar,
            dd_icon_path=resource_path("assets/dd_logo.png"),
            wx_icon_path=resource_path("assets/wx_logo.png"),
            on_change=self._switch_tab,
            tab_w=self._px(54),
            tab_h=self._px(30),
            parent_bg=BG_SCREEN,
        )
        self._switcher.pack(side="left")

        self._dl_btn = DownloadTrayIcon(
            topbar, size=self._px(32), command=self._toggle_popover, parent_bg=BG_SCREEN
        )
        self._dl_btn.pack(side="right")

        # Main stacked container for tabs
        self._body_container = tk.Frame(self.root, bg=BG_SCREEN)
        self._body_container.pack(fill="both", expand=True)

        self._dd_page = tk.Frame(self._body_container, bg=BG_SCREEN)
        self._wx_page = tk.Frame(self._body_container, bg=BG_SCREEN)

        self._build_dd_page(self._dd_page)
        self._build_wx_page(self._wx_page)

        self._dd_page.pack(fill="both", expand=True)

        # Close popover on clicking outside
        self.root.bind("<Button-1>", self._on_root_click, add="+")

    def _switch_tab(self, key: str) -> None:
        self._close_popover()
        self._active_tab = key
        self._switcher.set_active(key)
        if key == "dd":
            self._wx_page.pack_forget()
            self._dd_page.pack(fill="both", expand=True)
        else:
            self._dd_page.pack_forget()
            self._wx_page.pack(fill="both", expand=True)
            self._reload_wx_videos()

    # ------------------------------------------------------------------
    # 右上角 ALD 风格「文件保存位置」悬浮卡
    # ------------------------------------------------------------------
    def _toggle_popover(self) -> None:
        if self._popover_frame is not None:
            self._close_popover()
        else:
            self._open_popover()

    def _close_popover(self) -> None:
        if self._popover_frame is not None:
            try:
                self._popover_frame.destroy()
            except Exception:
                pass
            self._popover_frame = None
        self._dl_btn.set_active(False)

    def _on_root_click(self, e: tk.Event) -> None:
        pop = self._popover_frame
        if pop is None:
            return
        w = e.widget
        if w is self._dl_btn:
            return
        cur = w
        while cur is not None:
            if cur is pop:
                return
            cur = getattr(cur, "master", None)
        self._close_popover()

    def _open_popover(self) -> None:
        self._dl_btn.set_active(True)
        pop_w = self._px(316)
        pop = tk.Frame(self.root, bg=BORDER, bd=0, padx=1, pady=1)
        inner = tk.Frame(pop, bg=BG_SURFACE, padx=self._px(16), pady=self._px(14))
        inner.pack(fill="both", expand=True)

        head = tk.Frame(inner, bg=BG_SURFACE)
        head.pack(fill="x", pady=(0, self._px(10)))
        tk.Label(
            head, text="文件保存位置", font=(FONT_FAMILY, 9, "bold"), fg=TEXT_PRIMARY, bg=BG_SURFACE
        ).pack(side="left")

        acts = tk.Frame(head, bg=BG_SURFACE)
        acts.pack(side="right")
        open_lbl = tk.Label(
            acts, text="打开目录", font=(FONT_FAMILY, 9, "bold"), fg=ACCENT_BLUE, bg=BG_SURFACE, cursor="hand2"
        )
        open_lbl.pack(side="left", padx=(0, self._px(12)))
        open_lbl.bind("<ButtonRelease-1>", lambda _e: self._open_save_dir())

        chg_lbl = tk.Label(
            acts, text="更改", font=(FONT_FAMILY, 9, "bold"), fg=ACCENT_BLUE, bg=BG_SURFACE, cursor="hand2"
        )
        chg_lbl.pack(side="left")
        chg_lbl.bind("<ButtonRelease-1>", lambda _e: self._change_save_dir())

        path_wrap = tk.Frame(inner, bg=BG_SUBTLE, padx=self._px(10), pady=self._px(8))
        path_wrap.pack(fill="x")
        self._pop_path_lbl = tk.Label(
            path_wrap,
            text=self.cfg.download_dir,
            font=("Consolas", 9),
            fg=TEXT_PRIMARY,
            bg=BG_SUBTLE,
            anchor="w",
            justify="left",
            wraplength=pop_w - self._px(58),
        )
        self._pop_path_lbl.pack(fill="x")

        tk.Label(
            inner,
            text="抖音与视频号共用",
            font=(FONT_FAMILY, 8),
            fg=TEXT_TERTIARY,
            bg=BG_SURFACE,
            anchor="w",
        ).pack(fill="x", pady=(self._px(8), 0))

        pop.place(relx=1.0, x=-self.PAD_X, y=self._px(50), anchor="ne", width=pop_w)
        pop.lift()
        self._popover_frame = pop

    def _open_save_dir(self) -> None:
        self._close_popover()
        Path(self.cfg.download_dir).mkdir(parents=True, exist_ok=True)
        open_path(self.cfg.download_dir)

    def _change_save_dir(self) -> None:
        self._close_popover()
        chosen = filedialog.askdirectory(title="选择统一保存位置", initialdir=self.cfg.download_dir)
        if not chosen:
            return
        new_dir = str(Path(chosen).resolve())
        Path(new_dir).mkdir(parents=True, exist_ok=True)
        self.cfg.download_dir = new_dir
        self.cfg.save()
        changed = sync_wx_download_dir(new_dir)
        self._append_log(f"已更新统一保存目录: {new_dir}")
        if changed and self._cached_pids:
            self._append_log("正在平滑重启视频号内核以应用新保存目录")
            self._restart_wx_core_for_dir()
        self._last_wx_fp = ()
        self._reload_wx_videos()

    def _restart_wx_core_for_dir(self) -> None:
        def job() -> None:
            for pid in self._cached_pids:
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/PID", str(pid)],
                        creationflags=_CREATE_NO_WINDOW,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except Exception:
                    pass
            time.sleep(0.6)
            if WX_EXE.exists():
                try:
                    proc = subprocess.Popen([str(WX_EXE)], cwd=str(WX_CORE_DIR), creationflags=_CREATE_NO_WINDOW)
                    self.owned_proc = proc
                except Exception as e:
                    self._post_ui(lambda: self._append_log(f"重启内核失败: {e}"))
        threading.Thread(target=job, daemon=True).start()

    # ------------------------------------------------------------------
    # 抖音页
    # ------------------------------------------------------------------
    def _build_dd_page(self, parent: tk.Frame) -> None:
        top = tk.Frame(parent, bg=BG_SCREEN, padx=self.PAD_X)
        top.pack(fill="x")

        dock = RoundedDock(top, height=self._px(60), radius=self._px(14), pad_x=self._px(12))
        dock.pack(fill="x")

        self._dd_entry = tk.Entry(
            dock.inner,
            font=(FONT_FAMILY, 11),
            bg=BG_SURFACE,
            fg=TEXT_HINT,
            bd=0,
            relief="flat",
            insertbackground=TEXT_PRIMARY,
        )
        self._dd_entry.insert(0, "粘贴抖音链接或分享口令…")
        self._dd_entry.pack(side="left", fill="x", expand=True, padx=(self._px(8), self._px(12)))
        self._dd_placeholder = True
        self._dd_entry.bind("<FocusIn>", self._dd_focus_in)
        self._dd_entry.bind("<FocusOut>", self._dd_focus_out)
        self._dd_entry.bind("<Return>", lambda _e: self._submit_dd())

        self._dd_btn = PillButton(
            dock.inner,
            text="下载",
            command=self._submit_dd,
            width=self._px(88),
            height=self._px(40),
            radius=self._px(10),
            font_size=10,
        )
        self._dd_btn.pack(side="right")

        sub = tk.Frame(top, bg=BG_SCREEN, height=self._px(30))
        sub.pack(fill="x", pady=(self._px(8), 0))
        sub.pack_propagate(False)

        left = tk.Frame(sub, bg=BG_SCREEN)
        left.pack(side="left", fill="y")
        self._watch_toggle = IOSToggle(
            left, value=self.cfg.watch_clipboard, command=self._on_watch_toggle,
            width=self._px(38), height=self._px(20), parent_bg=BG_SCREEN
        )
        self._watch_toggle.pack(side="left", pady=self._px(5))
        tk.Label(
            left, text="自动填入", font=(FONT_FAMILY, 9), fg="#3A3F47", bg=BG_SCREEN
        ).pack(side="left", padx=(self._px(8), 0))

        self._dd_status_lbl = tk.Label(
            left, text="", font=(FONT_FAMILY, 9), fg=GREEN, bg=BG_SCREEN
        )
        self._dd_status_lbl.pack(side="left", padx=(self._px(14), 0))

        right = tk.Frame(sub, bg=BG_SCREEN)
        right.pack(side="right", fill="y")
        p_lbl = tk.Label(right, text="粘贴", font=(FONT_FAMILY, 9), fg="#3A3F47", bg=BG_SCREEN, cursor="hand2")
        p_lbl.pack(side="left", padx=(0, self._px(16)))
        p_lbl.bind("<ButtonRelease-1>", lambda _e: self._paste_dd())
        s_lbl = tk.Label(right, text="设置", font=(FONT_FAMILY, 9), fg="#3A3F47", bg=BG_SCREEN, cursor="hand2")
        s_lbl.pack(side="left")
        s_lbl.bind("<ButtonRelease-1>", lambda _e: self._open_settings())

        FadeDivider(top, bg=BG_SCREEN, alpha=0.16).pack(fill="x", pady=(self._px(10), 0))

        sec = tk.Frame(top, bg=BG_SCREEN)
        sec.pack(fill="x", pady=(self._px(14), self._px(10)))
        self._dd_count_lbl = tk.Label(
            sec, text=f"最近记录 ({len(self.dd_history)})", font=(FONT_FAMILY, 10, "bold"),
            fg=TEXT_PRIMARY, bg=BG_SCREEN
        )
        self._dd_count_lbl.pack(side="left")
        clr = tk.Label(sec, text="清空", font=(FONT_FAMILY, 9), fg=TEXT_SECONDARY, bg=BG_SCREEN, cursor="hand2")
        clr.pack(side="right")
        clr.bind("<ButtonRelease-1>", lambda _e: self._clear_dd_history())

        self._dd_canvas, self._dd_grid = self._make_scroll_grid(parent)
        self._dd_canvas.bind("<Configure>", lambda e: self._on_grid_resize("dd", e.width))

    def _dd_focus_in(self, _e: tk.Event) -> None:
        if self._dd_placeholder:
            self._dd_entry.delete(0, "end")
            self._dd_entry.configure(fg=TEXT_PRIMARY)
            self._dd_placeholder = False

    def _dd_focus_out(self, _e: tk.Event) -> None:
        if not self._dd_entry.get().strip():
            self._dd_placeholder = True
            self._dd_entry.configure(fg=TEXT_HINT)
            self._dd_entry.insert(0, "粘贴抖音链接或分享口令…")

    def _paste_dd(self) -> None:
        try:
            text = self.root.clipboard_get().strip()
        except Exception:
            text = ""
        if not text:
            return
        self._dd_placeholder = False
        self._dd_entry.delete(0, "end")
        self._dd_entry.configure(fg=TEXT_PRIMARY)
        self._dd_entry.insert(0, text)

    def _on_watch_toggle(self, val: bool) -> None:
        self.cfg.watch_clipboard = val
        self.cfg.save()

    def _poll_clipboard(self) -> None:
        if self.cfg.watch_clipboard and not self._is_downloading:
            try:
                text = self.root.clipboard_get().strip()
            except Exception:
                text = ""
            if text and text != self._last_clip:
                urls = extract_douyin_urls(text)
                if urls:
                    self._last_clip = text
                    if self._dd_placeholder or not self._dd_entry.get().strip():
                        self._dd_placeholder = False
                        self._dd_entry.delete(0, "end")
                        self._dd_entry.configure(fg=TEXT_PRIMARY)
                        self._dd_entry.insert(0, text)
                        self._dd_status_lbl.configure(text="已填入链接", fg=GREEN)
        self.root.after(1200, self._poll_clipboard)

    def _submit_dd(self) -> None:
        if self._is_downloading:
            return
        raw = "" if self._dd_placeholder else self._dd_entry.get().strip()
        if not raw:
            self._dd_status_lbl.configure(text="请先粘贴链接", fg=ORANGE)
            return
        urls = extract_douyin_urls(raw)
        if not urls:
            self._dd_status_lbl.configure(text="未识别到抖音链接", fg=ORANGE)
            return
        target_url = urls[0]
        allow_rename = False
        exists = any(
            str(it.get("status") or "done") == "done" and str(it.get("url") or "").strip() == target_url
            for it in self.dd_history
        )
        if exists:
            keep = messagebox.askyesno(
                "视频已存在",
                "该链接已在下载记录中。\n是否仍要重新下载并自动加 _2 另存一份？",
                parent=self.root,
            )
            if not keep:
                self._dd_status_lbl.configure(text="已取消重复下载", fg=TEXT_SECONDARY)
                return
            allow_rename = True
        self._start_dd_download(target_url, allow_rename=allow_rename)

    def _start_dd_download(self, url: str, allow_rename: bool = False) -> None:
        self._is_downloading = True
        self._dd_btn.set_disabled(True)
        self._dd_btn.set_text("下载中")
        self._dd_status_lbl.configure(text="", fg=TEXT_SECONDARY)

        task_id = f"active_{time.time()}"
        active_item: dict = {
            "id": task_id,
            "url": url,
            "title": "正在解析作品信息…",
            "status": "downloading",
            "percent": 0.0,
            "progress_text": "正在解析…",
            "author": "",
            "time": datetime.now().strftime("%H:%M"),
            "files": [],
        }
        self._active_dd_widgets: dict = {}
        self.dd_history.insert(0, active_item)
        self._render_dd_grid()

        last_ui_t = [0.0]

        def on_prog(pct: float, done: int, total: int, spd: float, title: str) -> None:
            now = time.monotonic()
            if pct < 100.0 and (now - last_ui_t[0]) < 0.18:
                return
            last_ui_t[0] = now

            def apply() -> None:
                active_item["percent"] = max(0.0, min(100.0, pct))
                if title:
                    active_item["title"] = title
                if total > 0:
                    dmb = done / 1048576.0
                    tmb = total / 1048576.0
                    spd_txt = f" · {spd:.1f} MB/s" if spd > 0 else ""
                    active_item["progress_text"] = f"{pct:.0f}% · {dmb:.1f}/{tmb:.1f} MB{spd_txt}"
                elif done > 0:
                    active_item["progress_text"] = f"已下 {done / 1048576.0:.1f} MB"
                else:
                    active_item["progress_text"] = "正在连接…"
                self._update_active_dd_card(active_item)
            self._post_ui(apply)

        def worker() -> None:
            try:
                res: DownloadResult = download_douyin_url(
                    url, self.cfg, log_cb=self._append_log, progress_cb=on_prog, allow_rename=allow_rename
                )
            except Exception as e:
                res = DownloadResult(success=False, url=url, message=str(e))

            def finish() -> None:
                self._is_downloading = False
                self._dd_btn.set_disabled(False)
                self._dd_btn.set_text("下载")
                self._active_dd_widgets = {}
                if res.success:
                    self._dd_status_lbl.configure(text="", fg=GREEN)
                    self._dd_entry.delete(0, "end")
                    self._dd_focus_out(None)  # type: ignore[arg-type]
                    first_file = res.files[0] if res.files else ""
                    spec_txt = str(res.message or "").split("（")[0].split("(")[0].strip()
                    active_item.update({
                        "status": "done",
                        "percent": 100.0,
                        "url": res.url or url,
                        "title": Path(first_file).name if first_file else "抖音视频",
                        "author": getattr(res, "author", "") or "",
                        "time": datetime.now().strftime("%H:%M"),
                        "time_str": datetime.now().strftime("%m-%d %H:%M"),
                        "message": res.message or spec_txt,
                        "files": list(res.files),
                        "file_path": first_file,
                        "elapsed_sec": round(res.elapsed_sec or 0.0, 1),
                    })
                    self.dd_history = [h for h in self.dd_history if h.get("status") != "downloading"][:40]
                    save_history(self.dd_history)
                    self._render_dd_grid()
                else:
                    active_item["status"] = "failed"
                    active_item["progress_text"] = str(res.message or "下载失败").strip()
                    self._append_log(f"抖音下载失败: {res.message}")
                    self._render_dd_grid()
            self._post_ui(finish)

        threading.Thread(target=worker, daemon=True).start()

    def _update_active_dd_card(self, item: dict) -> None:
        w = getattr(self, "_active_dd_widgets", {}) or {}
        if not w:
            return
        title_lbl = w.get("title_lbl")
        if title_lbl and title_lbl.winfo_exists():
            title_lbl.configure(text=strip_mp4_ext(str(item.get("title") or "正在解析…")))
        pct_lbl = w.get("pct_lbl")
        if pct_lbl and pct_lbl.winfo_exists():
            pct_lbl.configure(text=str(item.get("progress_text") or ""))
        bar = w.get("bar")
        if bar and bar.winfo_exists():
            bar.delete("all")
            bw = max(1, bar.winfo_width())
            bh = max(3, bar.winfo_height())
            bar.create_rectangle(0, 0, bw, bh, fill="#E4E8EF", outline="")
            pct = float(item.get("percent") or 0.0)
            fw = int(bw * max(0.0, min(1.0, pct / 100.0)))
            if fw > 0:
                bar.create_rectangle(0, 0, fw, bh, fill=ACCENT_BLUE, outline="")

    def _clear_dd_history(self) -> None:
        self.dd_history = []
        save_history([])
        self._render_dd_grid()

    # ------------------------------------------------------------------
    # 视频号页
    # ------------------------------------------------------------------
    def _build_wx_page(self, parent: tk.Frame) -> None:
        top = tk.Frame(parent, bg=BG_SCREEN, padx=self.PAD_X)
        top.pack(fill="x")

        dock = RoundedDock(top, height=self._px(60), radius=self._px(14), pad_x=self._px(12))
        dock.pack(fill="x")

        status_wrap = tk.Frame(dock.inner, bg=BG_SURFACE)
        status_wrap.pack(side="left", fill="x", expand=True, padx=(self._px(8), self._px(12)))
        self._wx_dot_lbl = tk.Label(status_wrap, text="●", font=(FONT_FAMILY, 10), fg=TEXT_HINT, bg=BG_SURFACE)
        self._wx_dot_lbl.pack(side="left")
        self._wx_dock_lbl = tk.Label(
            status_wrap, text="未启动", font=(FONT_FAMILY, 11, "bold"), fg=TEXT_PRIMARY, bg=BG_SURFACE
        )
        self._wx_dock_lbl.pack(side="left", padx=(self._px(8), 0))

        self._wx_btn = PillButton(
            dock.inner,
            text="启动",
            command=self._toggle_wx,
            width=self._px(88),
            height=self._px(40),
            radius=self._px(10),
            font_size=10,
        )
        self._wx_btn.pack(side="right")

        sub = tk.Frame(top, bg=BG_SCREEN, height=self._px(30))
        sub.pack(fill="x", pady=(self._px(8), 0))
        sub.pack_propagate(False)

        self._wx_mode_lbl = tk.Label(sub, text="PAC 分流", font=(FONT_FAMILY, 9), fg=TEXT_SECONDARY, bg=BG_SCREEN)
        self._wx_mode_lbl.pack(side="left", pady=self._px(4))

        right = tk.Frame(sub, bg=BG_SCREEN)
        right.pack(side="right", fill="y")
        m_lbl = tk.Label(right, text="管理页", font=(FONT_FAMILY, 9), fg="#3A3F47", bg=BG_SCREEN, cursor="hand2")
        m_lbl.pack(side="left", padx=(0, self._px(16)))
        m_lbl.bind("<ButtonRelease-1>", lambda _e: webbrowser.open("http://127.0.0.1:2022/"))
        s_lbl = tk.Label(right, text="设置", font=(FONT_FAMILY, 9), fg="#3A3F47", bg=BG_SCREEN, cursor="hand2")
        s_lbl.pack(side="left")
        s_lbl.bind("<ButtonRelease-1>", lambda _e: self._open_settings())

        FadeDivider(top, bg=BG_SCREEN, alpha=0.16).pack(fill="x", pady=(self._px(10), 0))

        sec = tk.Frame(top, bg=BG_SCREEN)
        sec.pack(fill="x", pady=(self._px(14), self._px(10)))
        self._wx_count_lbl = tk.Label(
            sec, text="最近记录 (0)", font=(FONT_FAMILY, 10, "bold"), fg=TEXT_PRIMARY, bg=BG_SCREEN
        )
        self._wx_count_lbl.pack(side="left")
        clr = tk.Label(sec, text="清空", font=(FONT_FAMILY, 9), fg=TEXT_SECONDARY, bg=BG_SCREEN, cursor="hand2")
        clr.pack(side="right")
        clr.bind("<ButtonRelease-1>", lambda _e: self._clear_wx_history())

        self._wx_canvas, self._wx_grid = self._make_scroll_grid(parent)
        self._wx_canvas.bind("<Configure>", lambda e: self._on_grid_resize("wx", e.width))

    def _bootstrap_wx_core(self) -> None:
        ok, msg = ensure_wx_core(self.cfg.download_dir)
        killed = kill_stray_wx_cores(WX_EXE)
        if killed:
            self._post_ui(lambda: self._append_log(f"已接管旧版视频号内核 (PID {killed})"))
            # 接管后立即启动 WD40 自己的内核（使用 WD40 统一保存目录）
            self._post_ui(self._start_wx)
        total, fixed, _paths = scan_and_fix_engine_configs()
        self._config_total = total
        self._post_ui(lambda: self._append_log(f"视频号内核就绪: {msg}" if ok else msg))
        if fixed > 0:
            self._post_ui(lambda: self._append_log(f"已自动锁定 {fixed} 份微信 engineConfig.json"))

    def _bg_poll_loop(self) -> None:
        while not self._stop_bg:
            try:
                pids, clash_on, wx_on = get_process_state()
                self._cached_pids = pids
                self._cached_clash_on = clash_on
                self._cached_wx_on = wx_on
                fp = compute_wx_watch_fingerprint(self.cfg.download_dir)
                if fp != self._last_wx_fp:
                    self._last_wx_fp = fp
                    self._wx_dirty = True
            except Exception:
                pass
            time.sleep(2.0)

    def _on_focus_in(self, e: tk.Event) -> None:
        if e.widget is self.root and self._active_tab == "wx":
            fp = compute_wx_watch_fingerprint(self.cfg.download_dir)
            if fp != self._last_wx_fp:
                self._last_wx_fp = fp
                self._reload_wx_videos()

    def _guard_proxy(self) -> None:
        cur = read_system_proxy()
        if self._cached_clash_on:
            if self._pac_active:
                self._pac_active = False
                restore_pac_proxy(self.saved_autoconfig_url, self.saved_proxy)
                save_proxy_crash_marker(False)
                self._append_log("检测到 Clash 已启动，已关闭 PAC 切回防抢代理")
                return
            if cur and cur[0] == 1 and "2023" in cur[1]:
                restore_system_proxy(self.saved_proxy if (self.saved_proxy and "2023" not in self.saved_proxy[1]) else (0, ""))
                self._append_log("已拦截 wx_video_download 强抢系统代理")
        elif self._pac_active:
            if cur and cur[0] == 1 and "2023" in cur[1]:
                restore_system_proxy((0, ""))
            if PAC_PATH not in read_autoconfig_url():
                enable_pac_proxy()

    def _toggle_wx(self) -> None:
        if self._cached_pids:
            self._stop_wx()
        else:
            self._start_wx()

    def _start_wx(self) -> None:
        ok, msg = ensure_wx_core(self.cfg.download_dir)
        if not ok:
            messagebox.showerror("启动失败", msg)
            return
        _pids, clash_on, _wx_on = get_process_state()
        self._cached_clash_on = clash_on
        cur = read_system_proxy()
        if cur and "2023" not in cur[1]:
            self.saved_proxy = cur
        cur_ac = read_autoconfig_url()
        if cur_ac and PAC_PATH not in cur_ac and "/wxdown.pac" not in cur_ac:
            self.saved_autoconfig_url = cur_ac
        scan_and_fix_engine_configs()

        try:
            self.owned_proc = subprocess.Popen(
                [str(WX_EXE)], cwd=str(WX_CORE_DIR), creationflags=_CREATE_NO_WINDOW
            )
            self._append_log(f"已启动视频号内核 (PID {self.owned_proc.pid})")
        except Exception as e:
            messagebox.showerror("启动失败", str(e))
            return

        if clash_on:
            self._pac_active = False
            self._append_log("Clash 运行中，已启用防抢代理")
        else:
            self._pac_active = True
            pac_url = enable_pac_proxy()
            if pac_url:
                save_proxy_crash_marker(True, self.saved_autoconfig_url, self.saved_proxy)
                self._append_log(f"已启用动态 PAC 分流 ({pac_url})")
            else:
                enable_direct_proxy()
                save_proxy_crash_marker(True, self.saved_autoconfig_url, self.saved_proxy)
                self._append_log("PAC 不可用，已回退临时代理")

        for delay in (300, 800, 1500, 2600, 4500, 7000):
            self.root.after(delay, self._guard_proxy)
        self.root.after(500, self._refresh_wx_ui)

    def _stop_wx(self) -> None:
        self.owned_proc = None
        pids, _c, _w = get_process_state()
        for pid in pids:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/PID", str(pid)],
                    creationflags=_CREATE_NO_WINDOW,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                pass
        was_pac = self._pac_active
        self._pac_active = False
        restore_pac_proxy(self.saved_autoconfig_url, self.saved_proxy)
        save_proxy_crash_marker(False)
        self._append_log("已停止视频号内核并清理 PAC" if was_pac else "已停止视频号内核")
        self.root.after(300, self._refresh_wx_ui)

    def _refresh_wx_ui(self) -> None:
        if self._wx_dirty:
            self._wx_dirty = False
            self._reload_wx_videos()
        pids = self._cached_pids
        mode_txt = "Clash 分流" if self._cached_clash_on else "PAC 分流"
        self._wx_mode_lbl.configure(text=mode_txt)

        if pids:
            if not self._cached_clash_on and not self._pac_active:
                cur = read_system_proxy()
                if cur and "2023" not in cur[1]:
                    self.saved_proxy = cur
                self._pac_active = True
                if enable_pac_proxy():
                    save_proxy_crash_marker(True, self.saved_autoconfig_url, self.saved_proxy)
            else:
                self._guard_proxy()
            self._wx_btn.set_text("停止")
            self._wx_dot_lbl.configure(fg=GREEN)
            self._wx_dock_lbl.configure(text="运行中", fg=GREEN)
        else:
            if self._pac_active:
                self._pac_active = False
                restore_pac_proxy(self.saved_autoconfig_url, self.saved_proxy)
                save_proxy_crash_marker(False)
            self._wx_btn.set_text("启动")
            self._wx_dot_lbl.configure(fg=TEXT_HINT)
            self._wx_dock_lbl.configure(text="未启动", fg=TEXT_PRIMARY)
        self.root.after(1200, self._refresh_wx_ui)

    def _dd_file_set(self) -> set[str]:
        out: set[str] = set()
        for it in self.dd_history:
            fp = self._resolve_item_file(it)
            if fp:
                try:
                    out.add(str(Path(fp).resolve()).lower())
                except Exception:
                    out.add(fp.lower())
        return out

    def _wx_exclude_set(self) -> set[str]:
        out = self._dd_file_set()
        for p in (self.cfg.wx_hidden_files or []):
            if p:
                out.add(str(p).lower())
        return out

    def _reload_wx_videos(self) -> None:
        self.wx_history = scan_wx_videos(
            self.cfg.download_dir,
            hidden_before=self.cfg.wx_hidden_before,
            limit=32,
            exclude_paths=self._wx_exclude_set(),
        )
        self._wx_count_lbl.configure(text=f"最近记录 ({len(self.wx_history)})")
        self._render_wx_grid()

    def _delete_single_card(self, which: str, item: dict) -> None:
        if which == "dd":
            self.dd_history = [h for h in self.dd_history if h is not item]
            save_history(self.dd_history)
            self._render_dd_grid()
        else:
            fp = self._resolve_item_file(item)
            if fp:
                try:
                    norm = str(Path(fp).resolve()).lower()
                except Exception:
                    norm = fp.lower()
                if norm not in [x.lower() for x in self.cfg.wx_hidden_files]:
                    self.cfg.wx_hidden_files.append(norm)
                    self.cfg.save()
            self.wx_history = [h for h in self.wx_history if h is not item]
            self._render_wx_grid()

    def _on_global_wheel(self, e: tk.Event) -> None:
        if self._settings_win is not None and self._settings_win.winfo_exists():
            return
        canvas = self._dd_canvas if self._active_tab == "dd" else self._wx_canvas
        bbox = canvas.bbox("all")
        if not bbox:
            return
        content_h = bbox[3] - bbox[1]
        if content_h <= canvas.winfo_height() + 4:
            return
        step = -1 if e.delta > 0 else 1
        canvas.yview_scroll(step * 2, "units")

    def _clear_wx_history(self) -> None:
        self.cfg.wx_hidden_before = time.time()
        self.cfg.save()
        self.wx_history = []
        self._wx_count_lbl.configure(text="最近记录 (0)")
        self._render_wx_grid()

    # ------------------------------------------------------------------
    # 统一 4 列 1:1 毛玻璃正方形同行等高卡片网格
    # ------------------------------------------------------------------
    def _make_scroll_grid(self, parent: tk.Frame) -> tuple[tk.Canvas, tk.Frame]:
        wrap = tk.Frame(parent, bg=BG_SCREEN)
        wrap.pack(fill="both", expand=True, padx=(self.PAD_X, self._px(8)))
        canvas = tk.Canvas(wrap, bg=BG_SCREEN, highlightthickness=0, bd=0)
        vbar = tk.Scrollbar(wrap, orient="vertical", command=canvas.yview, width=self._px(10))
        canvas.configure(yscrollcommand=vbar.set)
        vbar.pack(side="right", fill="y", padx=(self._px(8), 0))
        canvas.pack(side="left", fill="both", expand=True)
        grid = tk.Frame(canvas, bg=BG_SCREEN)
        win_id = canvas.create_window(0, 0, anchor="nw", window=grid)
        grid._win_id = win_id  # type: ignore[attr-defined]
        grid.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        return canvas, grid

    def _on_grid_resize(self, which: str, width: int) -> None:
        canvas = self._dd_canvas if which == "dd" else self._wx_canvas
        grid = self._dd_grid if which == "dd" else self._wx_grid
        usable_w = max(200, width - self._px(4))
        canvas.itemconfigure(grid._win_id, width=usable_w)  # type: ignore[attr-defined]
        new_cols = max(2, min(5, (usable_w + self.GAP) // (self._px(230) + self.GAP)))
        new_card_w = max(self._px(180), (usable_w - self.GAP * (new_cols - 1)) // new_cols)
        if abs(new_card_w - self.CARD_W) > 6 or new_cols != self.COLS:
            self.COLS = new_cols
            self.CARD_W = new_card_w
            self.COVER_W = new_card_w
            self.COVER_H = new_card_w
            self._photo_refs.clear()
            if which == "dd":
                self._render_dd_grid()
            else:
                self._render_wx_grid()

    def _render_dd_grid(self) -> None:
        self._dd_count_lbl.configure(text=f"最近记录 ({len(self.dd_history)})")
        self._render_grid(self._dd_grid, self.dd_history, "暂无下载记录", which="dd")

    def _render_wx_grid(self) -> None:
        self._wx_count_lbl.configure(text=f"最近记录 ({len(self.wx_history)})")
        self._render_grid(self._wx_grid, self.wx_history, "暂无视频记录", which="wx")

    def _render_grid(self, grid: tk.Frame, items: list[dict], empty_text: str, which: str = "dd") -> None:
        for w in grid.winfo_children():
            w.destroy()
        if not items:
            tk.Label(
                grid, text=empty_text, font=(FONT_FAMILY, 10), fg=TEXT_HINT, bg=BG_SCREEN, pady=self._px(48)
            ).grid(row=0, column=0, sticky="w")
            return
        cols = max(1, self.COLS)
        for r_idx in range(0, len(items), cols):
            self._build_card_row(grid, items[r_idx : r_idx + cols], r_idx // cols, which=which)

    def _resolve_item_file(self, item: dict) -> str:
        fp = str(item.get("file_path") or "").strip()
        if fp:
            return fp
        files = item.get("files")
        if isinstance(files, list) and files:
            return str(files[0] or "").strip()
        return ""

    def _apply_del_contrast(self, canvas: tk.Canvas, line_ids: list[int], luma: float) -> None:
        if not line_ids or not canvas.winfo_exists():
            return
        fg = "#FFFFFF" if luma < 145.0 else "#141518"
        for lid in line_ids:
            try:
                canvas.itemconfigure(lid, fill=fg)
            except Exception:
                pass

    def _ensure_cover_async(
        self,
        item: dict,
        canvas: tk.Canvas,
        img_id: int,
        del_line_ids: Optional[list[int]] = None,
    ) -> None:
        fp = str(item.get("cover_path") or self._resolve_item_file(item) or "")
        if not fp:
            return
        cache_key = f"{fp}|{self.COVER_W}"
        if cache_key in self._photo_refs:
            canvas.itemconfigure(img_id, image=self._photo_refs[cache_key])
            if del_line_ids and cache_key in self._photo_lumas:
                self._apply_del_contrast(canvas, del_line_ids, self._photo_lumas[cache_key])
            return
        if cache_key in self._thumb_pending:
            return
        self._thumb_pending.add(cache_key)

        def job() -> None:
            thumb_path = extract_windows_thumb(fp, THUMB_CACHE_DIR)
            if not thumb_path:
                self._thumb_pending.discard(cache_key)
                return

            def apply() -> None:
                try:
                    photo, luma = compose_blur_cover_with_luma(thumb_path, self.COVER_W, self.COVER_H, top_radius=self._px(12))
                    self._photo_refs[cache_key] = photo
                    self._photo_lumas[cache_key] = luma
                    if canvas.winfo_exists():
                        canvas.itemconfigure(img_id, image=photo)
                        if del_line_ids:
                            self._apply_del_contrast(canvas, del_line_ids, luma)
                except Exception:
                    pass
                finally:
                    self._thumb_pending.discard(cache_key)
            self._post_ui(apply)

        threading.Thread(target=job, daemon=True).start()

    def _build_card_row(self, grid: tk.Frame, row_items: list[dict], row: int, which: str = "dd") -> None:
        cw, ch = self.COVER_W, self.COVER_H
        top_r = self._px(12)
        pad_x = self._px(12)
        pad_y_top = self._px(12)
        pad_y_bot = self._px(11)
        body_w = cw - pad_x * 2

        cards_info: list[tuple[tk.Canvas, tk.Frame, int, dict]] = []
        max_body_h = self._px(96)

        for col, item in enumerate(row_items):
            outer = tk.Canvas(grid, width=cw, height=ch + self._px(108), bg=BG_SCREEN, highlightthickness=0, bd=0)
            outer.grid(
                row=row,
                column=col,
                padx=(0, self.GAP if col < self.COLS - 1 else 0),
                pady=(0, self.GAP),
                sticky="nw",
            )
            body = tk.Frame(outer, bg=BG_SURFACE)

            title_raw = strip_mp4_ext(str(item.get("title") or Path(self._resolve_item_file(item) or "视频").name))
            title_lbl = tk.Label(
                body,
                text=title_raw,
                font=(FONT_FAMILY, 9, "bold"),
                fg=TEXT_PRIMARY,
                bg=BG_SURFACE,
                anchor="w",
                justify="left",
                wraplength=body_w,
            )
            title_lbl.pack(fill="x", anchor="w")

            status = str(item.get("status") or "done")
            if status in ("downloading", "failed"):
                foot = tk.Frame(body, bg=BG_SURFACE)
                foot.pack(side="bottom", fill="x", pady=(self._px(10), 0))
                bar = tk.Canvas(foot, height=self._px(4), bg="#E4E8EF", highlightthickness=0, bd=0)
                bar.pack(fill="x", pady=(0, self._px(6)))
                pct = float(item.get("percent") or 0.0)
                if status == "downloading" and pct > 0:
                    bar.update_idletasks()
                    bw = max(body_w, bar.winfo_width())
                    bar.create_rectangle(0, 0, int(bw * min(1.0, pct / 100.0)), self._px(4), fill=ACCENT_BLUE, outline="")
                elif status == "failed":
                    bar.create_rectangle(0, 0, body_w, self._px(4), fill=ORANGE, outline="")
                pct_lbl = tk.Label(
                    foot,
                    text=str(item.get("progress_text") or ("下载失败" if status == "failed" else "正在解析…")),
                    font=(FONT_FAMILY, 8, "bold" if status == "downloading" else "normal"),
                    fg=ACCENT_BLUE if status == "downloading" else ORANGE,
                    bg=BG_SURFACE,
                    anchor="w",
                    justify="left",
                    wraplength=body_w,
                )
                pct_lbl.pack(fill="x", anchor="w")
                if status == "downloading":
                    self._active_dd_widgets = {"title_lbl": title_lbl, "pct_lbl": pct_lbl, "bar": bar}
            else:
                author = str(item.get("author") or "").strip()
                tstr = str(item.get("time_str") or item.get("time") or item.get("created_at") or "").strip()
                if author and tstr:
                    meta_txt = f"@{author} · {tstr}"
                elif author:
                    meta_txt = f"@{author}"
                else:
                    meta_txt = tstr
                if meta_txt:
                    tk.Label(
                        body,
                        text=meta_txt,
                        font=(FONT_FAMILY, 8),
                        fg=TEXT_TERTIARY,
                        bg=BG_SURFACE,
                        anchor="w",
                    ).pack(fill="x", anchor="w", pady=(self._px(5), 0))

                foot = tk.Frame(body, bg=BG_SURFACE)
                foot.pack(side="bottom", fill="x", pady=(self._px(8), 0))

                spec_parts = []
                if item.get("resolution"):
                    spec_parts.append(str(item["resolution"]))
                if item.get("size_mb"):
                    spec_parts.append(f"{float(item['size_mb']):.1f} MB")
                spec_txt = " · ".join(spec_parts)
                if not spec_txt and item.get("message"):
                    msg_raw = str(item["message"]).split("（")[0].split("(")[0].strip()
                    for pfx in ("已完成，", "已完成,", "已完成 "):
                        if msg_raw.startswith(pfx):
                            msg_raw = msg_raw[len(pfx):].strip()
                    if msg_raw:
                        spec_txt = msg_raw
                if not spec_txt:
                    spec_txt = "视频"
                tk.Label(
                    foot, text=spec_txt, font=(FONT_FAMILY, 8), fg=TEXT_MUTED, bg=BG_SURFACE, anchor="w"
                ).pack(side="left")

                fp = self._resolve_item_file(item)
                btns = tk.Frame(foot, bg=BG_SURFACE)
                btns.pack(side="right")
                PillButton(
                    btns,
                    text="位置",
                    command=lambda p=fp: reveal_in_folder(p),
                    width=self._px(44),
                    height=self._px(26),
                    radius=self._px(6),
                    bg="#F2F4F7",
                    hover_bg="#E4E7EC",
                    fg="#1F2329",
                    font_size=8,
                    parent_bg=BG_SURFACE,
                ).pack(side="left", padx=(0, self._px(5)))
                PillButton(
                    btns,
                    text="打开",
                    command=lambda p=fp: open_path(p),
                    width=self._px(44),
                    height=self._px(26),
                    radius=self._px(6),
                    bg=ACCENT_DARK,
                    hover_bg=ACCENT_DARK_HOVER,
                    fg="#FFFFFF",
                    font_size=8,
                    parent_bg=BG_SURFACE,
                ).pack(side="left")

            body.update_idletasks()
            req_h = max(self._px(92), body.winfo_reqheight())
            if req_h > max_body_h:
                max_body_h = req_h
            cards_info.append((outer, body, col, item))

        # Apply equalized height across the whole row
        card_h = ch + pad_y_top + max_body_h + pad_y_bot
        ph = make_placeholder_cover(cw, ch, top_radius=top_r)
        self._photo_refs[f"_ph_{cw}"] = ph
        bg_card = make_rounded_image(cw, card_h, top_r, BG_SURFACE, BG_SCREEN)
        self._photo_refs[f"_bg_{cw}_{card_h}"] = bg_card

        for outer, body, _col, item in cards_info:
            outer.configure(height=card_h)
            outer.create_image(0, 0, anchor="nw", image=bg_card)
            img_id = outer.create_image(0, 0, anchor="nw", image=ph)
            outer.create_window(pad_x, ch + pad_y_top, anchor="nw", window=body, width=body_w, height=max_body_h)

            # 悬停卡片时右上角显示自适应明暗反色极简 ×（深底白 × / 浅底黑 ×，仅删界面记录不删文件）
            del_line_ids: list[int] = []
            if str(item.get("status") or "done") != "downloading":
                x_hit = self._px(28)
                x_pad = self._px(6)
                x_arm = self._px(5)
                x_cx = cw - x_pad - x_hit // 2
                x_cy = x_pad + x_hit // 2
                hit_rect = outer.create_rectangle(
                    x_cx - x_hit // 2, x_cy - x_hit // 2, x_cx + x_hit // 2, x_cy + x_hit // 2,
                    fill="", outline="", state="hidden", tags="del_btn",
                )
                l1 = outer.create_line(
                    x_cx - x_arm, x_cy - x_arm, x_cx + x_arm, x_cy + x_arm,
                    fill="#141518", width=max(1.6, self._px(2)), capstyle="round",
                    state="hidden", tags="del_btn",
                )
                l2 = outer.create_line(
                    x_cx + x_arm, x_cy - x_arm, x_cx - x_arm, x_cy + x_arm,
                    fill="#141518", width=max(1.6, self._px(2)), capstyle="round",
                    state="hidden", tags="del_btn",
                )
                del_line_ids = [l1, l2]
                del_items = [hit_rect, l1, l2]
                outer.tag_bind("del_btn", "<ButtonRelease-1>", lambda _e, w=which, it=item: self._delete_single_card(w, it))

                def _show_del(_e: tk.Event, cv: tk.Canvas = outer, ids: list[int] = del_items) -> None:
                    try:
                        for i in ids:
                            cv.itemconfigure(i, state="normal")
                            cv.tag_raise(i)
                    except Exception:
                        pass

                def _hide_del(e: tk.Event, cv: tk.Canvas = outer, ids: list[int] = del_items) -> None:
                    try:
                        rx, ry = cv.winfo_rootx(), cv.winfo_rooty()
                        rw, rh = cv.winfo_width(), cv.winfo_height()
                        if rx <= e.x_root < rx + rw and ry <= e.y_root < ry + rh:
                            return
                        for i in ids:
                            cv.itemconfigure(i, state="hidden")
                    except Exception:
                        pass

                def _bind_hover_recursive(widget: tk.Misc) -> None:
                    widget.bind("<Enter>", _show_del, add="+")
                    widget.bind("<Leave>", _hide_del, add="+")
                    for ch_w in widget.winfo_children():
                        _bind_hover_recursive(ch_w)

                _bind_hover_recursive(outer)
                _bind_hover_recursive(body)

            self._ensure_cover_async(item, outer, img_id, del_line_ids=del_line_ids or None)

    # ------------------------------------------------------------------
    # 设置弹窗（收纳引擎版本、根证书、Clash 规则导出与日志）
    # ------------------------------------------------------------------
    def _open_settings(self) -> None:
        self._close_popover()
        if self._settings_win is not None and self._settings_win.winfo_exists():
            self._settings_win.lift()
            return
        win = tk.Toplevel(self.root)
        self._settings_win = win
        win.title("设置")
        win.configure(bg=BG_SCREEN)
        win.geometry(f"{self._px(420)}x{self._px(510)}")
        win.resizable(False, False)
        win.transient(self.root)

        pad = tk.Frame(win, bg=BG_SCREEN, padx=self._px(20), pady=self._px(16))
        pad.pack(fill="both", expand=True)

        # Douyin engine row
        tk.Label(pad, text="抖音引擎", font=(FONT_FAMILY, 9, "bold"), fg=TEXT_PRIMARY, bg=BG_SCREEN).pack(anchor="w")
        r1 = tk.Frame(pad, bg=BG_SCREEN, pady=self._px(6))
        r1.pack(fill="x")
        f2_lbl = tk.Label(r1, text=f"f2 {get_f2_version()}", font=(FONT_FAMILY, 9), fg=TEXT_SECONDARY, bg=BG_SCREEN)
        f2_lbl.pack(side="left")

        def upgrade_f2() -> None:
            f2_lbl.configure(text="正在检查更新…")
            def job() -> None:
                ok, msg = install_or_upgrade_f2(log_cb=self._append_log)
                self._post_ui(lambda: f2_lbl.configure(text=f"f2 {get_f2_version()}" if ok else msg[:24]))
            threading.Thread(target=job, daemon=True).start()

        PillButton(r1, text="更新", command=upgrade_f2, width=self._px(64), height=self._px(28), radius=self._px(7), font_size=8, parent_bg=BG_SCREEN).pack(side="right")

        FadeDivider(pad, bg=BG_SCREEN, alpha=0.14).pack(fill="x", pady=self._px(8))

        # Root cert row
        tk.Label(pad, text="视频号本地证书", font=(FONT_FAMILY, 9, "bold"), fg=TEXT_PRIMARY, bg=BG_SCREEN).pack(anchor="w")
        r2 = tk.Frame(pad, bg=BG_SCREEN, pady=self._px(6))
        r2.pack(fill="x")
        cert_ok = check_root_cert_installed()
        cert_lbl = tk.Label(
            r2, text="已信任" if cert_ok else "未安装（首次使用需信任）",
            font=(FONT_FAMILY, 9), fg=GREEN if cert_ok else ORANGE, bg=BG_SCREEN
        )
        cert_lbl.pack(side="left")

        def do_install_cert() -> None:
            ok, msg = install_root_cert()
            cert_lbl.configure(text="已信任" if ok else "安装失败", fg=GREEN if ok else ORANGE)
            self._append_log(msg)

        PillButton(r2, text="安装证书", command=do_install_cert, width=self._px(72), height=self._px(28), radius=self._px(7), font_size=8, parent_bg=BG_SCREEN).pack(side="right")

        FadeDivider(pad, bg=BG_SCREEN, alpha=0.14).pack(fill="x", pady=self._px(8))

        # WeChat config & Clash export
        tk.Label(pad, text="分流与内核", font=(FONT_FAMILY, 9, "bold"), fg=TEXT_PRIMARY, bg=BG_SCREEN).pack(anchor="w")
        r3 = tk.Frame(pad, bg=BG_SCREEN, pady=self._px(6))
        r3.pack(fill="x")
        tk.Label(r3, text=f"微信配置已锁定 {self._config_total} 份", font=(FONT_FAMILY, 9), fg=TEXT_SECONDARY, bg=BG_SCREEN).pack(side="left")
        PillButton(r3, text="打开内核", command=lambda: open_path(str(WX_CORE_DIR)), width=self._px(72), height=self._px(28), radius=self._px(7), bg="#F2F4F7", hover_bg="#E4E7EC", fg=TEXT_PRIMARY, font_size=8, parent_bg=BG_SCREEN).pack(side="right", padx=(self._px(6), 0))

        def do_export_clash() -> None:
            out = filedialog.asksaveasfilename(
                title="导出 Clash 自动分流规则",
                initialfile="视频号自动分流.yaml",
                defaultextension=".yaml",
                filetypes=[("YAML", "*.yaml")],
            )
            if out:
                export_clash_yaml(Path(out))
                self._append_log(f"已导出 Clash 分流规则: {out}")

        PillButton(r3, text="导出Clash", command=do_export_clash, width=self._px(76), height=self._px(28), radius=self._px(7), bg="#F2F4F7", hover_bg="#E4E7EC", fg=TEXT_PRIMARY, font_size=8, parent_bg=BG_SCREEN).pack(side="right")

        FadeDivider(pad, bg=BG_SCREEN, alpha=0.14).pack(fill="x", pady=self._px(8))

        tk.Label(pad, text="运行日志", font=(FONT_FAMILY, 9, "bold"), fg=TEXT_PRIMARY, bg=BG_SCREEN).pack(anchor="w")
        lbox = tk.Text(pad, height=10, font=("Consolas", 8), bg="#141518", fg="#F5F5F7", bd=0, padx=8, pady=6)
        lbox.pack(fill="both", expand=True, pady=(self._px(6), self._px(10)))
        if self._log_lines:
            lbox.insert("1.0", "\n".join(self._log_lines) + "\n")
            lbox.see("end")
        lbox.configure(state="disabled")
        self._settings_log_text = lbox

        PillButton(pad, text="完成", command=win.destroy, width=self._px(78), height=self._px(34), radius=self._px(8), font_size=9, parent_bg=BG_SCREEN).pack(side="right")

    def _on_close(self) -> None:
        self._stop_bg = True
        cur = read_system_proxy()
        has_2023 = bool(cur and "2023" in cur[1])
        has_pac = PAC_PATH in read_autoconfig_url()
        if (self.owned_proc is not None and self.owned_proc.poll() is None) or self._pac_active:
            self._stop_wx()
        elif has_2023 or has_pac:
            restore_pac_proxy(self.saved_autoconfig_url, self.saved_proxy)
            save_proxy_crash_marker(False)
        self.root.destroy()


def main() -> None:
    enable_dpi_awareness()
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("WD40.VideoDownloader")
        except Exception:
            pass
    root = tk.Tk()
    WD40App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
