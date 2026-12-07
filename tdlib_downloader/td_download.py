#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TDLib batch downloader for Telegram chats and forum topics.

The downloader walks message history (optionally one forum topic), rebuilds
directories from the uploader's "📁 relative/path" markers, keeps original
document file names, and resumes with a JSONL state file.

TDLib stores downloaded files inside its own database directory first, then
this tool moves the completed file to --dest.  Keep the TDLib data directory
exclusive to one process; do not share it with the TDLib uploader while that
uploader is running.

Use --parallel N to download several files at once (default 1, maximum 16).
TDLib still queues the actual transfers, so parallel files improve throughput
only up to the account/line limit.
"""
import argparse
import asyncio
import csv
import io
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime, timezone

APP_DIR = os.path.dirname(os.path.abspath(__file__))

try:
    from aiotdlib import Client, ClientSettings, ClientProxySettings, ClientProxyType
    from aiotdlib.api import types
    TD_IMPORT_ERROR = None
except Exception as _exc:
    Client = ClientSettings = ClientProxySettings = ClientProxyType = None
    types = None
    TD_IMPORT_ERROR = _exc


def env_int(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def env_bool(name, default=False):
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "no", "off")


CHAT = os.environ.get("TG_CHAT", "")
TOPIC = env_int("TG_TOPIC", 0)
DEST = os.environ.get("TG_DEST", "")
DATA_DIR = os.environ.get("TG_TDLIB_DATA", os.path.join(APP_DIR, "tdlib_data"))
TDLIB_LIB = os.environ.get("TG_TDLIB_LIB", "")
STATE = os.environ.get("TG_STATE", os.path.join(APP_DIR, "download_state.jsonl"))
API_ID = env_int("TG_API_ID", 0)
API_HASH = os.environ.get("TG_API_HASH", "")
PHONE = os.environ.get("TG_PHONE", "")
PASSWORD = os.environ.get("TG_2FA", "")
CODE_FILE = os.environ.get("TG_CODE_FILE", "")
EXT_FILTER = os.environ.get("TG_EXT", "")
MIN_SIZE = env_int("TG_MIN_SIZE", 0)
MAX_SIZE = env_int("TG_MAX_SIZE", 0)
SINCE = os.environ.get("TG_SINCE", "")
UNTIL = os.environ.get("TG_UNTIL", "")
MIN_ID = env_int("TG_MIN_ID", 0)
MAX_ID = env_int("TG_MAX_ID", 0)
IDS = os.environ.get("TG_IDS", "")
LIMIT = env_int("TG_LIMIT", 0)
FLAT = env_bool("TG_FLAT", False)
SAVE_TEXT = env_bool("TG_SAVE_TEXT", False)
SKIP_TEXT = env_bool("TG_SKIP_TEXT", True)
TREE_EXPORT = env_bool("TG_TREE", True)
MANIFEST_EXPORT = env_bool("TG_MANIFEST", True)
TREE_FILE = os.environ.get("TG_TREE_FILE", "")
SHOW_IDS = env_bool("TG_SHOW_IDS", False)
SHUTDOWN = env_bool("TG_SHUTDOWN", False)
SHUTDOWN_DELAY = env_int("TG_SHUTDOWN_DELAY", 30)
SHUTDOWN_CMD = os.environ.get("TG_SHUTDOWN_CMD", "systemctl poweroff")
RETRY = env_int("TG_RETRY", 5)
RETRY_WAIT = env_int("TG_RETRY_WAIT", 5)
CONNECT_RETRIES = env_int("TG_CONNECT_RETRIES", 6)
CONNECT_WAIT = env_int("TG_CONNECT_WAIT", 10)
PARALLEL = env_int("TG_PARALLEL", 1)
DIR_MARKER = "📁"
LOCAL_TZ = datetime.now().astimezone().tzinfo or timezone.utc
ACTIVE_PROG = None
TARGET_LOCK = asyncio.Lock()
RESERVED_TARGETS = set()


def log(msg):
    p = ACTIVE_PROG
    if p is not None:
        p.clear()
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def die(msg, code=1):
    print(f"错误: {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


def hard_exit(code=0):
    """TDLib 1.8.46 的 Python 封装在 stop() 时可能 abort；直接结束进程，退出码可控。"""
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(code)


def human(n):
    try:
        n = float(n or 0)
    except (TypeError, ValueError):
        n = 0
    neg = n < 0
    n = abs(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            txt = f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
            return ("-" if neg else "") + txt
        n /= 1024


def fmt_eta(sec):
    sec = int(max(0, sec or 0))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m{sec % 60:02d}s"
    return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"


def parse_size(s):
    if s is None or str(s).strip() == "":
        return 0
    txt = str(s).strip().upper().replace("IB", "B")
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([KMGTP]?B?)?$", txt)
    if not m:
        die(f"无法识别大小: {s}（示例：100M、2G、500KB）")
    num = float(m.group(1))
    unit = (m.group(2) or "B").rstrip("B") or ""
    mult = {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3,
            "T": 1024 ** 4, "P": 1024 ** 5}[unit]
    return int(num * mult)


def _date_bound(s, end=False):
    if not s:
        return None
    txt = s.strip()
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    date_only = len(txt) == 10
    try:
        d = datetime.fromisoformat(txt)
    except ValueError:
        die(f"时间格式不对：{s}（示例：2024-06-30 或 \"2024-06-30 14:30\"）")
    if d.tzinfo is None:
        d = d.replace(tzinfo=LOCAL_TZ)
    if date_only and end:
        d = d.replace(hour=23, minute=59, second=59, microsecond=999999)
    return d


def parse_ids(s):
    if not s:
        return None
    out = set()
    for part in s.replace("，", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            try:
                lo, hi = int(a), int(b)
            except ValueError:
                die(f"消息 id 区间不对：{part}")
            if lo > hi:
                lo, hi = hi, lo
            out.update(range(lo, hi + 1))
        else:
            try:
                out.add(int(part))
            except ValueError:
                die(f"消息 id 不对：{part}")
    return out or None


def enc_msg_id(mid):
    """Telegram server message id -> TDLib Message.id in a forum topic."""
    return int(mid) << 20


def server_msg_id(mid):
    """TDLib Message.id in a forum topic -> message id shown by Telegram links."""
    return int(mid) >> 20


def safe_component(name, fallback="file"):
    name = str(name or "").replace("\\", "_").replace("/", "_")
    name = name.replace("\x00", "")
    name = name.strip().strip(".")
    if not name:
        name = fallback
    if name in (".", ".."):
        name = fallback
    return name


def safe_relpath(path):
    path = (path or "").replace("\\", "/")
    path = path.replace("\x00", "")
    parts = []
    for p in path.split("/"):
        p = p.strip()
        if not p or p == ".":
            continue
        if p == "..":
            continue
        parts.append(safe_component(p, "_"))
    return "/".join(parts)


def marker_path(text):
    if not text:
        return None
    t = text.strip()
    if not t.startswith(DIR_MARKER):
        return None
    return safe_relpath(t[len(DIR_MARKER):].strip())


def text_of(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(getattr(value, "text", value))


def parse_chat_spec(spec):
    spec = (spec or "").strip()
    if not spec:
        raise SystemExit("缺少 --chat 或 TG_CHAT")
    m = re.match(r"^(?:https?://)?t\.me/c/(\d+)(?:/(\d+))?(?:/.*)?$", spec)
    if m:
        tail = m.group(1)
        topic = int(m.group(2)) if m.group(2) else 0
        return int("-100" + tail), topic
    m = re.match(r"^(?:https?://)?t\.me/([A-Za-z0-9_]{3,})(?:/(\d+))?(?:/.*)?$", spec)
    if m:
        return "@" + m.group(1), int(m.group(2)) if m.group(2) else 0
    if spec.lower() in ("me", "self", "saved"):
        return "me", 0
    if spec.startswith("@"):
        return spec, 0
    try:
        return int(spec), 0
    except ValueError:
        die(f"无法识别的会话: {spec}（支持数字 id、@username、t.me/...）")


def build_proxy():
    host = os.environ.get("TG_PROXY_HOST", "").strip()
    port = env_int("TG_PROXY_PORT", 0)
    secret = os.environ.get("TG_PROXY_SECRET", "").strip()
    sni = os.environ.get("TG_PROXY_SNI", "").strip()
    raw = os.environ.get("TG_PROXY", "").strip()
    if raw and not host:
        parts = raw.split(":")
        if len(parts) >= 3:
            host, port_s, secret = parts[0], parts[1], parts[2]
            sni = parts[3] if len(parts) > 3 else sni
            try:
                port = int(port_s)
            except ValueError:
                raise SystemExit("TG_PROXY 端口无效")
    if not host:
        return None
    if not port or not secret:
        raise SystemExit("代理缺少端口或 secret")
    if sni and not secret.startswith("ee"):
        secret = "ee" + secret + sni.encode("utf-8").hex()
    return ClientProxySettings(
        host=host, port=port, type=ClientProxyType.MTPROTO, secret=secret)


if Client is not None:
    class TDClient(Client):
        async def _auth_get_code(self, code_type="SMS"):
            if CODE_FILE:
                log(f"等待验证码文件: {CODE_FILE}")
                for _ in range(600):
                    if os.path.exists(CODE_FILE):
                        code = open(CODE_FILE, encoding="utf-8").read().strip()
                        if code:
                            log("已读取验证码")
                            return code
                    await asyncio.sleep(1)
                raise RuntimeError("等待验证码超时")
            log(f"需要登录验证码 ({code_type})")
            return await asyncio.to_thread(input, "验证码: ")

        async def _auth_get_password(self):
            if PASSWORD:
                return PASSWORD
            import getpass
            return await asyncio.to_thread(getpass.getpass, "2FA 密码: ")
else:
    TDClient = None


class Progress:
    """One filename line plus one overwritten progress line."""

    def __init__(self, total_files, total_bytes):
        self.total_files = max(1, total_files)
        self.total_bytes = max(1, total_bytes)
        self.files_done = 0
        self.bytes_done = 0
        self.cur_name = ""
        self.cur_size = 0
        self.cur_cur = 0
        self.t0 = time.time()
        self.last_draw = 0.0
        self.last_non_tty = 0.0
        self.samples = []
        self.tty = sys.stdout.isatty()
        global ACTIVE_PROG
        ACTIVE_PROG = self

    def clear(self):
        if self.tty:
            sys.stdout.write("\r\033[K")
            sys.stdout.flush()

    def begin_file(self, name, idx, total, size, key=None):
        self.clear()
        self.cur_name = name
        self.cur_size = max(0, size or 0)
        self.cur_cur = 0
        self.samples = []
        if self.tty:
            print(f"[{idx}/{total}] {name} ({human(size)})", flush=True)
        else:
            print(f"[{idx}/{total}] {name} ({human(size)})", flush=True)

    def _speed(self):
        if len(self.samples) < 2:
            return 0.0
        t0, b0 = self.samples[0]
        t1, b1 = self.samples[-1]
        dt = t1 - t0
        if dt <= 0.05:
            return 0.0
        return max(0.0, (b1 - b0) / dt)

    def update(self, cur, total):
        self.cur_cur = max(0, cur or 0)
        if total:
            self.cur_size = max(self.cur_size, total)
        now = time.time()
        self.samples.append((now, self.cur_cur))
        while self.samples and now - self.samples[0][0] > 6:
            self.samples.pop(0)
        if self.tty:
            if now - self.last_draw < 0.2:
                return
            self.last_draw = now
            total_b = max(self.total_bytes, self.bytes_done + self.cur_size, 1)
            done = min(self.bytes_done + self.cur_cur, total_b)
            pct = done / total_b * 100
            sp = self._speed()
            if sp <= 0 and now > self.t0:
                sp = self.bytes_done / (now - self.t0)
            left = max(total_b - done, 0)
            eta = left / sp if sp > 0 else 0
            line = (f"  {pct:5.1f}% | {human(self.cur_cur)}/{human(self.cur_size)} "
                    f"| {human(sp)}/s | ETA {fmt_eta(eta)}")
            sys.stdout.write("\r" + line + "\033[K")
            sys.stdout.flush()
        elif now - self.last_non_tty >= 5:
            self.last_non_tty = now
            sp = self._speed()
            print(f"    {human(self.cur_cur)}/{human(self.cur_size)} "
                  f"{human(sp)}/s", flush=True)

    def file_done(self, size, dt, extra="", key=None, name=""):
        self.clear()
        self.files_done += 1
        self.bytes_done += max(0, size or 0)
        sp = (size / dt) if dt and dt > 0 else 0
        print(f"  ✔ {human(size)} / {dt:.1f}s = {human(sp)}/s{(' | ' + extra) if extra else ''}",
              flush=True)
        self.cur_name = ""

    def skipped(self, rel, size, key=None):
        self.clear()
        self.files_done += 1
        self.bytes_done += max(0, size or 0)
        print(f"  ↷ 已存在，跳过: {rel} ({human(size)})", flush=True)

    def fail(self, key, rel, err):
        self.clear()
        print(f"  ✘ {rel}: {str(err).splitlines()[0][:160]}", flush=True)

    def close(self):
        self.clear()


class FileProgress:
    """Route one worker's progress updates into ParallelProgress."""

    def __init__(self, parent, key, name):
        self.parent = parent
        self.key = key
        self.name = name

    def update(self, cur, total):
        self.parent.update(self.key, cur, total)

    def clear(self):
        pass


class ParallelProgress:
    """Aggregate bar for N concurrent files, with independent start/done lines."""

    def __init__(self, total_files, total_bytes, workers):
        self.total_files = max(1, total_files)
        self.total_bytes = max(1, total_bytes)
        self.workers = max(1, workers)
        self.files_done = 0
        self.bytes_done = 0
        self.active = {}
        self.samples = []
        self.t0 = time.time()
        self.last_draw = 0.0
        self.last_non_tty = 0.0
        self.tty = sys.stdout.isatty()
        global ACTIVE_PROG
        ACTIVE_PROG = self

    def clear(self):
        if self.tty:
            sys.stdout.write("\r\033[K")
            sys.stdout.flush()

    def begin_file(self, name, idx, total, size, key=None):
        self.clear()
        key = key or name
        self.active[key] = {"name": name, "cur": 0, "total": max(0, size or 0)}
        print(f"[{idx}/{total}] {name} ({human(size)})", flush=True)
        if self.tty:
            self._draw(force=True)

    def update(self, key, cur, total):
        item = self.active.get(key)
        if item is not None:
            item["cur"] = max(0, cur or 0)
            if total:
                item["total"] = max(item["total"], total)
        self._draw()

    def _draw(self, force=False):
        now = time.time()
        if not force:
            if self.tty and now - self.last_draw < 0.4:
                return
            if not self.tty and now - self.last_non_tty < 5:
                return
        if self.tty:
            self.last_draw = now
        else:
            self.last_non_tty = now
        active_bytes = sum(int(v.get("cur") or 0) for v in self.active.values())
        done = min(self.bytes_done + active_bytes, self.total_bytes)
        self.samples.append((now, done))
        while self.samples and now - self.samples[0][0] > 8:
            self.samples.pop(0)
        sp = 0.0
        if len(self.samples) >= 2:
            t0, b0 = self.samples[0]
            t1, b1 = self.samples[-1]
            if t1 - t0 > 0.05:
                sp = max(0.0, (b1 - b0) / (t1 - t0))
        left = max(self.total_bytes - done, 0)
        eta = left / sp if sp > 0 else 0
        pct = done / self.total_bytes * 100
        line = (f"  并行 {len(self.active)}/{self.workers} | {pct:5.1f}% | "
                f"{human(done)}/{human(self.total_bytes)} | {human(sp)}/s | ETA {fmt_eta(eta)}")
        if self.tty:
            sys.stdout.write("\r" + line + "\033[K")
            sys.stdout.flush()
        else:
            print(line, flush=True)

    def file_done(self, size, dt, extra="", key=None, name=""):
        self.clear()
        self.files_done += 1
        self.bytes_done += max(0, size or 0)
        self.active.pop(key, None)
        sp = (size / dt) if dt and dt > 0 else 0
        print(f"  ✔ {human(size)} / {dt:.1f}s = {human(sp)}/s{(' | ' + extra) if extra else ''}",
              flush=True)
        if self.tty:
            self._draw(force=True)

    def skipped(self, rel, size, key=None):
        self.clear()
        self.files_done += 1
        self.bytes_done += max(0, size or 0)
        self.active.pop(key, None)
        print(f"  ↷ 已存在，跳过: {rel} ({human(size)})", flush=True)

    def fail(self, key, rel, err):
        self.clear()
        self.active.pop(key, None)
        print(f"  ✘ {rel}: {str(err).splitlines()[0][:160]}", flush=True)
        if self.tty:
            self._draw(force=True)

    def close(self):
        self.clear()


async def resolve_chat(c, spec):
    parsed, link_topic = parse_chat_spec(spec)
    if link_topic:
        log(f"已从链接解析出话题/消息 id: {link_topic}")
    if parsed == "me":
        me = await c.api.get_me()
        chat = await c.get_chat(me.id, force_update=True)
    elif isinstance(parsed, str) and parsed.startswith("@"):
        chat = await c.api.search_public_chat(username=parsed[1:])
    else:
        chat = await c.get_chat(parsed, force_update=True)
    log(f"目标会话: {chat.id} {getattr(chat, 'title', '')}")
    return chat.id, link_topic


async def fetch_history(c, chat_id, topic):
    out = []
    seen = set()
    from_id = 0
    while True:
        if topic:
            res = await c.api.get_message_thread_history(
                chat_id=chat_id, message_id=enc_msg_id(topic), from_message_id=from_id,
                offset=0, limit=100, request_timeout=120)
        else:
            res = await c.api.get_chat_history(
                chat_id=chat_id, from_message_id=from_id, offset=0,
                limit=100, only_local=False, request_timeout=120)
        batch = []
        for m in res.messages:
            if m.id in seen:
                continue
            seen.add(m.id)
            batch.append(m)
        if not batch:
            break
        out.extend(batch)
        oldest = min(m.id for m in batch)
        # 消息按 id 降序；翻页后 oldest 必须比上一页的起点更小才算前进。
        if from_id and oldest >= from_id:
            break
        from_id = oldest
        if len(out) % 1000 < 100:
            log(f"已枚举 {len(out)} 条消息...")
    out.sort(key=lambda m: m.id)
    return out


def file_of_content(content, msg_id="?"):
    """Return (kind, File, name, mime). kind is media or text."""
    if isinstance(content, types.MessageDocument):
        d = content.document
        f = getattr(d, "document", None)
        name = getattr(d, "file_name", "") or f"document_{getattr(f, 'id', '?')}.bin"
        return "media", f, name, getattr(d, "mime_type", "")
    if isinstance(content, types.MessagePhoto):
        sizes = list(getattr(content.photo, "sizes", []) or [])
        if not sizes:
            return "media", None, "", ""
        ps = max(sizes, key=lambda s: (getattr(s, "width", 0) * getattr(s, "height", 0),
                                       getattr(s, "photo", None).id if getattr(s, "photo", None) else 0))
        f = getattr(ps, "photo", None)
        return "media", f, f"photo_{msg_id}.jpg", "image/jpeg"
    if isinstance(content, types.MessageVideo):
        v = content.video
        f = getattr(v, "video", None)
        name = getattr(v, "file_name", "") or f"video_{getattr(f, 'id', '?')}.mp4"
        return "media", f, name, getattr(v, "mime_type", "video/mp4")
    if isinstance(content, types.MessageAnimation):
        a = content.animation
        f = getattr(a, "animation", None)
        name = getattr(a, "file_name", "") or f"animation_{getattr(f, 'id', '?')}.mp4"
        return "media", f, name, getattr(a, "mime_type", "video/mp4")
    if isinstance(content, types.MessageAudio):
        a = content.audio
        f = getattr(a, "audio", None)
        name = getattr(a, "file_name", "") or f"audio_{getattr(f, 'id', '?')}.mp3"
        return "media", f, name, getattr(a, "mime_type", "audio/mpeg")
    return "other", None, "", ""


def message_text(msg):
    c = msg.content
    if isinstance(c, types.MessageText):
        return text_of(c.text)
    return ""


def size_of_file(f):
    if f is None:
        return 0
    try:
        return int(getattr(f, "size", 0) or getattr(f, "expected_size", 0) or 0)
    except (TypeError, ValueError):
        return 0


def want_msg(msg, id_set, since_ts, until_ts, id_min=0, id_max=0):
    """Return (kind, name, file, size, text) or None；目录标记总会被处理，用于恢复路径。"""
    text = message_text(msg)
    mp = marker_path(text)
    if mp is not None:
        return ("marker", mp, None, 0, "")
    if id_set is not None and msg.id not in id_set:
        return None
    if id_min and msg.id < id_min:
        return None
    if id_max and msg.id > id_max:
        return None
    if since_ts and msg.date < since_ts:
        return None
    if until_ts and msg.date > until_ts:
        return None
    kind, f, name, mime = file_of_content(msg.content, msg.id)
    if kind == "media" and f is not None and size_of_file(f) > 0:
        size = size_of_file(f)
        if size < MIN_SIZE or (MAX_SIZE and size > MAX_SIZE):
            return None
        if not EXT_FILTER:
            pass
        elif os.path.splitext(name)[1].lower().lstrip(".") not in {
                e.strip().lower().lstrip(".") for e in EXT_FILTER.split(",") if e.strip()}:
            return None
        return ("media", name, f, size, "")
    if SAVE_TEXT and text.strip():
        return ("text", f"{datetime.fromtimestamp(msg.date, LOCAL_TZ):%Y%m%d_%H%M%S}_{msg.id}.txt",
                None, len(text.encode("utf-8")), text)
    return None


def build_plan(messages):
    cur = ""
    plan = []
    total = 0
    since_ts = _date_bound(SINCE).timestamp() if SINCE else 0
    until_ts = _date_bound(UNTIL, end=True).timestamp() if UNTIL else 0
    raw_ids = parse_ids(IDS)
    if TOPIC and raw_ids:
        id_set = {enc_msg_id(x) for x in raw_ids}
    else:
        id_set = raw_ids
    id_min = enc_msg_id(MIN_ID) if (TOPIC and MIN_ID) else MIN_ID
    id_max = enc_msg_id(MAX_ID) if (TOPIC and MAX_ID) else MAX_ID
    stop = False
    for msg in messages:
        if id_max and msg.id > id_max:
            break
        got = want_msg(msg, id_set, since_ts, until_ts, id_min, id_max)
        if got is None:
            continue
        kind, val, f, size, text = got
        if kind == "marker":
            cur = "" if FLAT else val
            continue
        name = safe_component(val, f"file_{msg.id}")
        rel = name if FLAT or not cur else os.path.join(cur, name)
        plan.append((rel, msg, kind, size, f, text))
        total += size or 0
        if LIMIT and len(plan) >= LIMIT:
            break
    return plan, total


def render_inventory(plan, dest, show_ids=False):
    groups = {}
    for rel, msg, kind, size, f, text in plan:
        groups.setdefault(os.path.dirname(rel), []).append(
            (os.path.basename(rel), size, server_msg_id(msg.id) if TOPIC else msg.id))
    lines = ["# Telegram 下载清单", "",
             f"- 目标目录: {dest}",
             f"- 文件数: {len(plan)}",
             f"- 总体积: {human(sum((s or 0) for _, _, _, s, _, _ in plan))}", ""]
    for d in sorted(groups):
        lines += [f"## {d or '(根目录)'}", ""]
        for name, size, mid in groups[d]:
            extra = f"  (id={mid})" if show_ids else ""
            lines.append(f"- {name}  {human(size)}{extra}")
        lines.append("")
    return "\n".join(lines)


def render_manifest(plan):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["相对路径", "字节", "大小", "消息id", "类型"])
    for rel, msg, kind, size, f, text in plan:
        w.writerow([rel, size or "", human(size) if size else "",
                    server_msg_id(msg.id) if TOPIC else msg.id,
                    "文本" if kind == "text" else "媒体"])
    return buf.getvalue()


def dump_text(text, path):
    if not path:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    log(f"已写入: {path}")


def load_state(path):
    out = {}
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
                out[d["key"]] = d
            except Exception:
                pass
    return out


def save_state(f, **kw):
    f.write(json.dumps(kw, ensure_ascii=False) + "\n")
    f.flush()
    try:
        os.fsync(f.fileno())
    except Exception:
        pass


def unique_path(path, size, msg_id):
    if not os.path.exists(path) and os.path.abspath(path) not in RESERVED_TARGETS:
        return path
    try:
        if size is not None and os.path.exists(path) and os.path.getsize(path) == size:
            return None
    except OSError:
        pass
    stem, ext = os.path.splitext(path)
    cand = f"{stem} ({msg_id}){ext}"
    n = 2
    while os.path.exists(cand) or os.path.abspath(cand) in RESERVED_TARGETS:
        cand = f"{stem} ({msg_id}-{n}){ext}"
        n += 1
    return cand


async def download_one(c, f, dest_path, expected_size, prog):
    file_id = f.id
    total = expected_size or size_of_file(f)
    os.makedirs(os.path.dirname(os.path.abspath(dest_path)) or ".", exist_ok=True)
    # Ask TDLib to start (or resume) the full file.
    try:
        cur_file = await c.api.download_file(
            file_id=file_id, priority=1, offset=0, limit=0,
            synchronous=False, request_timeout=120)
    except Exception:
        cur_file = await c.api.get_file(file_id=file_id, request_timeout=60)
    t0 = time.time()
    last_t = t0
    last_bytes = -1
    stall = 0
    while True:
        try:
            cur_file = await c.api.get_file(file_id=file_id, request_timeout=60)
        except Exception as e:
            log(f"  读取下载状态失败: {type(e).__name__}: {str(e)[:100]}")
            await asyncio.sleep(2)
            continue
        local = getattr(cur_file, "local", None)
        downloaded = int(getattr(local, "downloaded_size", 0) or 0)
        total = max(total, size_of_file(cur_file))
        prog.update(downloaded, total)
        if getattr(local, "is_downloading_completed", False):
            src = getattr(local, "path", "") or ""
            if not src or not os.path.exists(src):
                raise RuntimeError(f"TDLib 已完成但找不到文件: {src!r}")
            if os.path.abspath(src) != os.path.abspath(dest_path):
                try:
                    os.replace(src, dest_path)
                except OSError:
                    shutil.copy2(src, dest_path)
                    try:
                        os.remove(src)
                    except OSError:
                        pass
            got = os.path.getsize(dest_path)
            if expected_size and got != expected_size:
                raise RuntimeError(f"大小不一致: 期望 {expected_size}, 实得 {got}")
            prog.update(got, got)
            return got, time.time() - t0
        if downloaded == last_bytes:
            stall += 1
        else:
            stall = 0
            last_bytes = downloaded
            last_t = time.time()
        if not getattr(local, "is_downloading_active", False):
            if stall >= 4:
                # Restart a stalled transfer once in a while.
                try:
                    await c.api.download_file(
                        file_id=file_id, priority=1, offset=downloaded,
                        limit=0, synchronous=False, request_timeout=120)
                except Exception:
                    pass
                stall = 0
        if time.time() - last_t > 300:
            raise RuntimeError("下载停滞超过 300 秒")
        await asyncio.sleep(0.5)


async def process_item(c, idx, item, total, dest, prog, state_f, parallel=False):
    rel, msg, kind, size, f, text = item
    path = os.path.join(dest, rel)
    skey = "file:" + rel
    if kind == "text":
        if os.path.exists(path):
            prog.skipped(rel, size, key=skey)
            return "skipped", None
        prog.begin_file(rel, idx, total, size, key=skey)
        try:
            os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
            got = os.path.getsize(path)
            prog.file_done(got, 0.1, key=skey, name=rel)
            save_state(state_f, key=skey, path=rel, size=got,
                       id=server_msg_id(msg.id) if TOPIC else msg.id, ts=time.time())
            return "downloaded", None
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            if parallel:
                prog.fail(skey, rel, err)
            else:
                prog.close()
                log(f"✘ {rel}: {err[:160]}")
            return "failed", (rel, err)
    if f is None:
        log(f"↷ 跳过无文件内容: {rel}")
        return "ignored", None
    if os.path.exists(path):
        try:
            if os.path.getsize(path) == size:
                prog.skipped(rel, size, key=skey)
                save_state(state_f, key=skey, path=rel, size=size,
                           id=server_msg_id(msg.id) if TOPIC else msg.id,
                           ts=time.time(), skipped=True)
                return "skipped", None
        except OSError:
            pass
    target = None
    async with TARGET_LOCK:
        target = unique_path(path, size, msg.id)
        if target is not None:
            RESERVED_TARGETS.add(os.path.abspath(target))
    if target is None:
        prog.skipped(rel, size, key=skey)
        return "skipped", None
    shown = os.path.relpath(target, dest)
    prog.begin_file(shown, idx, total, size, key=skey)
    try:
        fp = FileProgress(prog, skey, shown) if parallel else prog
        got, dt = await download_one(c, f, target, size, fp)
        prog.file_done(got, dt, key=skey, name=shown)
        save_state(state_f, key=skey, path=rel, size=got,
                   id=server_msg_id(msg.id) if TOPIC else msg.id,
                   dest=shown, ts=time.time())
        return "downloaded", None
    except Exception as e:
        RESERVED_TARGETS.discard(os.path.abspath(target))
        err = f"{type(e).__name__}: {e}"
        if parallel:
            prog.fail(skey, rel, err)
        else:
            prog.close()
            log(f"✘ {rel}: {err[:160]}")
        return "failed", (rel, err)


async def download_all(c, plan, dest, prog, done, state_f, parallel=1):
    downloaded = 0
    skipped = 0
    failed = []
    total = len(plan)

    async def run_one(idx, item):
        nonlocal downloaded, skipped
        rel = item[0]
        try:
            status, err = await process_item(c, idx, item, total, dest, prog, state_f,
                                             parallel=parallel > 1)
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            if parallel > 1:
                prog.fail("file:" + rel, rel, err)
            else:
                prog.close()
                log(f"✘ {rel}: {err[:160]}")
            status = "failed"
        if status == "downloaded":
            downloaded += 1
        elif status == "skipped":
            skipped += 1
        elif status == "failed":
            failed.append((rel, err or "unknown error"))

    if parallel > 1:
        workers = min(parallel, total)
        log(f"并发下载: {workers} 个文件")
        queue = asyncio.Queue()
        for idx, item in enumerate(plan, 1):
            queue.put_nowait((idx, item))

        async def worker():
            while True:
                try:
                    idx, item = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                await run_one(idx, item)

        await asyncio.gather(*(worker() for _ in range(workers)))
    else:
        for idx, item in enumerate(plan, 1):
            await run_one(idx, item)
    return downloaded, skipped, failed


def poweroff():
    import shlex
    import subprocess
    cmds = []
    if SHUTDOWN_CMD:
        parts = shlex.split(SHUTDOWN_CMD)
        if parts:
            cmds.append(parts)
    cmds.append(["systemctl", "poweroff"])
    cmds.append(["dbus-send", "--system", "--print-reply",
                 "--dest=org.freedesktop.login1", "/org/freedesktop/login1",
                 "org.freedesktop.login1.Manager.PowerOff", "boolean:true"])
    for cmd in cmds:
        try:
            r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
            if r.returncode == 0:
                log(f"已执行关机命令: {' '.join(cmd)}")
                return True
        except Exception as e:
            log(f"关机命令失败（{cmd[0]}）：{type(e).__name__}: {e}")
    log("关机失败：请手动关机")
    return False


async def amain():
    global CHAT, TOPIC, DEST, DATA_DIR, TDLIB_LIB, STATE, API_ID, API_HASH, PHONE, PASSWORD, CODE_FILE
    global EXT_FILTER, MIN_SIZE, MAX_SIZE, SINCE, UNTIL, MIN_ID, MAX_ID, IDS, LIMIT
    global FLAT, SAVE_TEXT, TREE_EXPORT, MANIFEST_EXPORT, TREE_FILE, SHOW_IDS
    global SHUTDOWN, SHUTDOWN_DELAY, SHUTDOWN_CMD, RETRY, RETRY_WAIT, CONNECT_RETRIES, CONNECT_WAIT, PARALLEL

    ap = argparse.ArgumentParser(description="Telegram TDLib 批量下载器（支持论坛话题）")
    ap.add_argument("--chat", default=CHAT, help="会话：数字 id、@username、t.me/... 或 me")
    ap.add_argument("--topic", type=int, default=TOPIC, help="论坛话题根消息 id；留空=主区")
    ap.add_argument("--dest", default=DEST, help="下载目录")
    ap.add_argument("--data-dir", default=DATA_DIR, help="TDLib 数据库目录（必须独占）")
    ap.add_argument("--tdlib-lib", default=TDLIB_LIB, help="libtdjson 路径；留空=aiotdlib 自带")
    ap.add_argument("--state", default=STATE, help="断点续传状态 JSONL")
    ap.add_argument("--phone", default=PHONE, help="登录手机号（含区号）")
    ap.add_argument("--code-file", default=CODE_FILE, help="从文件读取登录验证码")
    ap.add_argument("--tree", action="store_true", help="只打印清单，不下载")
    ap.add_argument("--tree-file", default=TREE_FILE, help="清单写入指定 .md")
    ap.add_argument("--dry-run", action="store_true", help="只枚举并打印，不下载")
    ap.add_argument("--ids", default=IDS, help="精确消息 id/区间，如 100-200,305")
    ap.add_argument("--min-id", type=int, default=MIN_ID)
    ap.add_argument("--max-id", type=int, default=MAX_ID)
    ap.add_argument("--since", default=SINCE, help="起始时间 YYYY-MM-DD [HH:MM[:SS]]")
    ap.add_argument("--until", default=UNTIL, help="结束时间")
    ap.add_argument("--ext", default=EXT_FILTER, help="扩展名过滤，如 jpg,mp4")
    ap.add_argument("--min-size", default="", help="最小体积，如 1M")
    ap.add_argument("--max-size", default="", help="最大体积")
    ap.add_argument("--limit", type=int, default=LIMIT, help="本次最多下载多少个文件")
    ap.add_argument("--flat", action="store_true", help="忽略 📁 标记，全部平铺")
    ap.add_argument("--save-text", action="store_true", help="同时保存非标记文本消息")
    ap.add_argument("--show-ids", action="store_true", help="清单显示消息 id")
    ap.add_argument("--no-tree", action="store_true", help="不写目录树")
    ap.add_argument("--no-manifest", action="store_true", help="不写 CSV 清单")
    ap.add_argument("--shutdown", action="store_true", help="全部成功后自动关机")
    ap.add_argument("--parallel", type=int, default=PARALLEL, help="同时下载多个文件（默认 1，最大 16）")
    ap.add_argument("--yes", action="store_true", help="跳过确认")
    args = ap.parse_args()

    if args.chat:
        CHAT = args.chat
    if args.topic:
        TOPIC = args.topic
    if args.dest:
        DEST = args.dest
    DATA_DIR = args.data_dir
    TDLIB_LIB = args.tdlib_lib.strip()
    STATE = args.state
    PHONE = args.phone
    CODE_FILE = args.code_file
    EXT_FILTER = args.ext
    MIN_SIZE = parse_size(args.min_size) if args.min_size else MIN_SIZE
    MAX_SIZE = parse_size(args.max_size) if args.max_size else MAX_SIZE
    SINCE = args.since or SINCE
    UNTIL = args.until or UNTIL
    MIN_ID = args.min_id or MIN_ID
    MAX_ID = args.max_id or MAX_ID
    IDS = args.ids or IDS
    LIMIT = args.limit or LIMIT
    FLAT = FLAT or args.flat
    SAVE_TEXT = SAVE_TEXT or args.save_text
    SHOW_IDS = SHOW_IDS or args.show_ids
    TREE_EXPORT = TREE_EXPORT and not args.no_tree
    MANIFEST_EXPORT = MANIFEST_EXPORT and not args.no_manifest
    TREE_FILE = args.tree_file or TREE_FILE
    SHUTDOWN = SHUTDOWN or args.shutdown
    PARALLEL = max(1, min(int(args.parallel or PARALLEL), 16))

    parsed_chat, link_topic = parse_chat_spec(CHAT)
    if link_topic and not TOPIC:
        TOPIC = link_topic
    if not DEST:
        die("缺少 --dest 或 TG_DEST")
    if SINCE:
        _date_bound(SINCE)
    if UNTIL:
        _date_bound(UNTIL, end=True)
    parse_ids(IDS)

    if TD_IMPORT_ERROR is not None:
        die("缺少 aiotdlib/TDLib 依赖。请先执行: python3 -m pip install -r requirements.txt\n"
            f"原始错误: {TD_IMPORT_ERROR}")
    if not API_ID or not API_HASH:
        die("缺少 API 凭据：请设置 TG_API_ID / TG_API_HASH（https://my.telegram.org）")
    if not PHONE:
        PHONE = await asyncio.to_thread(input, "手机号（含区号）: ")
        PHONE = PHONE.strip()
    if not PHONE:
        die("缺少手机号：请用 --phone 或 TG_PHONE")

    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(STATE)) or ".", exist_ok=True)
    s = ClientSettings(
        api_id=API_ID, api_hash=API_HASH, phone_number=PHONE, password=PASSWORD,
        files_directory=DATA_DIR, tdlib_verbosity=0, proxy_settings=build_proxy(),
        library_path=TDLIB_LIB or None)
    log(f"TDLib 二进制: {TDLIB_LIB or 'aiotdlib 自带'}")
    c = TDClient(s)
    log("启动 TDLib ...")
    await c.start()
    me = await c.api.get_me()
    log(f"已登录: {getattr(me, 'first_name', '')} @{getattr(me, 'username', '-') or '-'} id={me.id}")
    chat_id, _ = await resolve_chat(c, CHAT)
    if TOPIC:
        log(f"话题根消息: {TOPIC}")
    else:
        log("范围: 整个会话")

    messages = await fetch_history(c, chat_id, TOPIC)
    log(f"枚举消息: {len(messages)} 条")
    plan, total = build_plan(messages)
    inv = render_inventory(plan, DEST, show_ids=SHOW_IDS)
    if args.tree or args.tree_file:
        if args.tree:
            print(inv)
        if args.tree_file:
            dump_text(inv, args.tree_file)
        hard_exit(0)
    if not plan:
        log("没有符合条件的文件（检查 --ext/--min-size/--since/--topic）")
        hard_exit(0)

    os.makedirs(DEST, exist_ok=True)
    tree_path = TREE_FILE or os.path.join(DEST, "目录树.md")
    if TREE_EXPORT:
        dump_text(inv, tree_path)
    if MANIFEST_EXPORT:
        dump_text(render_manifest(plan), os.path.join(DEST, "清单.csv"))
    log(f"待下载: {len(plan)} 个文件 / {human(total)}")
    if not args.tree and not args.tree_file:
        print(inv[:6000], flush=True)
    if args.dry_run:
        log("--dry-run：仅列出，不下载")
        hard_exit(0)
    if not args.yes:
        ans = await asyncio.to_thread(input, f"确认下载到 {os.path.abspath(DEST)} ? 输入 yes 继续: ")
        if ans.strip().lower() not in ("yes", "y", "是"):
            log("已取消")
            hard_exit(0)

    done = load_state(STATE)
    state_f = open(STATE, "a", encoding="utf-8")
    prog = ParallelProgress(len(plan), total, PARALLEL) if PARALLEL > 1 else Progress(len(plan), total)
    t0 = time.time()
    try:
        downloaded, skipped, failed = await download_all(c, plan, DEST, prog, done, state_f,
                                                         parallel=PARALLEL)
    finally:
        prog.close()
        state_f.close()
    log(f"完成：新下载 {downloaded}，跳过 {skipped}，失败 {len(failed)}，"
        f"耗时 {(time.time() - t0) / 60:.1f} 分钟")
    if failed:
        for rel, err in failed:
            log(f"  - {rel}: {err}")
        log("有失败项，跳过自动关机")
        hard_exit(2)
    if SHUTDOWN:
        log(f"全部成功，{SHUTDOWN_DELAY} 秒后自动关机（Ctrl+C 可取消）")
        await asyncio.sleep(SHUTDOWN_DELAY)
        poweroff()
    hard_exit(0)


if __name__ == "__main__":
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        print("已中断", file=sys.stderr)
