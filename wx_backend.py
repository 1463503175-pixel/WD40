# -*- coding: utf-8 -*-
"""WD40 视频号后端：
- 首次运行自动释放 wx_video_download.exe 到持久化目录（二次启动秒开）
- 内置动态空闲端口 PAC 按域名分流（127.0.0.1:0 -> /wd40.pac），全局 ProxyEnable 保持 0
- Clash 自动检测 + 反抢代理守护 + 一键导出 Clash 分流 YAML
- proxy_state.json 崩溃恢复（强杀/断电后下次启动自动清理残留代理/PAC）
- 微信 engineConfig.json 自动扫描锁定 + HTTPS 根证书检测与一键信任
- 统一保存目录联动 config.yaml (download.dir)
- 目录 + data.db + data.db-wal 三层变更指纹自动刷新
"""

from __future__ import annotations

import ctypes
import glob
import http.server
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import winreg
from datetime import datetime
from pathlib import Path
from typing import Optional

from core.config import DATA_DIR
from ui_kit import resource_path

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

WX_CORE_DIR = DATA_DIR / "wx_core"
WX_EXE = WX_CORE_DIR / "wx_video_download.exe"
WX_CONFIG = WX_CORE_DIR / "config.yaml"
WX_DB = WX_CORE_DIR / "data.db"
WX_DB_WAL = WX_CORE_DIR / "data.db-wal"
PROXY_STATE_FILE = DATA_DIR / "proxy_state.json"

LEGACY_WX_DIR = Path(r"E:\THING\软件\wx_video_download_safe_v261123_windows_x86_64")

CLASH_PROCESS_NAMES = {
    "clash nyanpasu.exe",
    "clash-nyanpasu.exe",
    "clash-verge.exe",
    "clash-verge-rev.exe",
    "mihomo.exe",
    "verge-mihomo.exe",
    "clash-meta.exe",
    "clash.exe",
    "clash-for-windows.exe",
}

_LOCAL_BYPASS = (
    "localhost;127.*;10.*;172.16.*;172.17.*;172.18.*;172.19.*;172.20.*;"
    "172.21.*;172.22.*;172.23.*;172.24.*;172.25.*;172.26.*;172.27.*;"
    "172.28.*;172.29.*;172.30.*;172.31.*;192.168.*;<local>"
)

PAC_PATH = "/wd40.pac"
PAC_BODY = """function FindProxyForURL(url, host) {
    host = (host || "").toLowerCase();
    if (
        host === "channels.weixin.qq.com" ||
        dnsDomainIs(host, ".channels.weixin.qq.com") ||
        host === "res.wx.qq.com" ||
        host === "finder.video.qq.com" ||
        dnsDomainIs(host, ".finder.video.qq.com")
    ) {
        return "PROXY 127.0.0.1:2023; DIRECT";
    }
    return "DIRECT";
}
""".encode("utf-8")

CLASH_YAML_TEMPLATE = """# WD40 视频号自动分流（Clash Nyanpasu / Mihomo）
# 效果：
#   - Clash 仅开「TUN + 规则模式」，不开系统代理
#   - wx_video_download.exe 运行时 -> 视频号域名自动走 127.0.0.1:2023
#   - 未运行时 -> 5 秒内自动回退 DIRECT

prepend__proxies:
  - name: "WX视频号下载器"
    type: http
    server: 127.0.0.1
    port: 2023

prepend__proxy-groups:
  - name: "WX视频号自动"
    type: fallback
    proxies:
      - WX视频号下载器
      - DIRECT
    url: http://127.0.0.1:2022/
    interval: 5

prepend__rules:
  - PROCESS-NAME,wx_video_download.exe,DIRECT
  - DOMAIN,channels.weixin.qq.com,WX视频号自动
  - DOMAIN-SUFFIX,channels.weixin.qq.com,WX视频号自动
  - DOMAIN,res.wx.qq.com,WX视频号自动
  - DOMAIN-SUFFIX,finder.video.qq.com,WX视频号自动
"""

_PAC_SERVER: Optional[http.server.ThreadingHTTPServer] = None
_PAC_PORT: int = 0
_PAC_LOCK = threading.Lock()


class _PacHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path.split("?", 1)[0] != PAC_PATH:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ns-proxy-autoconfig")
        self.send_header("Content-Length", str(len(PAC_BODY)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(PAC_BODY)

    def log_message(self, format: str, *args) -> None:
        return


def get_pac_url() -> str:
    return f"http://127.0.0.1:{_PAC_PORT}{PAC_PATH}" if _PAC_PORT else ""


def start_pac_server() -> Optional[str]:
    global _PAC_SERVER, _PAC_PORT
    with _PAC_LOCK:
        if _PAC_SERVER is not None and _PAC_PORT:
            return get_pac_url()
        try:
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _PacHandler)
            srv.daemon_threads = True
            _PAC_PORT = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            _PAC_SERVER = srv
            return get_pac_url()
        except Exception:
            return None


def stop_pac_server() -> None:
    global _PAC_SERVER, _PAC_PORT
    with _PAC_LOCK:
        srv = _PAC_SERVER
        _PAC_SERVER = None
        _PAC_PORT = 0
    if srv is not None:
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass


def notify_proxy_changed() -> None:
    if os.name != "nt":
        return
    try:
        wininet = ctypes.windll.wininet
        wininet.InternetSetOptionW(0, 39, 0, 0)
        wininet.InternetSetOptionW(0, 37, 0, 0)
    except Exception:
        pass


def read_system_proxy() -> Optional[tuple[int, str]]:
    if os.name != "nt":
        return None
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            0,
            winreg.KEY_READ,
        ) as k:
            try:
                enable, _ = winreg.QueryValueEx(k, "ProxyEnable")
            except FileNotFoundError:
                enable = 0
            try:
                server, _ = winreg.QueryValueEx(k, "ProxyServer")
            except FileNotFoundError:
                server = ""
            return int(enable), str(server)
    except Exception:
        return None


def read_autoconfig_url() -> str:
    if os.name != "nt":
        return ""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            0,
            winreg.KEY_READ,
        ) as k:
            val, _ = winreg.QueryValueEx(k, "AutoConfigURL")
            return str(val or "")
    except Exception:
        return ""


def set_autoconfig_url(url: str) -> None:
    if os.name != "nt":
        return
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            0,
            winreg.KEY_SET_VALUE,
        ) as k:
            if url:
                winreg.SetValueEx(k, "AutoConfigURL", 0, winreg.REG_SZ, url)
            else:
                try:
                    winreg.DeleteValue(k, "AutoConfigURL")
                except FileNotFoundError:
                    pass
        notify_proxy_changed()
    except Exception:
        pass


def restore_system_proxy(state: Optional[tuple[int, str]]) -> None:
    if os.name != "nt":
        return
    if not state:
        state = (0, "")
    enable, server = state
    if "2023" in server:
        enable, server = 0, ""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            0,
            winreg.KEY_SET_VALUE,
        ) as k:
            winreg.SetValueEx(k, "ProxyEnable", 0, winreg.REG_DWORD, enable)
            winreg.SetValueEx(k, "ProxyServer", 0, winreg.REG_SZ, server)
        notify_proxy_changed()
    except Exception:
        pass


def enable_direct_proxy() -> None:
    if os.name != "nt":
        return
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            0,
            winreg.KEY_SET_VALUE,
        ) as k:
            winreg.SetValueEx(k, "ProxyEnable", 0, winreg.REG_DWORD, 1)
            winreg.SetValueEx(k, "ProxyServer", 0, winreg.REG_SZ, "127.0.0.1:2023")
            winreg.SetValueEx(k, "ProxyOverride", 0, winreg.REG_SZ, _LOCAL_BYPASS)
        notify_proxy_changed()
    except Exception:
        pass


def enable_pac_proxy() -> Optional[str]:
    url = start_pac_server()
    if not url:
        return None
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            0,
            winreg.KEY_SET_VALUE,
        ) as k:
            winreg.SetValueEx(k, "ProxyEnable", 0, winreg.REG_DWORD, 0)
            winreg.SetValueEx(k, "AutoConfigURL", 0, winreg.REG_SZ, url)
        notify_proxy_changed()
        return url
    except Exception:
        return None


def restore_pac_proxy(saved_url: str, saved_proxy: Optional[tuple[int, str]]) -> None:
    stop_pac_server()
    clean_url = "" if (not saved_url or PAC_PATH in saved_url or "/wxdown.pac" in saved_url) else saved_url
    set_autoconfig_url(clean_url)
    restore_system_proxy(saved_proxy)


def save_proxy_crash_marker(active: bool, saved_url: str = "", saved_proxy: Optional[tuple[int, str]] = None) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if not active:
            PROXY_STATE_FILE.unlink(missing_ok=True)
            return
        payload = {
            "active": True,
            "saved_url": saved_url,
            "saved_proxy": list(saved_proxy) if saved_proxy else [0, ""],
        }
        PROXY_STATE_FILE.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def recover_crash_proxy() -> bool:
    """启动时清理上次异常退出遗留的 PAC / 2023 代理。"""
    cleaned = False
    cur = read_system_proxy()
    cur_ac = read_autoconfig_url()
    has_marker = PROXY_STATE_FILE.exists()
    marker_url = ""
    marker_proxy: Optional[tuple[int, str]] = None
    if has_marker:
        try:
            d = json.loads(PROXY_STATE_FILE.read_text(encoding="utf-8"))
            marker_url = str(d.get("saved_url") or "")
            sp = d.get("saved_proxy")
            if isinstance(sp, list) and len(sp) == 2:
                marker_proxy = (int(sp[0]), str(sp[1]))
        except Exception:
            pass
    if has_marker or (cur and "2023" in cur[1]) or (PAC_PATH in cur_ac) or ("/wxdown.pac" in cur_ac):
        if cur and "2023" in cur[1]:
            restore_system_proxy(marker_proxy or (0, ""))
            cleaned = True
        if PAC_PATH in cur_ac or "/wxdown.pac" in cur_ac:
            clean = "" if (not marker_url or PAC_PATH in marker_url or "/wxdown.pac" in marker_url) else marker_url
            set_autoconfig_url(clean)
            cleaned = True
        save_proxy_crash_marker(False)
    return cleaned


def ensure_wx_core(download_dir: str) -> tuple[bool, str]:
    """首次运行将内置 wx_video_download.exe 释放至持久化目录（二次启动秒开）。"""
    WX_CORE_DIR.mkdir(parents=True, exist_ok=True)
    if not WX_EXE.exists() or WX_EXE.stat().st_size < 1_000_000:
        bundled = resource_path("vendor/wx_video_download.exe")
        if bundled.exists():
            shutil.copy2(bundled, WX_EXE)
        elif (LEGACY_WX_DIR / "wx_video_download.exe").exists():
            shutil.copy2(LEGACY_WX_DIR / "wx_video_download.exe", WX_EXE)
        else:
            return False, "未找到视频号下载内核 wx_video_download.exe"

    if not WX_CONFIG.exists():
        bundled_cfg = resource_path("vendor/config.yaml")
        if bundled_cfg.exists():
            shutil.copy2(bundled_cfg, WX_CONFIG)
        elif (LEGACY_WX_DIR / "config.yaml").exists():
            shutil.copy2(LEGACY_WX_DIR / "config.yaml", WX_CONFIG)
        else:
            WX_CONFIG.write_text(
                'download:\n  filenameTemplate: "{{filename}}_{{spec}}"\n  dir: "%UserDownloads%"\n'
                'api:\n  protocol: "http"\n  hostname: "127.0.0.1"\n  port: 2022\n'
                'db:\n  type: "sqlite"\n  filepath: "%CWD%/data.db"\n'
                'proxy:\n  enabled: true\n  system: false\n  hostname: "127.0.0.1"\n  port: 2023\n'
                '  skipInstallRootCert: true\n',
                encoding="utf-8",
            )
    sync_wx_download_dir(download_dir)
    return True, str(WX_EXE)


def sync_wx_download_dir(download_dir: str) -> bool:
    """将 config.yaml 的 download.dir 同步为软件统一保存位置。"""
    if not WX_CONFIG.exists():
        return False
    target = str(Path(download_dir))
    Path(target).mkdir(parents=True, exist_ok=True)
    escaped = target.replace("\\", "\\\\").replace('"', '\\"')
    try:
        text = WX_CONFIG.read_text(encoding="utf-8")
        new_text, count = re.subn(
            r'(?m)^(  dir:\s*).*$',
            lambda m: f'{m.group(1)}"{escaped}"',
            text,
            count=1,
        )
        if count > 0 and new_text != text:
            WX_CONFIG.write_text(new_text, encoding="utf-8")
            return True
    except Exception:
        pass
    return False


def kill_stray_wx_cores(expected_exe: Path) -> list[int]:
    """终止从其他旧目录启动的 wx_video_download.exe，确保始终使用 WD40 自己的 config.yaml。"""
    killed: list[int] = []
    target_norm = str(expected_exe.resolve()).lower()
    if os.name != "nt":
        return killed
    try:
        ps = (
            "Get-CimInstance Win32_Process -Filter \"Name='wx_video_download.exe'\" | "
            "ForEach-Object { \"$($_.ProcessId)|$($_.ExecutablePath)\" }"
        )
        out = subprocess.check_output(
            ["powershell.exe", "-NoProfile", "-Command", ps],
            creationflags=_CREATE_NO_WINDOW,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=8,
        )
        for line in out.splitlines():
            if "|" not in line:
                continue
            pid_s, exe_p = line.split("|", 1)
            exe_p = exe_p.strip()
            if not exe_p:
                continue
            try:
                norm = str(Path(exe_p).resolve()).lower()
            except Exception:
                norm = exe_p.lower()
            if norm != target_norm:
                try:
                    pid = int(pid_s.strip())
                    subprocess.run(
                        ["taskkill", "/F", "/PID", str(pid)],
                        creationflags=_CREATE_NO_WINDOW,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    killed.append(pid)
                except Exception:
                    pass
    except Exception:
        pass
    return killed


def get_process_state() -> tuple[list[int], bool, bool]:
    """一次 tasklist 返回 (wx_downloader_pids, clash_running, wechat_running)。"""
    pids: list[int] = []
    clash_on = False
    wx_on = False
    try:
        out = subprocess.check_output(
            ["tasklist", "/FO", "CSV", "/NH"],
            creationflags=_CREATE_NO_WINDOW,
            text=True,
            encoding="gbk",
            errors="ignore",
        )
        for line in out.splitlines():
            parts = [p.strip('"') for p in line.split('","')]
            if len(parts) < 2:
                continue
            name = parts[0].lower()
            if name == "wx_video_download.exe":
                try:
                    pids.append(int(parts[1]))
                except ValueError:
                    pass
            elif name in CLASH_PROCESS_NAMES:
                clash_on = True
            elif name in ("weixin.exe", "wechat.exe"):
                wx_on = True
    except Exception:
        pass
    return pids, clash_on, wx_on


def scan_and_fix_engine_configs() -> tuple[int, int, list[str]]:
    appdata = os.environ.get("APPDATA", "")
    if not appdata:
        return 0, 0, []
    pattern = os.path.join(
        appdata,
        "Tencent",
        "xwechat",
        "radium",
        "users",
        "*",
        "xworker",
        "liteapp",
        "local",
        "packages",
        "ilinkres_uzhblidb",
        "engineConfig",
        "*",
        "dist",
        "engineConfig.json",
    )
    files = sorted(glob.glob(pattern))
    fixed: list[str] = []
    for f in files:
        try:
            with open(f, "r", encoding="utf-8") as fp:
                data = json.load(fp)
            changed = False
            for key in ("handleFinder", "handleFinderLive"):
                if data.get(key) is True:
                    data[key] = False
                    changed = True
            if changed:
                bak = f + ".bak"
                if not os.path.exists(bak):
                    shutil.copy2(f, bak)
                with open(f, "w", encoding="utf-8") as fp:
                    json.dump(data, fp, ensure_ascii=False, indent=2)
                fixed.append(f)
        except Exception:
            pass
    return len(files), len(fixed), fixed


def check_root_cert_installed() -> bool:
    """检查系统级与当前用户级根证书库是否已信任本地抓包证书（SunnyNet / wx_channels）。"""
    if os.name != "nt":
        return True
    kws = ("sunnynet", "sunny", "wx_channel", "channels", "fiddler", "charles", "mitm")
    for cmd in (["certutil", "-store", "Root"], ["certutil", "-user", "-store", "Root"]):
        try:
            out = subprocess.check_output(
                cmd,
                creationflags=_CREATE_NO_WINDOW,
                text=True,
                encoding="gbk",
                errors="ignore",
                timeout=6,
            )
            low = out.lower()
            if any(k in low for k in kws):
                return True
        except Exception:
            continue
    return False


def install_root_cert() -> tuple[bool, str]:
    """查找内核目录或旧目录里的 .crt/.cer 证书并安装到 CurrentUser Root。"""
    candidates = list(WX_CORE_DIR.rglob("*.crt")) + list(WX_CORE_DIR.rglob("*.cer"))
    if not candidates and LEGACY_WX_DIR.exists():
        candidates = list(LEGACY_WX_DIR.rglob("*.crt")) + list(LEGACY_WX_DIR.rglob("*.cer"))
    if not candidates:
        return False, "未找到证书文件，请先启动一次视频号下载内核生成证书。"
    cert_file = candidates[0]
    try:
        proc = subprocess.run(
            ["certutil", "-user", "-addstore", "Root", str(cert_file)],
            creationflags=_CREATE_NO_WINDOW,
            text=True,
            encoding="gbk",
            errors="ignore",
            capture_output=True,
            timeout=15,
        )
        if proc.returncode == 0:
            return True, f"已信任证书：{cert_file.name}"
        return False, (proc.stdout or proc.stderr or "安装失败").strip()[:160]
    except Exception as e:
        return False, str(e)


def compute_wx_watch_fingerprint(folder: str) -> tuple:
    """三层自动刷新指纹：目录文件数、最新修改时间、总大小 + data.db + data.db-wal。"""
    count = 0
    max_mtime = 0
    total_size = 0
    p = Path(folder)
    if p.exists():
        try:
            with os.scandir(p) as it:
                for entry in it:
                    if not entry.is_file():
                        continue
                    low = entry.name.lower()
                    if low.endswith((".tmp", ".part", ".crdownload")):
                        continue
                    if low.endswith((".mp4", ".mov", ".mkv", ".webm")):
                        st = entry.stat()
                        count += 1
                        total_size += st.st_size
                        if st.st_mtime_ns > max_mtime:
                            max_mtime = st.st_mtime_ns
        except Exception:
            pass

    def _mtime(fp: Path) -> int:
        try:
            return fp.stat().st_mtime_ns if fp.exists() else 0
        except Exception:
            return 0

    return (
        count,
        max_mtime,
        total_size,
        _mtime(WX_DB),
        _mtime(WX_DB_WAL),
        _mtime(LEGACY_WX_DIR / "data.db"),
        _mtime(LEGACY_WX_DIR / "data.db-wal"),
    )


def _load_db_video_meta() -> list[dict]:
    meta: list[dict] = []
    db_path = WX_DB if WX_DB.exists() else (LEGACY_WX_DIR / "data.db")
    if not db_path.exists():
        return meta
    try:
        uri = f"file:{db_path.as_posix()}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=1.5)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            """
            SELECT dr.name, dr.download_dir, dr.finish_time, dr.size, dr.extra,
                   cv.width, cv.height,
                   a.nickname AS account_author
            FROM download_resource dr
            LEFT JOIN content_video cv ON dr.content_id = cv.id
            LEFT JOIN content_account ca ON dr.content_id = ca.content_id
            LEFT JOIN account a ON ca.account_id = a.id
            WHERE dr.name IS NOT NULL AND dr.name != ''
            ORDER BY dr.finish_time DESC
            LIMIT 100
            """
        ).fetchall()
        for r in rows:
            d = dict(r)
            author = str(d.get("account_author") or "").strip()
            extra_raw = d.get("extra")
            if extra_raw:
                try:
                    ex = json.loads(extra_raw)
                    if isinstance(ex, dict) and str(ex.get("author") or "").strip():
                        author = str(ex["author"]).strip()
                except Exception:
                    pass
            d["author"] = author
            d["file_path"] = str(Path(str(d.get("download_dir") or "")) / str(d.get("name") or ""))
            meta.append(d)
        con.close()
    except Exception:
        pass
    return meta


def scan_wx_videos(
    folder: str,
    hidden_before: float = 0.0,
    limit: int = 32,
    exclude_paths: Optional[set[str]] = None,
) -> list[dict]:
    meta_rows = _load_db_video_meta()
    by_name: dict[str, dict] = {}
    for row in meta_rows:
        fp = str(row.get("file_path") or "")
        if fp:
            by_name[Path(fp).name.lower()] = row

    excluded = {p.lower() for p in (exclude_paths or set()) if p}
    items: list[dict] = []
    seen_paths: set[str] = set()
    scan_dirs = [Path(folder)]

    for d in scan_dirs:
        if not d.exists():
            continue
        try:
            entries = sorted(
                (
                    e
                    for e in d.iterdir()
                    if e.is_file()
                    and e.suffix.lower() in (".mp4", ".mov", ".mkv", ".webm")
                    and not e.name.lower().endswith((".tmp", ".part"))
                ),
                key=lambda x: x.stat().st_mtime,
                reverse=True,
            )
        except Exception:
            continue
        for f in entries:
            try:
                st = f.stat()
            except Exception:
                continue
            if st.st_size < 1024 or st.st_mtime <= hidden_before:
                continue
            norm = str(f.resolve()).lower()
            if norm in seen_paths or norm in excluded:
                continue
            seen_paths.add(norm)
            row = by_name.get(f.name.lower(), {})
            author = str(row.get("author") or "").strip()
            w = int(row.get("width") or 0)
            h = int(row.get("height") or 0)
            short_side = min(w, h) if (w and h) else max(w, h)
            res = f"{short_side}p" if short_side else ""
            ft = row.get("finish_time")
            ts_val = st.st_mtime
            if ft:
                try:
                    ft_f = float(ft)
                    if ft_f > 1e12:
                        ft_f /= 1000.0
                    if ft_f > 1e8:
                        ts_val = ft_f
                except Exception:
                    pass
            dt_str = datetime.fromtimestamp(ts_val).strftime("%m-%d %H:%M")
            size_mb = st.st_size / (1024 * 1024)
            items.append(
                {
                    "title": f.name,
                    "author": author,
                    "time_str": dt_str,
                    "resolution": res,
                    "size_mb": round(size_mb, 1),
                    "file_path": str(f),
                    "mtime": st.st_mtime,
                }
            )
            if len(items) >= limit:
                return items
    return items


def export_clash_yaml(dest_path: Path) -> Path:
    dest_path.write_text(CLASH_YAML_TEMPLATE, encoding="utf-8")
    return dest_path
