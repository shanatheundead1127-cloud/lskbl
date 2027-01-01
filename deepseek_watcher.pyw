"""
DeepSeek 官方文档 & 服务状态监听程序 (Windows 系统托盘常驻)
功能：
  1. 定时静默轮询 DeepSeek 官方文档的 sitemap (/news/) 与更新日志 (/updates) -> 弹窗【大的来了！】
  2. 定时轮询 DeepSeek 官方状态页 (https://status.deepseek.com/) 检测服务故障 -> 弹窗【大的要来了？】
  3. 本地脚本异常崩溃、解析失败、超时或 5xx 连续报错 -> 弹窗【什么来了？】并记录日志
  4. 严格持久化去重（同一公告、同一服务故障、同一轮连续失败绝不重复刷屏）
  5. 支持 Windows 开机自启动（HKCU 注册表，无需管理员权限）
"""

from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import subprocess
import ctypes
import gzip
import html as html_lib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import ssl
import sys
import threading
import time
import traceback
from typing import Any
import urllib.error
from urllib.parse import quote, urlsplit
import urllib.request
import webbrowser
import winreg
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

from PIL import Image, ImageDraw, ImageFont
import pystray
from winotify import Notification, audio, TEMPLATE

APP_NAME = "DeepSeek 监听"
APP_ID = "DeepSeek Docs Watcher"
REGISTRY_RUN_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
REGISTRY_VALUE_NAME = "DeepSeekDocsWatcher"
MUTEX_NAME = "Local\\DeepSeekDocsWatcherMutex_v1"

BASE_DIR = Path(__file__).resolve().parent
SCRIPT_PATH = Path(__file__).resolve()
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "state.json"
LOG_PATH = BASE_DIR / "watcher.log"
ICON_PATH = BASE_DIR / "icon.png"

DEFAULT_CONFIG: dict[str, Any] = {
    "check_interval_seconds": 300,
    "request_timeout_seconds": 15,
    "alert_after_consecutive_failures": 5,
    "update_title": "大的来了！",
    "status_issue_title": "大的要来了？",
    "error_title": "什么来了？",
    "notify_on_startup": False,
    "keyword_filter": [],
    "sitemap_url": "https://api-docs.deepseek.com/zh-cn/sitemap.xml",
    "updates_url": "https://api-docs.deepseek.com/zh-cn/updates",
    "status_url": "https://status.deepseek.com/",
}

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def setup_logging() -> logging.Logger:
    logger = logging.getLogger("deepseek_watcher")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    handler = RotatingFileHandler(
        LOG_PATH,
        maxBytes=512 * 1024,
        backupCount=2,
        encoding="utf-8",
    )
    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    return logger


logger = setup_logging()


def _ps_here_escape(text: str) -> str:
    """转义 PowerShell 双引号 Here-String (@"..."@) 与 XML CDATA 中的特殊字符。"""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    cleaned = cleaned.replace("]]>", "]] >")
    cleaned = cleaned.replace("`", "``").replace("$", "`$")
    return cleaned.replace('\n"@', '\n`"@')


def _ps_attr_escape(text: str) -> str:
    """转义嵌入 PowerShell Here-String 中 XML 属性值的特殊字符。"""
    escaped = xml_escape(text, {'"': "&quot;", "'": "&apos;"})
    return escaped.replace("`", "``").replace("$", "`$")


def send_toast(
    title: str,
    msg: str,
    launch_url: str = "",
    action_label: str = "",
    action_url: str = "",
    long_duration: bool = False,
    sound: bool = True,
    tray_fallback: pystray.Icon | None = None,
) -> bool:
    """发送 Windows 原生 Toast 通知，失败时尝试回退到托盘气泡通知。"""
    try:
        icon_str = str(ICON_PATH) if ICON_PATH.exists() else ""
        toast = Notification(
            app_id=APP_ID,
            title=_ps_here_escape(title[:120]),
            msg=_ps_here_escape(msg[:300]),
            icon=icon_str,
            duration="long" if long_duration else "short",
            launch=_ps_attr_escape(launch_url) if launch_url else "",
        )
        # 强制使用纯 ASCII 短 Tag，避免 winotify 默认用标题作 Tag 在中文/长标题/引号时报错
        toast.tag = f"ds{int(time.time() * 1000) % 100000000}"
        toast.group = "deepseek"
        if sound:
            toast.set_audio(audio.Default, loop=False)
        else:
            toast.set_audio(audio.Silent, loop=False)

        if action_label and action_url:
            toast.add_actions(
                label=_ps_attr_escape(action_label),
                launch=_ps_attr_escape(action_url),
            )
        # winotify.show() 仅启动子进程，无法发现 PowerShell 执行错误。
        fields = vars(toast).copy()
        fields["actions"] = "\n".join(toast.actions)
        if toast.audio == audio.Silent:
            fields["audio"] = '<audio silent="true" />'
        if toast.launch:
            fields["launch"] = f'activationType="protocol" launch="{toast.launch}"'
        fields["icon"] = _ps_attr_escape(icon_str)
        script = "$ErrorActionPreference = 'Stop'\n" + TEMPLATE.format(**fields)
        encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            creationflags=subprocess.CREATE_NO_WINDOW, check=True, timeout=12,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return True
    except Exception as exc:
        # SubprocessError 的消息包含整条编码命令，避免将通知正文写入日志。
        reason = type(exc).__name__ if isinstance(exc, subprocess.SubprocessError) else exc
        logger.error("winotify 通知发送失败: %s", reason)
        if tray_fallback is not None:
            try:
                tray_fallback.notify(msg[:200], title[:60])
                return True
            except Exception as exc2:
                logger.error("托盘回退通知也失败: %s", exc2)
        return False


def get_pythonw_path() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "python.exe":
        candidate = exe.with_name("pythonw.exe")
        if candidate.exists():
            return str(candidate)
    return str(exe)


def get_autostart_command() -> str:
    return f'"{get_pythonw_path()}" "{SCRIPT_PATH}"'


def is_autostart_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REGISTRY_RUN_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, REGISTRY_VALUE_NAME)
            return str(SCRIPT_PATH).lower() in str(val).lower()
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.warning("读取开机自启状态失败: %s", exc)
        return False


def set_autostart(enabled: bool) -> None:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REGISTRY_RUN_PATH, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            cmd = get_autostart_command()
            winreg.SetValueEx(key, REGISTRY_VALUE_NAME, 0, winreg.REG_SZ, cmd)
            logger.info("已开启开机自启动: %s", cmd)
        else:
            try:
                winreg.DeleteValue(key, REGISTRY_VALUE_NAME)
                logger.info("已关闭开机自启动")
            except FileNotFoundError:
                pass


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            with CONFIG_PATH.open("r", encoding="utf-8") as f:
                user_cfg = json.load(f)
            if not isinstance(user_cfg, dict):
                raise ValueError("配置根节点应为对象")
            for key, default in DEFAULT_CONFIG.items():
                value = user_cfg.get(key, default)
                valid = type(value) is type(default)
                if valid and isinstance(value, str):
                    valid = bool(value.strip())
                    if key.endswith("_url"):
                        try:
                            value = value.strip()
                            parsed = urlsplit(value)
                            valid = (parsed.scheme in ("http", "https") and parsed.hostname
                                     and not re.search(r"\s", value) and parsed.port != 0)
                        except ValueError:
                            valid = False
                elif valid and type(value) is int:
                    valid = value <= 2**31 - 1
                elif valid and isinstance(value, list):
                    value = [k.strip() for k in value if isinstance(k, str) and k.strip()]
                if valid:
                    cfg[key] = value
                else:
                    logger.warning("配置项 %s 无效，使用默认值", key)
        except Exception as exc:
            logger.error("读取 config.json 失败，使用默认配置: %s", exc)
    else:
        try:
            with CONFIG_PATH.open("w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        except Exception as exc:
            logger.warning("写入默认 config.json 失败: %s", exc)

    cfg["check_interval_seconds"] = max(30, int(cfg.get("check_interval_seconds", 300)))
    cfg["request_timeout_seconds"] = max(5, int(cfg.get("request_timeout_seconds", 15)))
    cfg["alert_after_consecutive_failures"] = max(1, int(cfg.get("alert_after_consecutive_failures", 5)))
    return cfg


def _empty_state() -> dict[str, Any]:
    return {
        "initialized": False,
        "pending_events": [],
        "pending_incidents": [],
        "news_urls": {},
        "updates": {},
        "latest": None,
        "notified_incidents": {},
        "service_degraded": False,
        "failure_alert_sent": False,
    }


def load_state() -> dict[str, Any]:
    if not STATE_PATH.exists():
        return _empty_state()
    try:
        with STATE_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            defaults = _empty_state()
            for k, v in defaults.items():
                data.setdefault(k, v)
            return data
    except Exception as exc:
        logger.error("读取 state.json 失败，将重新初始化基线: %s", exc)
    return _empty_state()


def save_state(state: dict[str, Any]) -> None:
    tmp_path = STATE_PATH.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    tmp_path.replace(STATE_PATH)


def create_badge_icon(dot_color: tuple[int, int, int, int] | None = None) -> Image.Image:
    """绘制高清晰度 DeepSeek 风格托盘图标（4x 超采样抗锯齿）。"""
    size = 256
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # 深蓝圆角底
    draw.rounded_rectangle(
        (16, 16, size - 16, size - 16),
        radius=56,
        fill=(77, 107, 254, 255),
    )

    # 中间绘制 "DS" 字母
    font = None
    for font_name in ("segoeuib.ttf", "arialbd.ttf", "msyhbd.ttc"):
        try:
            font = ImageFont.truetype(font_name, 118)
            break
        except OSError:
            continue
    if font is None:
        font = ImageFont.load_default()

    bbox = draw.textbbox((0, 0), "DS", font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    tx = (size - tw) / 2 - bbox[0]
    ty = (size - th) / 2 - bbox[1] - 4
    draw.text((tx, ty), "DS", fill=(255, 255, 255, 255), font=font)

    # 可选右上角状态圆点（绿色=有新动态，橙色=官方服务异常，红色=本地监听报错）
    if dot_color is not None:
        r = 38
        cx, cy = size - 44, 44
        draw.ellipse((cx - r - 8, cy - r - 8, cx + r + 8, cy + r + 8), fill=(255, 255, 255, 255))
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=dot_color)

    return img.resize((64, 64), Image.Resampling.LANCZOS)


def _build_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    # OpenSSL 3.x 对未发送 close_notify 的代理/CDN 连接默认抛 UNEXPECTED_EOF_WHILE_READING
    ignore_eof = getattr(ssl, "OP_IGNORE_UNEXPECTED_EOF", 0)
    if ignore_eof:
        ctx.options |= ignore_eof
    return ctx


def fetch_text(url: str, timeout: int, retries: int = 3) -> str:
    ssl_ctx = _build_ssl_context()
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Encoding": "gzip",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Connection": "close",
    }

    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, headers=headers)
        try:
            # 最后一次重试若本机开了系统代理，额外尝试直连兜底（避免代理节点波动误伤国内站）
            if attempt == retries and urllib.request.getproxies():
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({}),
                    urllib.request.HTTPSHandler(context=ssl_ctx),
                )
            else:
                opener = urllib.request.build_opener(
                    urllib.request.HTTPSHandler(context=ssl_ctx),
                )
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
                encoding = (resp.headers.get("Content-Encoding") or "").lower()
                if "gzip" in encoding:
                    raw = gzip.decompress(raw)
                return raw.decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            last_exc = exc
            # 4xx 客户端错误无需重试，5xx 服务端错误短暂等待后重试
            if exc.code < 500 or attempt >= retries:
                raise
            time.sleep(1.5 * attempt)
        except (urllib.error.URLError, ssl.SSLError, TimeoutError, ConnectionError, OSError) as exc:
            last_exc = exc
            if attempt >= retries:
                raise
            time.sleep(1.5 * attempt)

    assert last_exc is not None
    raise last_exc


def parse_sitemap_news_urls(xml_text: str) -> list[str]:
    root = ET.fromstring(xml_text)
    urls: list[str] = []
    for elem in root.iter():
        if elem.tag.endswith("loc") and elem.text:
            loc = elem.text.strip()
            if "/news/" in loc:
                urls.append(loc)
    if not urls:
        raise RuntimeError("Sitemap 未解析到任何 /news/ 链接，官方文档结构可能已变化")
    return urls


def fetch_news_title(url: str, timeout: int) -> str | None:
    try:
        body = fetch_text(url, timeout=timeout)
        article_m = re.search(r"<article[^>]*>(.*?)</article>", body, re.S | re.I)
        chunk = article_m.group(1) if article_m else body
        h1_m = re.search(r"<h1[^>]*>(.*?)</h1>", chunk, re.S | re.I)
        if h1_m:
            title = html_lib.unescape(re.sub(r"<[^>]+>", "", h1_m.group(1)))
            title = title.replace("\u200b", "").strip()
            if title:
                return title
        t_m = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
        if t_m:
            title = html_lib.unescape(t_m.group(1)).strip()
            if title:
                return title
    except Exception as exc:
        logger.warning("拉取新闻页标题失败 (%s): %s", url, exc)
    return None


def parse_updates_entries(html_text: str, updates_url: str) -> list[dict[str, str]]:
    article_m = re.search(r"<article[^>]*>(.*?)</article>", html_text, re.S | re.I)
    chunk = article_m.group(1) if article_m else html_text

    entries: list[dict[str, str]] = []
    current_date = ""
    base_url = updates_url.rstrip("/")

    for tag, attrs, inner in re.findall(r"<(h[23])([^>]*)>(.*?)</\1>", chunk, re.S | re.I):
        text = html_lib.unescape(re.sub(r"<[^>]+>", "", inner)).replace("\u200b", "").strip()
        if not text:
            continue
        if tag.lower() == "h2":
            current_date = re.sub(r"^(时间|Date)\s*[:：]\s*", "", text).strip()
        elif tag.lower() == "h3":
            id_m = re.search(r'id="([^"]+)"', attrs)
            anchor = id_m.group(1).strip() if id_m else ""
            entry_url = f"{base_url}#{quote(anchor)}" if anchor else updates_url
            key = f"{current_date} | {text}" if current_date else text
            entries.append(
                {
                    "key": key,
                    "date": current_date,
                    "title": text,
                    "url": entry_url,
                }
            )

    if not entries:
        raise RuntimeError("更新日志未解析到任何条目，官方文档结构可能已变化")
    return entries


def _normalize_status_incident(item: dict[str, Any]) -> dict[str, str]:
    inc_id = str(item.get("change_id") or item.get("id") or "")
    title = str(item.get("title") or item.get("name") or "DeepSeek 服务状态异常").strip()
    status = str(item.get("status") or "").strip().lower()
    inc_type = str(item.get("type") or "incident").strip().lower()
    affected = item.get("affected_components") or item.get("components") or []
    affected_names: list[str] = []
    if isinstance(affected, list):
        for comp in affected:
            if isinstance(comp, dict) and comp.get("name"):
                affected_names.append(str(comp["name"]).strip())
            elif isinstance(comp, str) and comp.strip():
                affected_names.append(comp.strip())
    key = inc_id if inc_id else f"{inc_type}:{title}"
    return {
        "id": key,
        "title": title,
        "status": status,
        "type": inc_type,
        "affected": "、".join(affected_names[:3]),
    }


def parse_status_page(html_text: str) -> dict[str, Any]:
    """
    解析 https://status.deepseek.com/ (Flashduty Next.js RSC 页面) 的实时服务状态。
    返回:
      {
        "operational": bool,
        "active_incidents": list[dict[str, str]],
        "components_count": int,
      }
    """
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)</script>', html_text, re.S)
    if not chunks:
        raise RuntimeError("状态页未找到 Next.js 数据块，页面结构可能已变化")

    found_active_summary = False
    components_count = 0
    active_by_id: dict[str, dict[str, str]] = {}

    resolved_statuses = {"resolved", "completed", "postmortem", "operational"}

    def validate_changes(items, field):
        if not isinstance(items, list):
            raise RuntimeError(f"状态页 {field} 不是列表")
        for item in items:
            if (not isinstance(item, dict)
                    or not isinstance(item.get("status"), str) or not item["status"].strip()
                    or not any(type(item.get(k)) in (str, int) and str(item[k]).strip()
                               for k in ("change_id", "id", "title", "name"))):
                raise RuntimeError(f"状态页 {field} 事件格式异常")
        return items

    decoded_parts = []
    for raw_chunk in chunks:
        try:
            decoded_parts.append(json.loads(f'"{raw_chunk}"'))
        except ValueError as exc:
            raise RuntimeError("状态页数据块损坏") from exc

    for line in "".join(decoded_parts).splitlines():
        if ":" not in line:
            continue
        _, payload = line.split(":", 1)
        if '"active_changes"' not in payload and '"initialCalendarData"' not in payload:
            continue
        try:
            obj = json.loads(payload)
        except ValueError as exc:
            raise RuntimeError("状态页事件数据损坏") from exc
        props = obj[3] if isinstance(obj, list) and len(obj) > 3 and isinstance(obj[3], dict) else None
        if not isinstance(props, dict):
            continue

        # 1. 主数据源：active_changes（实时进行中的服务异常/维护）
        initial_data = props.get("initialData")
        if isinstance(initial_data, dict) and "active_changes" in initial_data:
            found_active_summary = True
            page = initial_data.get("page")
            if isinstance(page, dict) and isinstance(page.get("components"), list):
                components_count = len(page["components"])
            for item in validate_changes(initial_data["active_changes"], "active_changes"):
                norm = _normalize_status_incident(item)
                if norm["status"] not in resolved_statuses:
                    active_by_id[norm["id"]] = norm

        if "initialCalendarData" in props:
            cal_data = props["initialCalendarData"]
            if not isinstance(cal_data, dict):
                raise RuntimeError("状态页日历格式异常")
            for item in validate_changes(cal_data.get("changes"), "changes"):
                norm = _normalize_status_incident(item)
                if norm["status"] not in resolved_statuses:
                    active_by_id.setdefault(norm["id"], norm)

    if not found_active_summary:
        raise RuntimeError("状态页未解析到 active_changes 字段，页面结构可能已变化")

    active_list = list(active_by_id.values())
    return {
        "operational": len(active_list) == 0,
        "active_incidents": active_list,
        "components_count": components_count,
    }


def matches_keywords(text: str, keywords: list[str]) -> bool:
    if not keywords:
        return True
    lowered = text.lower()
    return any(str(kw).lower() in lowered for kw in keywords if str(kw).strip())


def truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


class DeepSeekWatcher:
    def __init__(self) -> None:
        self.config = load_config()
        self.state = load_state()
        self._saved_state = deepcopy(self.state)

        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self.check_lock = threading.Lock()

        self.icon_normal = create_badge_icon(None)
        self.icon_new = create_badge_icon((34, 197, 94, 255))       # 绿点：官方新模型/文档更新
        self.icon_degraded = create_badge_icon((245, 158, 11, 255))  # 橙点：DeepSeek 服务状态异常
        self.icon_error = create_badge_icon((239, 68, 68, 255))      # 红点：本地监听报错/超时

        # 落盘一份 icon.png 供 Windows Toast 通知使用
        try:
            if not ICON_PATH.exists():
                self.icon_normal.save(ICON_PATH, format="PNG")
        except Exception as exc:
            logger.warning("保存 icon.png 失败: %s", exc)

        self.tray_icon: pystray.Icon | None = None
        self.status_text = "初始化中..."
        self.service_status_text = "检查中"
        self.last_check_str = "尚未检查"
        self.consecutive_failures = 0
        self.failure_alert_sent = bool(self.state.get("failure_alert_sent", False))
        self.service_degraded = bool(self.state.get("service_degraded", False))
        self.has_unread_update = False

    def _update_tray_visuals(self) -> None:
        if self.tray_icon is None:
            return
        try:
            if self.consecutive_failures >= self.config["alert_after_consecutive_failures"]:
                self.tray_icon.icon = self.icon_error
            elif self.has_unread_update:
                self.tray_icon.icon = self.icon_new
            elif self.service_degraded:
                self.tray_icon.icon = self.icon_degraded
            else:
                self.tray_icon.icon = self.icon_normal

            latest = self.state.get("latest") or {}
            latest_title = latest.get("title") or "暂无"
            tooltip = (
                f"{APP_NAME}\n"
                f"监听: {self.status_text} | 服务: {self.service_status_text}\n"
                f"上次: {self.last_check_str}\n"
                f"最新: {latest_title}"
            )
            # Windows 托盘 Tooltip 最长 127 字符
            self.tray_icon.title = truncate(tooltip, 120)
            self.tray_icon.update_menu()
        except Exception as exc:
            logger.warning("刷新托盘状态失败: %s", exc)

    def _check_docs(self, news_urls, update_entries, pool, keywords, now_iso, errors):
        known_news: dict[str, Any] = self.state.setdefault("news_urls", {})
        known_updates: dict[str, Any] = self.state.setdefault("updates", {})

        new_events: list[dict[str, str]] = []

        if not self.state.get("initialized"):
            for u in news_urls:
                known_news[u] = {"first_seen": now_iso}
            for entry in update_entries:
                known_updates[entry["key"]] = {
                    "date": entry["date"],
                    "title": entry["title"],
                    "url": entry["url"],
                    "first_seen": now_iso,
                }
            if update_entries:
                top = update_entries[0]
                self.state["latest"] = {
                    "title": f"{top['date']} {top['title']}".strip(),
                    "url": top["url"],
                }
            self.state["initialized"] = True
            logger.info(
                "文档基线初始化完成：记录 %d 条新闻链接、%d 条更新日志。",
                len(known_news),
                len(known_updates),
            )
        else:
            unseen = [u for u in dict.fromkeys(news_urls) if u not in known_news]
            timeout = self.config["request_timeout_seconds"]
            for u, title in zip(unseen, pool.map(fetch_news_title, unseen, [timeout] * len(unseen))):
                if not title:
                    if keywords and not matches_keywords(u, keywords):
                        errors.append(f"新闻标题未获取，稍后重试: {u}")
                        continue
                    title = f"官方新闻公告 ({u.rstrip('/').split('/')[-1]})"
                known_news[u] = {"title": title, "first_seen": now_iso}
                if matches_keywords(f"{title} {u}", keywords):
                    new_events.append(
                        {
                            "source": "官方新闻公告",
                            "title": title,
                            "url": u,
                        }
                    )

            for entry in update_entries:
                if entry["key"] not in known_updates:
                    known_updates[entry["key"]] = {
                        "date": entry["date"],
                        "title": entry["title"],
                        "url": entry["url"],
                        "first_seen": now_iso,
                    }
                    display_title = (
                        f"{entry['date']} {entry['title']}"
                        if entry["date"]
                        else entry["title"]
                    )
                    if matches_keywords(f"{display_title} {entry['url']}", keywords):
                        new_events.append(
                            {
                                "source": "官方更新日志",
                                "title": display_title,
                                "url": entry["url"],
                            }
                        )

            if new_events:
                self.state["latest"] = {
                    "title": new_events[0]["title"],
                    "url": new_events[0]["url"],
                }
            elif update_entries and not self.state.get("latest"):
                top = update_entries[0]
                self.state["latest"] = {
                    "title": f"{top['date']} {top['title']}".strip(),
                    "url": top["url"],
                }

        return new_events

    def _check_status_page(self, status_html: str):
        parsed = parse_status_page(status_html)
        active_incidents = parsed["active_incidents"]
        known = set(self.state["notified_incidents"])
        known.update(i["id"] for i in self.state["pending_incidents"])
        new_incidents = [i for i in active_incidents if i["id"] not in known]
        self.service_degraded = not parsed["operational"]
        self.state["service_degraded"] = self.service_degraded
        self.service_status_text = "正常" if parsed["operational"] else f"异常 ({len(active_incidents)} 项)"

        return parsed["operational"], new_incidents

    def _save_changes(self, errors: list[str]) -> None:
        if self.state == self._saved_state:
            return
        try:
            save_state(self.state)
            self._saved_state = deepcopy(self.state)
        except OSError as exc:
            errors.append(f"保存状态文件失败: {exc}")
            logger.error("保存 state.json 失败: %s", exc)

    def check_once(self, manual: bool = False) -> dict[str, Any]:
        """执行一次完整的官方文档 + 官方服务状态拉取与增量比对。"""
        with self.check_lock:
            self.config = load_config()
            timeout = self.config["request_timeout_seconds"]
            sitemap_url = self.config["sitemap_url"]
            updates_url = self.config["updates_url"]
            status_url = self.config["status_url"]
            keywords = self.config.get("keyword_filter") or []

            now_str = time.strftime("%H:%M:%S")
            now_iso = time.strftime("%Y-%m-%d %H:%M:%S")

            new_events: list[dict[str, str]] = []
            new_incidents: list[dict[str, str]] = []
            errors: list[str] = []
            # 工作线程只请求数据，状态变更全部在检查锁内串行完成。
            with ThreadPoolExecutor(max_workers=3) as pool:
                sitemap = pool.submit(fetch_text, sitemap_url, timeout)
                updates = pool.submit(fetch_text, updates_url, timeout)
                status = pool.submit(fetch_text, status_url, timeout)
                try:
                    new_events = self._check_docs(
                        parse_sitemap_news_urls(sitemap.result()),
                        parse_updates_entries(updates.result(), updates_url),
                        pool, keywords, now_iso, errors,
                    )
                except Exception as exc:
                    errors.append(f"官方文档检查失败: {exc}")
                    logger.warning("官方文档检查失败: %s", exc)
                try:
                    was_degraded = self.service_degraded
                    operational, new_incidents = self._check_status_page(status.result())
                    if was_degraded and operational:
                        logger.info("DeepSeek 官方服务状态已恢复正常。")
                except Exception as exc:
                    self.service_status_text = "检查失败"
                    errors.append(f"官方状态页检查失败: {exc}")
                    logger.warning("官方状态页检查失败: %s", exc)

            pending = self.state["pending_events"]
            incidents = self.state["pending_incidents"]
            pending.extend(new_events)
            incidents.extend(new_incidents)
            had_notifications = bool(pending or incidents)
            if pending:
                self.has_unread_update = True
                if self._notify_new_events(pending):
                    pending.clear()
                else:
                    errors.append("文档通知失败，等待重试")
            if incidents:
                if self._notify_status_incidents(incidents, status_url):
                    notified = self.state["notified_incidents"]
                    for inc in incidents:
                        notified[inc["id"]] = {"title": inc["title"], "first_seen": now_iso}
                    self.state["notified_incidents"] = dict(list(notified.items())[-200:])
                    incidents.clear()
                else:
                    errors.append("服务异常通知失败，等待重试")

            # 4. 处理本地监听错误/超时/5xx/解析失败 -> 什么来了？
            self.last_check_str = now_str
            if not errors and self.state != self._saved_state:
                self.state["last_success"] = now_iso
            self._save_changes(errors)
            previous_alert = self.failure_alert_sent
            if errors:
                self.consecutive_failures += 1
                self.status_text = f"报错 (连续 {self.consecutive_failures} 次)"
                err_summary = "；".join(errors)
                threshold = self.config["alert_after_consecutive_failures"]
                error_title = self.config.get("error_title") or "什么来了？"

                if manual:
                    send_toast(
                        title=error_title,
                        msg=f"手动检查出错：{err_summary}",
                        launch_url=LOG_PATH.as_uri(),
                        action_label="查看日志",
                        action_url=LOG_PATH.as_uri(),
                        long_duration=True,
                        sound=True,
                        tray_fallback=self.tray_icon,
                    )
                elif self.consecutive_failures >= threshold and not self.failure_alert_sent:
                    self.failure_alert_sent = send_toast(
                        title=error_title,
                        msg=f"监听连续 {self.consecutive_failures} 次出错（恢复前不会重复弹窗）：{err_summary}",
                        launch_url=LOG_PATH.as_uri(),
                        action_label="查看日志",
                        action_url=LOG_PATH.as_uri(),
                        long_duration=True,
                        sound=True,
                        tray_fallback=self.tray_icon,
                    )
                    self.state["failure_alert_sent"] = self.failure_alert_sent
            else:
                self.consecutive_failures = 0
                self.status_text = "正常"
                if self.failure_alert_sent:
                    logger.info("本地监听检查已恢复正常。")
                    if send_toast(
                        title="DeepSeek 监听已恢复正常",
                        msg="官方文档与状态页均已恢复访问，继续后台监听。",
                        sound=False,
                        tray_fallback=self.tray_icon,
                    ):
                        self.failure_alert_sent = False
                        self.state["failure_alert_sent"] = False

                if manual and not had_notifications:
                    latest = (self.state.get("latest") or {}).get("title") or "无"
                    send_toast(
                        title="DeepSeek 暂无新动态",
                        msg=f"服务状态：{self.service_status_text}｜最新文档：{latest}",
                        launch_url=updates_url,
                        sound=False,
                        tray_fallback=self.tray_icon,
                    )

            if previous_alert != self.failure_alert_sent:
                self._save_changes(errors)
                if errors and not self.consecutive_failures:
                    self.status_text = "保存失败"

            self._update_tray_visuals()
            return {
                "status": self.status_text,
                "service_status": self.service_status_text,
                "new_events": new_events,
                "new_incidents": new_incidents,
                "errors": errors,
            }

    def _notify_new_events(self, events: list[dict[str, str]]) -> bool:
        alert_title = self.config.get("update_title") or "大的来了！"
        if len(events) == 1:
            ev = events[0]
            return send_toast(
                title=alert_title,
                msg=f"[{ev['source']}] {ev['title']}",
                launch_url=ev["url"],
                action_label="打开官方页面",
                action_url=ev["url"],
                long_duration=True,
                sound=True,
                tray_fallback=self.tray_icon,
            )
        else:
            primary = events[0]
            lines = [f"• {e['title']}" for e in events[:3]]
            if len(events) > 3:
                lines.append(f"…等共 {len(events)} 条更新")
            return send_toast(
                title=alert_title,
                msg="\n".join(lines),
                launch_url=primary["url"],
                action_label="打开最新公告",
                action_url=primary["url"],
                long_duration=True,
                sound=True,
                tray_fallback=self.tray_icon,
            )

    def _notify_status_incidents(self, incidents: list[dict[str, str]], status_url: str) -> bool:
        status_title = self.config.get("status_issue_title") or "大的要来了？"
        if len(incidents) == 1:
            inc = incidents[0]
            detail = inc["title"]
            if inc.get("affected"):
                detail += f"\n受影响：{inc['affected']}"
            return send_toast(
                title=status_title,
                msg=detail,
                launch_url=status_url,
                action_label="查看状态页",
                action_url=status_url,
                long_duration=True,
                sound=True,
                tray_fallback=self.tray_icon,
            )
        else:
            lines = [f"• {i['title']}" for i in incidents[:3]]
            if len(incidents) > 3:
                lines.append(f"…等共 {len(incidents)} 项服务异常")
            return send_toast(
                title=status_title,
                msg="\n".join(lines),
                launch_url=status_url,
                action_label="查看状态页",
                action_url=status_url,
                long_duration=True,
                sound=True,
                tray_fallback=self.tray_icon,
            )

    def _poll_loop(self) -> None:
        logger.info("后台轮询线程已启动（间隔 %d 秒）", self.config["check_interval_seconds"])
        try:
            self.check_once(manual=False)
            while not self.stop_event.is_set():
                interval = self.config["check_interval_seconds"]
                woke = self.wake_event.wait(timeout=interval)
                if self.stop_event.is_set():
                    break
                if woke:
                    self.wake_event.clear()
                    self.check_once(manual=True)
                else:
                    self.check_once(manual=False)
        except BaseException as exc:
            report_fatal_crash(exc, tray_fallback=self.tray_icon)
            if self.tray_icon is not None:
                try:
                    self.tray_icon.stop()
                except Exception:
                    pass

    # ---------- 托盘菜单回调 ----------

    def _on_check_now(self, icon: pystray.Icon, item: pystray.MenuItem) -> None:
        self.has_unread_update = False
        self._update_tray_visuals()
        self.wake_event.set()

    def _on_open_latest(self, icon: pystray.Icon, item: pystray.MenuItem) -> None:
        self.has_unread_update = False
        self._update_tray_visuals()
        latest = self.state.get("latest") or {}
        url = latest.get("url") or self.config["updates_url"]
        webbrowser.open(url)

    def _on_open_updates(self, icon: pystray.Icon, item: pystray.MenuItem) -> None:
        self.has_unread_update = False
        self._update_tray_visuals()
        webbrowser.open(self.config["updates_url"])

    def _on_open_status(self, icon: pystray.Icon, item: pystray.MenuItem) -> None:
        webbrowser.open(self.config["status_url"])

    def _on_open_log(self, icon: pystray.Icon, item: pystray.MenuItem) -> None:
        if not LOG_PATH.exists():
            LOG_PATH.touch()
        os.startfile(str(LOG_PATH))

    def _on_open_config(self, icon: pystray.Icon, item: pystray.MenuItem) -> None:
        os.startfile(str(CONFIG_PATH))

    def _on_test_notify(self, icon: pystray.Icon, item: pystray.MenuItem) -> None:
        self.config = load_config()
        alert_title = self.config.get("update_title") or "大的来了！"
        send_toast(
            title=alert_title,
            msg="[测试通知] DeepSeek 官方文档有新模型或更新日志时，就会弹出这样的提醒！",
            launch_url=self.config["updates_url"],
            action_label="打开官方更新日志",
            action_url=self.config["updates_url"],
            long_duration=False,
            sound=True,
            tray_fallback=self.tray_icon,
        )

    def _on_toggle_autostart(self, icon: pystray.Icon, item: pystray.MenuItem) -> None:
        try:
            new_state = not is_autostart_enabled()
            set_autostart(new_state)
            self._update_tray_visuals()
            send_toast(
                title="开机自启动已更新",
                msg="已开启开机自启动。" if new_state else "已关闭开机自启动。",
                sound=False,
                tray_fallback=self.tray_icon,
            )
        except Exception as exc:
            logger.error("切换开机自启失败: %s", exc)
            send_toast(
                title="设置开机自启动失败",
                msg=str(exc),
                sound=True,
                tray_fallback=self.tray_icon,
            )

    def _on_quit(self, icon: pystray.Icon, item: pystray.MenuItem) -> None:
        logger.info("用户手动退出 DeepSeek 监听程序。")
        self.stop_event.set()
        self.wake_event.set()
        icon.stop()

    def _build_menu(self) -> pystray.Menu:
        return pystray.Menu(
            pystray.MenuItem(
                lambda _: f"监听: {self.status_text}｜服务: {self.service_status_text} ({self.last_check_str})",
                None,
                enabled=False,
            ),
            pystray.MenuItem(
                lambda _: "最新: "
                + truncate((self.state.get("latest") or {}).get("title") or "加载中...", 26),
                self._on_open_latest,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("立即检查", self._on_check_now, default=True),
            pystray.MenuItem("打开官方更新日志", self._on_open_updates),
            pystray.MenuItem("打开官方状态页", self._on_open_status),
            pystray.MenuItem("查看运行日志", self._on_open_log),
            pystray.MenuItem("打开配置文件", self._on_open_config),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("测试弹窗通知", self._on_test_notify),
            pystray.MenuItem(
                "开机自启动",
                self._on_toggle_autostart,
                checked=lambda _: is_autostart_enabled(),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出", self._on_quit),
        )

    def run(self) -> None:
        self.tray_icon = pystray.Icon(
            name="deepseek_docs_watcher",
            icon=self.icon_normal,
            title=f"{APP_NAME} - 启动中...",
            menu=self._build_menu(),
        )

        def setup(icon: pystray.Icon) -> None:
            icon.visible = True
            if self.config.get("notify_on_startup"):
                send_toast(
                    title="DeepSeek 监听已启动",
                    msg=f"后台每 {self.config['check_interval_seconds'] // 60} 分钟检查一次官方文档与状态页。",
                    sound=False,
                    tray_fallback=icon,
                )
            worker = threading.Thread(target=self._poll_loop, name="DeepSeekPollThread", daemon=True)
            worker.start()

        logger.info("启动托盘图标主循环 (PID=%d)", os.getpid())
        self.tray_icon.run(setup=setup)


_crash_reported = False


def report_fatal_crash(exc: BaseException, tray_fallback: pystray.Icon | None = None) -> None:
    """崩溃兜底：写入完整堆栈并弹窗通知用户。"""
    global _crash_reported
    if _crash_reported:
        return
    _crash_reported = True
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    logger.critical("监听程序发生未捕获崩溃:\n%s", tb)
    cfg = load_config()
    error_title = cfg.get("error_title") or "什么来了？"
    send_toast(
        title=error_title,
        msg=f"监听程序异常崩溃（{type(exc).__name__}: {exc}），请点击查看详细错误日志。",
        launch_url=LOG_PATH.as_uri(),
        action_label="查看崩溃日志",
        action_url=LOG_PATH.as_uri(),
        long_duration=True,
        sound=True,
        tray_fallback=tray_fallback,
    )
    # 稍等片刻让 PowerShell 通知子进程顺利拉起
    time.sleep(0.5)


def install_crash_hooks() -> None:
    def _sys_hook(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        report_fatal_crash(exc_value)

    def _thread_hook(args: threading.ExceptHookArgs):
        if issubclass(args.exc_type, (KeyboardInterrupt, SystemExit)):
            return
        if args.exc_value is not None:
            report_fatal_crash(args.exc_value)

    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook


def acquire_single_instance_mutex():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    ctypes.set_last_error(0)
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    last_err = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(last_err)
    if last_err == 183:  # ERROR_ALREADY_EXISTS
        if handle:
            kernel32.CloseHandle(handle)
        return None
    return handle


def main() -> None:
    parser = argparse.ArgumentParser(description="DeepSeek 官方文档与服务状态监听托盘程序")
    parser.add_argument("--enable-autostart", action="store_true", help="开启 Windows 开机自启动后退出")
    parser.add_argument("--disable-autostart", action="store_true", help="关闭 Windows 开机自启动后退出")
    parser.add_argument("--check-once", action="store_true", help="仅执行一次检查并打印结果后退出")
    parser.add_argument("--test-notify", action="store_true", help="发送一条测试通知后退出")
    args = parser.parse_args()

    if args.enable_autostart:
        set_autostart(True)
        print("Autostart enabled:", get_autostart_command())
        return
    if args.disable_autostart:
        set_autostart(False)
        print("Autostart disabled")
        return

    install_crash_hooks()

    if args.test_notify:
        watcher = DeepSeekWatcher()
        alert_title = watcher.config.get("update_title") or "大的来了！"
        ok = send_toast(
            title=alert_title,
            msg="[测试通知] DeepSeek 官方文档有新模型或更新日志时，就会弹出这样的提醒！",
            launch_url=watcher.config["updates_url"],
            action_label="打开官方更新日志",
            action_url=watcher.config["updates_url"],
            long_duration=False,
            sound=True,
        )
        print("Test notification sent:", ok)
        return

    mutex_handle = acquire_single_instance_mutex()
    if args.check_once:
        if mutex_handle is None:
            print(json.dumps({"errors": ["已有实例正在运行，请使用托盘立即检查"]}, ensure_ascii=False))
            raise SystemExit(2)
        try:
            watcher = DeepSeekWatcher()
            res = watcher.check_once(manual=False)
            print(
                json.dumps(
                    {
                        "status": res["status"],
                        "service_status": res["service_status"],
                        "latest": watcher.state.get("latest"),
                        "news_count": len(watcher.state.get("news_urls", {})),
                        "updates_count": len(watcher.state.get("updates", {})),
                        "new_events": res["new_events"],
                        "new_incidents": res["new_incidents"],
                        "errors": res["errors"],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return
        finally:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(mutex_handle))

    if mutex_handle is None:
        logger.info("检测到已有实例在运行，本次启动直接退出。")
        send_toast(
            title="DeepSeek 监听已在后台运行",
            msg="请查看任务栏右下角系统托盘图标。",
            sound=False,
        )
        return

    try:
        watcher = DeepSeekWatcher()
        watcher.run()
    except (KeyboardInterrupt, SystemExit):
        pass
    except BaseException as exc:
        report_fatal_crash(exc)
        raise
    finally:
        ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(mutex_handle))


if __name__ == "__main__":
    main()
