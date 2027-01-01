# -*- coding: utf-8 -*-
"""WD40 共享 UI 组件库（1:1 对齐定稿 merged_preview.html，去 AI 味扁平克制风）。"""

from __future__ import annotations

import ctypes
import hashlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional

import tkinter as tk
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageTk

# ---------------------------------------------------------------------------
# 统一设计令牌
# ---------------------------------------------------------------------------
BG_SCREEN = "#EEF1F5"
BG_SURFACE = "#FFFFFF"
BG_TRACK = "#E4E8EF"
BG_SUBTLE = "#F4F6F9"
BG_HOVER = "#E8ECF2"
BORDER = "#E2E6ED"

TEXT_PRIMARY = "#141518"
TEXT_SECONDARY = "#68707C"
TEXT_TERTIARY = "#7B838E"
TEXT_MUTED = "#8A929D"
TEXT_HINT = "#9AA2AE"

ACCENT_DARK = "#141518"
ACCENT_DARK_HOVER = "#2A2D33"
ACCENT_BLUE = "#2563EB"
ACCENT_BLUE_BG = "#EEF2FF"
GREEN = "#16A34A"
TOGGLE_ON = "#22C55E"
ORANGE = "#D97706"
RED = "#DC2626"

FONT_FAMILY = "Microsoft YaHei UI"
_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

_ROUND_CACHE: dict[tuple, ImageTk.PhotoImage] = {}


def resource_path(rel_path: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / rel_path


def enable_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def strip_mp4_ext(name: str) -> str:
    low = name.lower()
    for ext in (".mp4", ".mov", ".mkv", ".webm", ".avi"):
        if low.endswith(ext):
            return name[: -len(ext)]
    return name


def open_path(path_str: str) -> None:
    p = Path(path_str)
    if not p.exists():
        return
    try:
        if os.name == "nt":
            os.startfile(str(p))
        else:
            subprocess.Popen(["xdg-open", str(p)])
    except Exception:
        pass


def reveal_in_folder(path_str: str) -> None:
    """在资源管理器中精确打开所在文件夹并高亮选中文件（兼容空格/# /逗号/中文/Emoji）。"""
    p = Path(path_str)
    if not p.exists():
        if p.parent.exists() and os.name == "nt":
            subprocess.Popen(f'explorer.exe "{p.parent}"')
        return
    if os.name != "nt":
        return
    if p.is_dir():
        subprocess.Popen(f'explorer.exe "{p}"')
        return
    # 1. 优先用 Win32 Shell SHOpenFolderAndSelectItems，彻底绕开 explorer.exe 参数引号解析 bug
    try:
        shell32 = ctypes.windll.shell32
        ole32 = ctypes.windll.ole32
        shell32.ILCreateFromPathW.argtypes = [ctypes.c_wchar_p]
        shell32.ILCreateFromPathW.restype = ctypes.c_void_p
        shell32.ILFree.argtypes = [ctypes.c_void_p]
        shell32.SHOpenFolderAndSelectItems.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_ulong
        ]
        shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long
        ole32.CoInitialize(None)
        pidl = shell32.ILCreateFromPathW(str(p.resolve()))
        if pidl:
            try:
                hr = shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0)
                if hr == 0:
                    return
            finally:
                shell32.ILFree(pidl)
    except Exception:
        pass
    # 2. 兜底：原始字符串传参（引号只包路径，不包 /select,）
    try:
        subprocess.Popen(f'explorer.exe /select,"{p.resolve()}"')
    except Exception:
        try:
            subprocess.Popen(f'explorer.exe "{p.parent.resolve()}"')
        except Exception:
            pass


def make_rounded_image(
    width: int,
    height: int,
    radius: int,
    fill: str,
    outer_bg: str,
    border: Optional[str] = None,
    border_width: int = 0,
    scale: int = 2,
) -> ImageTk.PhotoImage:
    key = (width, height, radius, fill, outer_bg, border, border_width, scale)
    cached = _ROUND_CACHE.get(key)
    if cached is not None:
        return cached
    sw, sh = max(2, width * scale), max(2, height * scale)
    sr = max(0, radius * scale)
    img = Image.new("RGB", (sw, sh), outer_bg)
    draw = ImageDraw.Draw(img)
    if border and border_width > 0:
        bw = border_width * scale
        draw.rounded_rectangle((0, 0, sw - 1, sh - 1), radius=sr, fill=border)
        draw.rounded_rectangle(
            (bw, bw, sw - 1 - bw, sh - 1 - bw),
            radius=max(0, sr - bw),
            fill=fill,
        )
    else:
        draw.rounded_rectangle((0, 0, sw - 1, sh - 1), radius=sr, fill=fill)
    out = img.resize((max(1, width), max(1, height)), Image.Resampling.LANCZOS)
    photo = ImageTk.PhotoImage(out)
    if len(_ROUND_CACHE) > 256:
        _ROUND_CACHE.clear()
    _ROUND_CACHE[key] = photo
    return photo


def extract_windows_thumb(media_path: str, cache_dir: Path) -> Optional[Path]:
    """零依赖调用 Windows Shell IShellItemImageFactory 提取视频/图片缩略图。"""
    p = Path(media_path)
    if not p.exists():
        return None
    if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".bmp"):
        return p
    if os.name != "nt":
        return None
    cache_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.md5(f"{p}|{p.stat().st_mtime_ns}".encode("utf-8", errors="ignore")).hexdigest()[:16]
    out_path = cache_dir / f"thumb_{digest}.png"
    if out_path.exists() and out_path.stat().st_size > 200:
        return out_path

    # Uses PowerShell + IShellItemImageFactory (zero external ffmpeg/cv2 dependency)
    ps = r"""
$ErrorActionPreference = 'Stop'
$src = $env:WD40_THUMB_SRC
$dst = $env:WD40_THUMB_DST
Add-Type -AssemblyName System.Drawing
$code = @'
using System;
using System.Runtime.InteropServices;
using System.Drawing;
public static class ShellThumb {
    [StructLayout(LayoutKind.Sequential)]
    public struct SIZE { public int cx; public int cy; }
    [ComImport, Guid("bcc18b79-ba16-442f-80c4-8a59c30c463b"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IShellItemImageFactory {
        void GetImage([In] SIZE size, [In] int flags, out IntPtr phbm);
    }
    [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = false)]
    public static extern void SHCreateItemFromParsingName(
        string pszPath, IntPtr pbc,
        [MarshalAs(UnmanagedType.LPStruct)] Guid riid,
        out IShellItemImageFactory ppv);
    [DllImport("gdi32.dll")]
    public static extern bool DeleteObject(IntPtr hObject);
    public static Bitmap Grab(string path, int size) {
        Guid iid = new Guid("bcc18b79-ba16-442f-80c4-8a59c30c463b");
        IShellItemImageFactory f;
        SHCreateItemFromParsingName(path, IntPtr.Zero, iid, out f);
        IntPtr hbm = IntPtr.Zero;
        f.GetImage(new SIZE { cx = size, cy = size }, 0x0, out hbm);
        if (hbm == IntPtr.Zero) return null;
        try { return Image.FromHbitmap(hbm); }
        finally { DeleteObject(hbm); }
    }
}
'@
Add-Type -TypeDefinition $code -ReferencedAssemblies System.Drawing
$bmp = [ShellThumb]::Grab($src, 512)
if ($null -ne $bmp) {
    $bmp.Save($dst, [System.Drawing.Imaging.ImageFormat]::Png)
    $bmp.Dispose()
}
"""
    env = os.environ.copy()
    env["WD40_THUMB_SRC"] = str(p)
    env["WD40_THUMB_DST"] = str(out_path)
    try:
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps],
            env=env,
            creationflags=_CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=12,
        )
        if out_path.exists() and out_path.stat().st_size > 200:
            return out_path
    except Exception:
        pass
    return None


def compose_blur_cover_with_luma(
    img_path: Path, cw: int, ch: int, top_radius: int = 12
) -> tuple[ImageTk.PhotoImage, float]:
    """统一 1:1 正方形封面：同图高斯模糊铺底（零黑边）+ 前景完整居中 + 仅顶部圆角，并返回右上角平均亮度。"""
    src = Image.open(img_path).convert("RGB")
    sw, sh = src.size

    bg_scale = max(cw / max(1, sw), ch / max(1, sh))
    bw, bh = max(cw, int(sw * bg_scale)), max(ch, int(sh * bg_scale))
    bg = src.resize((bw, bh), Image.Resampling.BILINEAR)
    bx0, by0 = (bw - cw) // 2, (bh - ch) // 2
    bg = bg.crop((bx0, by0, bx0 + cw, by0 + ch))
    bg = bg.filter(ImageFilter.GaussianBlur(radius=18))
    bg = ImageEnhance.Color(bg).enhance(1.18)
    bg = ImageEnhance.Brightness(bg).enhance(0.92)

    fg_scale = min(cw / max(1, sw), ch / max(1, sh))
    fw, fh = max(1, int(sw * fg_scale)), max(1, int(sh * fg_scale))
    fg = src.resize((fw, fh), Image.Resampling.LANCZOS)
    bg.paste(fg, ((cw - fw) // 2, (ch - fh) // 2))

    # 采样封面右上角 36x36 感知亮度（用于右上角 × 自动反色）
    rx0 = max(0, cw - 44)
    rx1 = max(rx0 + 1, cw - 8)
    ry0 = 8
    ry1 = min(ch, 44)
    patch = bg.crop((rx0, ry0, rx1, ry1)).convert("RGB")
    pxs = list(patch.getdata())
    if pxs:
        luma = sum(0.299 * r + 0.587 * g + 0.114 * b for r, g, b in pxs) / len(pxs)
    else:
        luma = 200.0

    if top_radius > 0:
        scale = 2
        mask = Image.new("L", (cw * scale, ch * scale), 0)
        d = ImageDraw.Draw(mask)
        tr = top_radius * scale
        d.rounded_rectangle((0, 0, cw * scale - 1, ch * scale - 1), radius=tr, fill=255)
        d.rectangle((0, ch * scale // 2, cw * scale - 1, ch * scale - 1), fill=255)
        mask = mask.resize((cw, ch), Image.Resampling.LANCZOS)
        base = Image.new("RGB", (cw, ch), BG_SCREEN)
        base.paste(bg, (0, 0), mask)
        bg = base

    return ImageTk.PhotoImage(bg), float(luma)


def compose_blur_cover(img_path: Path, cw: int, ch: int, top_radius: int = 12) -> ImageTk.PhotoImage:
    photo, _luma = compose_blur_cover_with_luma(img_path, cw, ch, top_radius=top_radius)
    return photo


def make_placeholder_cover(cw: int, ch: int, top_radius: int = 12) -> ImageTk.PhotoImage:
    return make_rounded_image(cw, ch, top_radius, "#E8ECF2", BG_SCREEN)


class PillButton(tk.Canvas):
    def __init__(
        self,
        master: tk.Misc,
        text: str,
        command: Optional[Callable[[], None]] = None,
        width: int = 86,
        height: int = 38,
        radius: int = 10,
        bg: str = ACCENT_DARK,
        hover_bg: str = ACCENT_DARK_HOVER,
        fg: str = "#FFFFFF",
        font_size: int = 9,
        bold: bool = True,
        parent_bg: str = BG_SURFACE,
        border: Optional[str] = None,
    ) -> None:
        super().__init__(
            master,
            width=width,
            height=height,
            bg=parent_bg,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._text = text
        self._cmd = command
        self._bw = width
        self._bh = height
        self._r = radius
        self._bg = bg
        self._hover_bg = hover_bg
        self._fg = fg
        self._font_size = font_size
        self._bold = bold
        self._parent_bg = parent_bg
        self._border = border
        self._hover = False
        self._disabled = False
        self._photo: Optional[ImageTk.PhotoImage] = None
        self._render()
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self.bind("<ButtonRelease-1>", self._on_click)

    def _set_hover(self, h: bool) -> None:
        if self._hover != h:
            self._hover = h
            self._render()

    def _on_click(self, _e: tk.Event) -> None:
        if not self._disabled and self._cmd:
            self._cmd()

    def set_text(self, text: str) -> None:
        if self._text != text:
            self._text = text
            self._render()

    def set_disabled(self, disabled: bool) -> None:
        if self._disabled != disabled:
            self._disabled = disabled
            self.configure(cursor="" if disabled else "hand2")
            self._render()

    def _render(self) -> None:
        self.delete("all")
        fill = "#D1D5DB" if self._disabled else (self._hover_bg if self._hover else self._bg)
        bw = 1 if self._border else 0
        self._photo = make_rounded_image(
            self._bw, self._bh, self._r, fill, self._parent_bg, border=self._border, border_width=bw
        )
        self.create_image(0, 0, anchor="nw", image=self._photo)
        weight = "bold" if self._bold else "normal"
        self.create_text(
            self._bw // 2,
            self._bh // 2,
            text=self._text,
            fill="#8E94A0" if self._disabled else self._fg,
            font=(FONT_FAMILY, self._font_size, weight),
        )


class IOSToggle(tk.Canvas):
    def __init__(
        self,
        master: tk.Misc,
        value: bool = True,
        command: Optional[Callable[[bool], None]] = None,
        width: int = 44,
        height: int = 24,
        parent_bg: str = BG_SCREEN,
    ) -> None:
        super().__init__(
            master, width=width, height=height, bg=parent_bg, highlightthickness=0, bd=0, cursor="hand2"
        )
        self._val = value
        self._cmd = command
        self._bw = width
        self._bh = height
        self._parent_bg = parent_bg
        self._photo: Optional[ImageTk.PhotoImage] = None
        self._render()
        self.bind("<ButtonRelease-1>", self._toggle)

    def _toggle(self, _e: tk.Event) -> None:
        self._val = not self._val
        self._render()
        if self._cmd:
            self._cmd(self._val)

    def _render(self) -> None:
        scale = 3
        sw, sh = self._bw * scale, self._bh * scale
        img = Image.new("RGB", (sw, sh), self._parent_bg)
        d = ImageDraw.Draw(img)
        track_col = TOGGLE_ON if self._val else "#CBD5E1"
        d.rounded_rectangle((0, 0, sw - 1, sh - 1), radius=sh // 2, fill=track_col)
        pad = 3 * scale
        kr = (sh - pad * 2) // 2
        cx = sw - pad - kr if self._val else pad + kr
        cy = sh // 2
        d.ellipse((cx - kr, cy - kr, cx + kr, cy + kr), fill="#FFFFFF")
        self._photo = ImageTk.PhotoImage(img.resize((self._bw, self._bh), Image.Resampling.LANCZOS))
        self.delete("all")
        self.create_image(0, 0, anchor="nw", image=self._photo)


class RoundedDock(tk.Frame):
    """无阴影扁平纯白圆角 Dock 容器，支持缩放防抖重绘。"""

    def __init__(
        self,
        master: tk.Misc,
        height: int,
        radius: int = 14,
        pad_x: int = 14,
        bg: str = BG_SURFACE,
        parent_bg: str = BG_SCREEN,
    ) -> None:
        super().__init__(master, bg=parent_bg, height=height)
        self.pack_propagate(False)
        self._h = height
        self._r = radius
        self._pad_x = pad_x
        self._bg = bg
        self._parent_bg = parent_bg
        self._canvas = tk.Canvas(self, bg=parent_bg, highlightthickness=0, bd=0, height=height)
        self._canvas.pack(fill="both", expand=True)
        self.inner = tk.Frame(self._canvas, bg=bg)
        self._win_id = self._canvas.create_window(pad_x, height // 2, window=self.inner, anchor="w")
        self._img_id: Optional[int] = None
        self._photo: Optional[ImageTk.PhotoImage] = None
        self._resize_after: Optional[str] = None
        self._last_w = 0
        self.bind("<Configure>", self._on_resize)

    def _on_resize(self, e: tk.Event) -> None:
        nw = max(120, e.width)
        if nw == self._last_w:
            return
        if self._resize_after:
            try:
                self.after_cancel(self._resize_after)
            except Exception:
                pass
        self._resize_after = self.after(60, lambda w=nw: self._apply_resize(w))

    def _apply_resize(self, nw: int) -> None:
        self._resize_after = None
        self._last_w = nw
        self._photo = make_rounded_image(nw, self._h, self._r, self._bg, self._parent_bg)
        if self._img_id is None:
            self._img_id = self._canvas.create_image(0, 0, anchor="nw", image=self._photo)
            self._canvas.tag_lower(self._img_id)
        else:
            self._canvas.itemconfigure(self._img_id, image=self._photo)
        inner_w = max(80, nw - self._pad_x * 2)
        self._canvas.itemconfigure(self._win_id, width=inner_w, height=self._h - 12)


class FadeDivider(tk.Canvas):
    """两侧微微淡入淡出的 1px 黑色渐隐分界线。"""

    def __init__(self, master: tk.Misc, bg: str = BG_SCREEN, alpha: float = 0.16) -> None:
        super().__init__(master, height=1, bg=bg, highlightthickness=0, bd=0)
        self._bg_hex = bg
        self._alpha = alpha
        self._photo: Optional[ImageTk.PhotoImage] = None
        self._last_w = 0
        self.bind("<Configure>", self._on_resize)

    def _on_resize(self, e: tk.Event) -> None:
        w = max(4, e.width)
        if w == self._last_w:
            return
        self._last_w = w
        br = int(self._bg_hex[1:3], 16)
        bg = int(self._bg_hex[3:5], 16)
        bb = int(self._bg_hex[5:7], 16)
        fr, fg, fb = 20, 21, 24
        img = Image.new("RGB", (w, 1))
        px = img.load()
        edge = max(1, int(w * 0.16))
        for x in range(w):
            if x < edge:
                t = x / edge
            elif x >= w - edge:
                t = (w - 1 - x) / edge
            else:
                t = 1.0
            a = self._alpha * t
            r = int(round(br * (1 - a) + fr * a))
            g = int(round(bg * (1 - a) + fg * a))
            b = int(round(bb * (1 - a) + fb * a))
            px[x, 0] = (r, g, b)
        self._photo = ImageTk.PhotoImage(img)
        self.delete("all")
        self.create_image(0, 0, anchor="nw", image=self._photo)


class IconTabSwitcher(tk.Canvas):
    """54x30 宽胶囊纯图标切换器（抖音 | 视频号），点击热区大、零文字。"""

    def __init__(
        self,
        master: tk.Misc,
        dd_icon_path: Path,
        wx_icon_path: Path,
        on_change: Callable[[str], None],
        tab_w: int = 72,
        tab_h: int = 40,
        parent_bg: str = BG_SCREEN,
    ) -> None:
        self._tw = tab_w
        self._th = tab_h
        self._pad = 4
        self._gap = 4
        total_w = self._pad * 2 + tab_w * 2 + self._gap
        total_h = self._pad * 2 + tab_h
        super().__init__(
            master, width=total_w, height=total_h, bg=parent_bg, highlightthickness=0, bd=0, cursor="hand2"
        )
        self._total_w = total_w
        self._total_h = total_h
        self._parent_bg = parent_bg
        self._on_change = on_change
        self._active = "dd"
        self._dd_raw = Image.open(dd_icon_path).convert("RGBA")
        self._wx_raw = Image.open(wx_icon_path).convert("RGBA")
        self._refs: list[ImageTk.PhotoImage] = []
        self.bind("<ButtonRelease-1>", self._on_click)
        self._render()

    def set_active(self, key: str) -> None:
        if key in ("dd", "wx") and key != self._active:
            self._active = key
            self._render()

    def _on_click(self, e: tk.Event) -> None:
        mid = self._total_w // 2
        target = "dd" if e.x < mid else "wx"
        if target != self._active:
            self._active = target
            self._render()
            self._on_change(target)

    def _tint_icon(self, raw: Image.Image, size: int, opacity: float) -> ImageTk.PhotoImage:
        im = raw.resize((size, size), Image.Resampling.LANCZOS)
        if opacity < 1.0:
            r, g, b, a = im.split()
            a = a.point(lambda v: int(v * opacity))
            im = Image.merge("RGBA", (r, g, b, a))
        return ImageTk.PhotoImage(im)

    def _render(self) -> None:
        self.delete("all")
        self._refs.clear()
        track = make_rounded_image(self._total_w, self._total_h, 12, BG_TRACK, self._parent_bg)
        self._refs.append(track)
        self.create_image(0, 0, anchor="nw", image=track)

        pill = make_rounded_image(self._tw, self._th, 9, BG_SURFACE, BG_TRACK)
        self._refs.append(pill)
        px = self._pad if self._active == "dd" else self._pad + self._tw + self._gap
        self.create_image(px, self._pad, anchor="nw", image=pill)

        icon_sz = int(self._th * 0.70)
        dd_img = self._tint_icon(self._dd_raw, icon_sz, 1.0 if self._active == "dd" else 0.42)
        wx_img = self._tint_icon(self._wx_raw, icon_sz, 1.0 if self._active == "wx" else 0.48)
        self._refs.extend([dd_img, wx_img])

        dd_cx = self._pad + self._tw // 2
        wx_cx = self._pad + self._tw + self._gap + self._tw // 2
        cy = self._total_h // 2
        self.create_image(dd_cx, cy, anchor="center", image=dd_img)
        self.create_image(wx_cx, cy, anchor="center", image=wx_img)
