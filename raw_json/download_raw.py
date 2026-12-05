#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Raw-JSON TDLib batch downloader.

No aiotdlib, no generated td_api types: all requests are JSON dicts sent
through libtdjson.so.  The tool walks chat/topic history, rebuilds the
directory tree from the uploader's "📁 relative/path" messages, downloads
documents, reassembles ".partNNN" files, and resumes from a JSONL state file.

Examples:
  python3 download_raw.py --chat me --dest /tmp/out --tree
  python3 download_raw.py --chat -1001234567890 --topic 42 \
      --dest /data/download --parallel 4 --limit 20
"""
import argparse
import asyncio
import csv
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime, timezone

APP_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, APP_DIR)
from raw_td import RawTDClient, TDError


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
DB_KEY = os.environ.get("TG_DB_KEY", "")
API_ID = env_int("TG_API_ID", 0)
API_HASH = os.environ.get("TG_API_HASH", "")
PHONE = os.environ.get("TG_PHONE", "")
PASSWORD = os.environ.get("TG_2FA", "")
CODE_FILE = os.environ.get("TG_CODE_FILE", "")
PROXY = os.environ.get("TG_PROXY", "")
STATE = os.environ.get("TG_STATE", os.path.join(APP_DIR, "download_state_raw.jsonl"))
LOG = os.environ.get("TG_TDLIB_LOG", os.path.join(APP_DIR, "tdlib_download_raw.log"))
LIMIT = env_int("TG_LIMIT", 0)
PARALLEL = env_int("TG_PARALLEL", 1)
MAX_MESSAGES = env_int("TG_MAX_MESSAGES", 0)
EXT_FILTER = os.environ.get("TG_EXT", "")
MIN_SIZE = env_int("TG_MIN_SIZE", 0)
MAX_SIZE = env_int("TG_MAX_SIZE", 0)
SINCE = os.environ.get("TG_SINCE", "")
UNTIL = os.environ.get("TG_UNTIL", "")
MIN_ID = env_int("TG_MIN_ID", 0)
MAX_ID = env_int("TG_MAX_ID", 0)
IDS = os.environ.get("TG_IDS", "")
FLAT = env_bool("TG_FLAT", False)
SHUTDOWN = env_bool("TG_SHUTDOWN", False)
SHUTDOWN_DELAY = env_int("TG_SHUTDOWN_DELAY", 30)
SHUTDOWN_CMD = os.environ.get("TG_SHUTDOWN_CMD", "systemctl poweroff")
DIR_MARKER = "📁"
PART_RE = re.compile(r"^(?P<base>.+)\.part(?P<num>\d{1,6})$", re.IGNORECASE)
LOCAL_TZ = datetime.now().astimezone().tzinfo or timezone.utc
ACTIVE_PROG = None


def log(msg):
    p = ACTIVE_PROG
    if p is not None:
        p.clear()
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def die(msg, code=1):
    print(f"错误: {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


def hard_exit(code=0):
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
            if hi - lo > 2_000_000:
                die(f"消息 id 区间过大：{part}")
            out.update(range(lo, hi + 1))
        else:
            try:
                out.add(int(part))
            except ValueError:
                die(f"消息 id 不对：{part}")
    return out or None


def server_msg_id(mid):
    """TDLib forum-topic message id -> Telegram link message id."""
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


def resolve_tdlib_paths(root):
    db = os.path.join(root, "database")
    files = os.path.join(root, "files")
    if os.path.isdir(db):
        return db, files
    for dirpath, _dirnames, filenames in os.walk(root):
        if os.path.basename(dirpath) == "database" and "db.sqlite" in filenames:
            return dirpath, os.path.join(os.path.dirname(dirpath), "files")
    return db, files


def add_proxy(raw, spec):
    if not spec:
        return
    parts = spec.split(":")
    if len(parts) < 3:
        die("--proxy 格式应为 host:port:secret[:sni]")
    host, port_s, secret = parts[0], parts[1], parts[2]
    sni = parts[3] if len(parts) > 3 else ""
    try:
        port = int(port_s)
    except ValueError:
        die(f"代理端口无效: {port_s}")
    if sni and not secret.startswith("ee"):
        secret = "ee" + secret + sni.encode("utf-8").hex()
    raw.add_proxy(host, port, secret)
    log(f"已启用 MTProxy: {host}:{port}")


def text_of_content(content):
    if not content:
        return ""
    if content.get("@type") != "messageText":
        return ""
    return str((content.get("text") or {}).get("text") or "")


def _file_info(file_obj):
    if not isinstance(file_obj, dict):
        return None
    file_id = file_obj.get("id")
    if file_id is None:
        return None
    try:
        size = int(file_obj.get("size") or file_obj.get("expected_size") or 0)
    except (TypeError, ValueError):
        size = 0
    return {"file_id": int(file_id), "size": size}


def content_info(content, msg_id):
    """Return {'file_id','name','size','mime'} for a media message, else None."""
    if not content:
        return None
    kind = content.get("@type")
    if kind == "messageDocument":
        d = content.get("document") or {}
        f = _file_info(d.get("document"))
        if not f:
            return None
        name = d.get("file_name") or f"document_{f['file_id']}.bin"
        return {"file_id": f["file_id"], "name": str(name),
                "size": f["size"], "mime": d.get("mime_type") or ""}
    if kind == "messagePhoto":
        sizes = (content.get("photo") or {}).get("sizes") or []
        best = None
        best_area = -1
        for s in sizes:
            f = _file_info((s or {}).get("photo"))
            if not f:
                continue
            area = int((s or {}).get("width") or 0) * int((s or {}).get("height") or 0)
            if area > best_area or (area == best_area and f["size"] > (best or {}).get("size", 0)):
                best, best_area = f, area
        if not best:
            return None
        return {"file_id": best["file_id"], "name": f"photo_{msg_id}.jpg",
                "size": best["size"], "mime": "image/jpeg"}
    if kind in ("messageVideo", "messageAnimation", "messageAudio"):
        key = {"messageVideo": "video", "messageAnimation": "animation",
               "messageAudio": "audio"}[kind]
        obj = content.get(key) or {}
        f = _file_info(obj.get(key))
        if not f:
            return None
        fallback = {"messageVideo": f"video_{f['file_id']}.mp4",
                    "messageAnimation": f"animation_{f['file_id']}.mp4",
                    "messageAudio": f"audio_{f['file_id']}.mp3"}[kind]
        return {"file_id": f["file_id"], "name": str(obj.get("file_name") or fallback),
                "size": f["size"], "mime": obj.get("mime_type") or ""}
    return None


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


class ParallelProgress:
    """Aggregate bar for N concurrent files."""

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


class ItemProgress:
    """Map one item's cumulative bytes into Progress/ParallelProgress."""

    def __init__(self, parent, key, total, parallel=False):
        self.parent = parent
        self.key = key
        self.total = max(0, total or 0)
        self.parallel = parallel
        self.base = 0

    def set_base(self, base):
        self.base = max(0, base or 0)

    def update(self, cur, total=None):
        if total:
            self.total = max(self.total, int(total))
        cur = max(0, int(cur or 0))
        if self.parallel:
            self.parent.update(self.key, self.base + cur, self.total)
        else:
            self.parent.update(self.base + cur, self.total)


def fetch_history(raw, chat_id, topic, max_messages=0):
    out = []
    seen = set()
    from_id = 0
    while True:
        try:
            res = raw.get_chat_history(chat_id, topic_id=topic,
                                       from_message_id=from_id, limit=100)
        except TDError as e:
            die(f"读取历史失败: {e}")
        batch = []
        for m in (res.get("messages") or []):
            mid = m.get("id")
            if mid is None or mid in seen:
                continue
            seen.add(mid)
            batch.append(m)
        if not batch:
            break
        out.extend(batch)
        oldest = min(int(m["id"]) for m in batch)
        if from_id and oldest >= from_id:
            break
        from_id = oldest
        if max_messages and len(out) >= max_messages:
            out = out[:max_messages]
            break
        if len(out) % 1000 < 100:
            log(f"已枚举 {len(out)} 条消息...")
    out.sort(key=lambda m: int(m.get("id") or 0))
    return out


def _id_filter_values():
    raw_ids = parse_ids(IDS)
    if raw_ids is None:
        return None
    if TOPIC:
        # A user normally supplies Telegram link ids (topic << 20 encoding
        # exists only inside TDLib).  Small values are treated as link ids;
        # large values are accepted as already-encoded TDLib ids.
        return {int(x) << 20 if int(x) < 10_000_000 else int(x) for x in raw_ids}
    return {int(x) for x in raw_ids}


def build_plan(messages):
    cur = ""
    items = []
    groups = {}
    since_ts = _date_bound(SINCE).timestamp() if SINCE else 0
    until_ts = _date_bound(UNTIL, end=True).timestamp() if UNTIL else 0
    id_set = _id_filter_values()
    id_min = (MIN_ID << 20 if (TOPIC and MIN_ID and MIN_ID < 10_000_000) else MIN_ID)
    id_max = (MAX_ID << 20 if (TOPIC and MAX_ID and MAX_ID < 10_000_000) else MAX_ID)
    ext_set = {e.strip().lower().lstrip(".") for e in EXT_FILTER.split(",") if e.strip()}

    for msg in messages:
        mid = int(msg.get("id") or 0)
        if id_max and mid > id_max:
            break
        content = msg.get("content") or {}
        text = text_of_content(content)
        mp = marker_path(text)
        if mp is not None:
            cur = "" if FLAT else mp
            continue
        if id_set is not None and mid not in id_set:
            continue
        if id_min and mid < id_min:
            continue
        if id_max and mid > id_max:
            continue
        date = int(msg.get("date") or 0)
        if since_ts and date < since_ts:
            continue
        if until_ts and date > until_ts:
            continue
        info = content_info(content, mid)
        if not info:
            continue
        size = int(info.get("size") or 0)
        if size <= 0:
            continue
        if MIN_SIZE and size < MIN_SIZE:
            continue
        if MAX_SIZE and size > MAX_SIZE:
            continue
        name = safe_component(info["name"], f"file_{mid}")
        if ext_set and os.path.splitext(name)[1].lower().lstrip(".") not in ext_set:
            continue
        rel = name if FLAT or not cur else os.path.join(cur, name)
        pm = PART_RE.match(name)
        if pm:
            base_name = safe_component(pm.group("base"), f"file_{mid}")
            base_rel = base_name if FLAT or not cur else os.path.join(cur, base_name)
            g = groups.get(base_rel)
            if g is None:
                g = {"rel": base_rel, "kind": "parts", "size": 0,
                     "first_id": mid, "parts": []}
                groups[base_rel] = g
            g["parts"].append({
                "pos": int(pm.group("num")),
                "name": name,
                "rel": rel,
                "file_id": info["file_id"],
                "size": size,
                "msg_id": mid,
            })
            g["size"] += size
            g["first_id"] = min(g["first_id"], mid)
        else:
            items.append({
                "rel": rel, "kind": "file", "size": size,
                "file_id": info["file_id"], "msg_id": mid,
            })

    for g in groups.values():
        g["parts"].sort(key=lambda x: x["pos"])
        positions = [p["pos"] for p in g["parts"]]
        if positions and positions != list(range(1, positions[-1] + 1)):
            log(f"⚠ 分卷序号不连续: {g['rel']} -> {positions}")
        g["file_id"] = g["parts"][0]["file_id"]
        g["msg_id"] = g["first_id"]
        items.append(g)

    items.sort(key=lambda x: int(x.get("first_id") or x.get("msg_id") or 0))
    if LIMIT:
        items = items[:LIMIT]
    total = sum(int(x.get("size") or 0) for x in items)
    return items, total


def render_inventory(items, dest, show_ids=False):
    groups = {}
    for it in items:
        groups.setdefault(os.path.dirname(it["rel"]), []).append(it)
    lines = ["# Telegram 下载清单", "",
             f"- 目标目录: {dest}",
             f"- 文件数: {len(items)}",
             f"- 总体积: {human(sum(int(x.get('size') or 0) for x in items))}", ""]
    for d in sorted(groups):
        lines += [f"## {d or '(根目录)'}", ""]
        for it in groups[d]:
            extra = f"  (id={server_msg_id(it['msg_id']) if TOPIC else it['msg_id']})" if show_ids else ""
            parts = f"  [{len(it['parts'])} 卷]" if it["kind"] == "parts" else ""
            lines.append(f"- {os.path.basename(it['rel'])}  {human(it['size'])}{parts}{extra}")
        lines.append("")
    return "\n".join(lines)


def render_manifest(items):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["相对路径", "字节", "大小", "消息id", "分卷数"])
    for it in items:
        w.writerow([it["rel"], it["size"], human(it["size"]),
                    server_msg_id(it["msg_id"]) if TOPIC else it["msg_id"],
                    len(it.get("parts") or [])])
    return buf.getvalue()


def dump_text(text, path):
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


def move_file(src, dst):
    os.makedirs(os.path.dirname(os.path.abspath(dst)) or ".", exist_ok=True)
    try:
        os.replace(src, dst)
        return
    except OSError:
        pass
    tmp = dst + ".move-tmp"
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)
    try:
        os.remove(src)
    except OSError:
        pass


def temp_key(rel):
    return hashlib.sha1(rel.encode("utf-8")).hexdigest()[:16]


async def download_part(raw, file_id, target, expected, item_prog):
    if os.path.exists(target) and (not expected or os.path.getsize(target) == expected):
        item_prog.update(expected or os.path.getsize(target))
        return
    os.makedirs(os.path.dirname(os.path.abspath(target)) or ".", exist_ok=True)
    try:
        if os.path.exists(target):
            os.remove(target)
    except OSError:
        pass

    def cb(cur, total):
        item_prog.update(cur, total or expected)

    got, _dt = await asyncio.to_thread(
        raw.download_file, file_id, target, expected, cb, 6 * 3600)
    if expected and got != expected:
        raise RuntimeError(f"分卷大小不一致: 期望 {expected}, 实得 {got}: {target}")


async def process_item(raw, idx, item, total, dest, prog, state_f, state_lock, parallel):
    rel = item["rel"]
    final = os.path.join(dest, rel)
    expected = int(item.get("size") or 0)
    skey = "file:" + rel
    if os.path.exists(final):
        try:
            if not expected or os.path.getsize(final) == expected:
                prog.skipped(rel, expected or os.path.getsize(final), key=skey)
                return "skipped", None
        except OSError:
            pass

    work = os.path.join(dest, ".raw_tdlib")
    tmp = os.path.join(work, "files", temp_key(rel) + ".bin")
    os.makedirs(os.path.dirname(tmp), exist_ok=True)
    prog.begin_file(rel, idx, total, expected, key=skey)
    t0 = time.time()
    ip = ItemProgress(prog, skey, expected, parallel=parallel)
    try:
        if item["kind"] == "file":
            ip.set_base(0)
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            got, _dt = await asyncio.to_thread(
                raw.download_file, item["file_id"], tmp, expected, ip.update, 6 * 3600)
            if expected and got != expected:
                raise RuntimeError(f"大小不一致: 期望 {expected}, 实得 {got}")
            move_file(tmp, final)
            got = os.path.getsize(final)
            if expected and got != expected:
                raise RuntimeError(f"落盘后大小不一致: 期望 {expected}, 实得 {got}")
            dt = time.time() - t0
            prog.file_done(got, dt, key=skey, name=rel)
            async with state_lock:
                save_state(state_f, key=skey, path=rel, size=got,
                           id=server_msg_id(item["msg_id"]) if TOPIC else item["msg_id"],
                           ts=time.time())
            return "downloaded", None

        # Multipart: all parts into .raw_tdlib/parts/<hash>/, then concatenate.
        parts = sorted(item.get("parts") or [], key=lambda x: x["pos"])
        part_root = os.path.join(work, "parts", temp_key(rel))
        os.makedirs(part_root, exist_ok=True)
        cum = 0
        for part in parts:
            ptarget = os.path.join(part_root, part["name"])
            ip.set_base(cum)
            await download_part(raw, part["file_id"], ptarget, int(part["size"]), ip)
            cum += int(part["size"])
            ip.set_base(cum)
            ip.update(0)
        if expected and cum != expected:
            raise RuntimeError(f"分卷合计不一致: 期望 {expected}, 实得 {cum}")
        merge_tmp = os.path.join(work, "merge", temp_key(rel) + ".bin")
        os.makedirs(os.path.dirname(merge_tmp), exist_ok=True)
        with open(merge_tmp, "wb") as out:
            for part in parts:
                src = os.path.join(part_root, part["name"])
                if not os.path.exists(src) or os.path.getsize(src) != int(part["size"]):
                    raise RuntimeError(f"分卷缺失或大小不符: {src}")
                with open(src, "rb") as fh:
                    shutil.copyfileobj(fh, out, 1024 * 1024)
        got = os.path.getsize(merge_tmp)
        if expected and got != expected:
            raise RuntimeError(f"合并后大小不一致: 期望 {expected}, 实得 {got}")
        move_file(merge_tmp, final)
        got = os.path.getsize(final)
        if expected and got != expected:
            raise RuntimeError(f"落盘后大小不一致: 期望 {expected}, 实得 {got}")
        shutil.rmtree(part_root, ignore_errors=True)
        dt = time.time() - t0
        prog.file_done(got, dt, key=skey, name=rel)
        async with state_lock:
            save_state(state_f, key=skey, path=rel, size=got,
                       id=server_msg_id(item["msg_id"]) if TOPIC else item["msg_id"],
                       ts=time.time(), parts=len(parts))
        return "downloaded", None
    except Exception as e:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        err = f"{type(e).__name__}: {e}"
        prog.fail(skey, rel, err)
        return "failed", (rel, err)


async def download_all(raw, items, dest, prog, state_f, parallel=1):
    state_lock = asyncio.Lock()
    downloaded = 0
    skipped = 0
    failed = []
    total = len(items)

    async def run_one(idx, item):
        nonlocal downloaded, skipped
        try:
            status, err = await process_item(
                raw, idx, item, total, dest, prog, state_f, state_lock, parallel > 1)
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            prog.fail("file:" + item["rel"], item["rel"], err)
            status = "failed"
        if status == "downloaded":
            downloaded += 1
        elif status == "skipped":
            skipped += 1
        elif status == "failed":
            failed.append((item["rel"], err or "unknown error"))

    if parallel > 1:
        workers = min(parallel, total)
        log(f"并发下载: {workers} 个文件")
        queue = asyncio.Queue()
        for idx, item in enumerate(items, 1):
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
        for idx, item in enumerate(items, 1):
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


def resolve_chat(raw, spec):
    parsed, link_topic = parse_chat_spec(spec)
    if parsed == "me":
        me = raw.get_me()
        chat = raw.get_chat(me["id"])
    elif isinstance(parsed, str) and parsed.startswith("@"):
        chat = raw.search_public_chat(parsed[1:])
    else:
        chat = raw.get_chat(parsed)
    log(f"目标会话: {chat.get('id')} {chat.get('title') or ''}")
    return int(chat["id"]), int(link_topic or 0)


async def amain():
    global CHAT, TOPIC, DEST, DATA_DIR, TDLIB_LIB, DB_KEY, API_ID, API_HASH
    global PHONE, PASSWORD, CODE_FILE, PROXY, STATE, LOG, LIMIT, PARALLEL, MAX_MESSAGES
    global EXT_FILTER, MIN_SIZE, MAX_SIZE, SINCE, UNTIL, MIN_ID, MAX_ID, IDS
    global FLAT, SHUTDOWN, SHUTDOWN_DELAY, SHUTDOWN_CMD

    ap = argparse.ArgumentParser(description="Raw-JSON TDLib 批量下载器（不依赖 aiotdlib）")
    ap.add_argument("--chat", default=CHAT, help="会话：数字 id、@username、t.me/... 或 me")
    ap.add_argument("--topic", type=int, default=TOPIC, help="论坛话题根消息 id；留空=主区")
    ap.add_argument("--dest", default=DEST, help="下载目录")
    ap.add_argument("--data-dir", default=DATA_DIR, help="TDLib 数据库根目录（database/ 与 files/）")
    ap.add_argument("--tdlib-lib", default=TDLIB_LIB, help="libtdjson.so 路径")
    ap.add_argument("--db-key", default=DB_KEY, help="TDLib 数据库密钥（aiotdlib 旧库为 YWlvdGRsaWI=）")
    ap.add_argument("--api-id", type=int, default=API_ID)
    ap.add_argument("--api-hash", default=API_HASH)
    ap.add_argument("--phone", default=PHONE, help="登录手机号（含区号）")
    ap.add_argument("--password", default=PASSWORD, help="2FA 密码")
    ap.add_argument("--code-file", default=CODE_FILE, help="从文件读取登录验证码")
    ap.add_argument("--proxy", default=PROXY, help="MTProxy host:port:secret[:sni]")
    ap.add_argument("--state", default=STATE, help="断点续传状态 JSONL")
    ap.add_argument("--log", default=LOG, help="TDLib 日志")
    ap.add_argument("--limit", type=int, default=LIMIT, help="本次最多下载多少个文件")
    ap.add_argument("--parallel", type=int, default=PARALLEL, help="同时下载多个文件（默认 1，最大 16）")
    ap.add_argument("--max-messages", type=int, default=MAX_MESSAGES,
                    help="最多扫描多少条消息（0=全部）")
    ap.add_argument("--ids", default=IDS, help="精确消息 id/区间，如 100-200,305")
    ap.add_argument("--min-id", type=int, default=MIN_ID)
    ap.add_argument("--max-id", type=int, default=MAX_ID)
    ap.add_argument("--since", default=SINCE, help="起始时间 YYYY-MM-DD [HH:MM[:SS]]")
    ap.add_argument("--until", default=UNTIL, help="结束时间")
    ap.add_argument("--ext", default=EXT_FILTER, help="扩展名过滤，如 jpg,mp4")
    ap.add_argument("--min-size", default="", help="最小体积，如 1M")
    ap.add_argument("--max-size", default="", help="最大体积")
    ap.add_argument("--flat", action="store_true", help="忽略 📁 标记，全部平铺")
    ap.add_argument("--tree", action="store_true", help="只打印清单，不下载")
    ap.add_argument("--tree-file", default="", help="清单写入指定 .md")
    ap.add_argument("--dry-run", action="store_true", help="只枚举并打印，不下载")
    ap.add_argument("--show-ids", action="store_true", help="清单显示消息 id")
    ap.add_argument("--no-manifest", action="store_true", help="不写 CSV 清单")
    ap.add_argument("--shutdown", action="store_true", help="全部成功后自动关机")
    ap.add_argument("--shutdown-delay", type=int, default=SHUTDOWN_DELAY)
    ap.add_argument("--yes", action="store_true", help="跳过确认")
    args = ap.parse_args()

    CHAT = args.chat or CHAT
    TOPIC = args.topic or TOPIC
    DEST = args.dest or DEST
    DATA_DIR = args.data_dir
    TDLIB_LIB = args.tdlib_lib.strip()
    DB_KEY = args.db_key
    API_ID = int(args.api_id or API_ID)
    API_HASH = args.api_hash or API_HASH
    PHONE = args.phone or PHONE
    PASSWORD = args.password or PASSWORD
    CODE_FILE = args.code_file or CODE_FILE
    PROXY = args.proxy or PROXY
    STATE = args.state
    LOG = args.log
    LIMIT = int(args.limit or LIMIT)
    PARALLEL = max(1, min(int(args.parallel or PARALLEL), 16))
    MAX_MESSAGES = int(args.max_messages or MAX_MESSAGES)
    EXT_FILTER = args.ext
    MIN_SIZE = parse_size(args.min_size) if args.min_size else MIN_SIZE
    MAX_SIZE = parse_size(args.max_size) if args.max_size else MAX_SIZE
    SINCE = args.since or SINCE
    UNTIL = args.until or UNTIL
    MIN_ID = int(args.min_id or MIN_ID)
    MAX_ID = int(args.max_id or MAX_ID)
    IDS = args.ids or IDS
    FLAT = FLAT or args.flat
    SHUTDOWN = SHUTDOWN or args.shutdown
    SHUTDOWN_DELAY = int(args.shutdown_delay or SHUTDOWN_DELAY)

    parsed_chat, link_topic = parse_chat_spec(CHAT)
    if link_topic and not TOPIC:
        TOPIC = link_topic
    if not DEST:
        if args.tree or args.tree_file:
            DEST = "."
        else:
            die("缺少 --dest 或 TG_DEST")
    if SINCE:
        _date_bound(SINCE)
    if UNTIL:
        _date_bound(UNTIL, end=True)
    parse_ids(IDS)

    if not API_ID or not API_HASH:
        die("缺少 API 凭据：请设置 TG_API_ID / TG_API_HASH（https://my.telegram.org）")
    if not TDLIB_LIB:
        die("缺少 --tdlib-lib 或 TG_TDLIB_LIB（例如 /path/libtdjson.so）")
    if not os.path.exists(TDLIB_LIB):
        die(f"libtdjson 不存在: {TDLIB_LIB}")

    db_dir, files_dir = resolve_tdlib_paths(DATA_DIR)
    os.makedirs(db_dir, exist_ok=True)
    os.makedirs(files_dir, exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(STATE)) or ".", exist_ok=True)
    log(f"TDLib: {TDLIB_LIB}")
    log(f"数据: {DATA_DIR} (db={db_dir}, files={files_dir})")

    raw = RawTDClient(TDLIB_LIB, API_ID, API_HASH, db_dir, files_dir,
                      log_path=LOG, database_encryption_key=DB_KEY)
    raw.start()
    code = None
    if CODE_FILE and os.path.exists(CODE_FILE):
        code = open(CODE_FILE, encoding="utf-8").read().strip() or None
    try:
        raw.login(PHONE or None, PASSWORD or None, code=code, timeout=180)
        log("TDLib 已登录")
        add_proxy(raw, PROXY)
        me = raw.get_me()
        log(f"账号: {me.get('first_name', '')} @{me.get('username', '-') or '-'} id={me.get('id')}")
        chat_id, _ = resolve_chat(raw, CHAT)
        if TOPIC:
            log(f"话题根消息: {TOPIC}")
        else:
            log("范围: 整个会话")

        messages = await asyncio.to_thread(fetch_history, raw, chat_id, TOPIC, MAX_MESSAGES)
        log(f"枚举消息: {len(messages)} 条")
        items, total = build_plan(messages)
        inv = render_inventory(items, DEST, show_ids=args.show_ids)
        if args.tree or args.tree_file:
            if args.tree:
                print(inv, flush=True)
            if args.tree_file:
                dump_text(inv, args.tree_file)
            return
        if not items:
            log("没有符合条件的文件（检查 --ext/--min-size/--since/--topic）")
            return

        os.makedirs(DEST, exist_ok=True)
        dump_text(inv, os.path.join(DEST, "目录树.md"))
        if not args.no_manifest:
            dump_text(render_manifest(items), os.path.join(DEST, "清单.csv"))
        log(f"待下载: {len(items)} 个文件 / {human(total)}")
        print(inv[:6000], flush=True)
        if args.dry_run:
            log("--dry-run：仅列出，不下载")
            return
        if not args.yes:
            ans = await asyncio.to_thread(input, f"确认下载到 {os.path.abspath(DEST)} ? 输入 yes 继续: ")
            if ans.strip().lower() not in ("yes", "y", "是"):
                log("已取消")
                return

        lock_path = os.path.abspath(STATE) + ".lock"
        lock_f = open(lock_path, "w", encoding="utf-8")
        try:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log(f"已有进程持有状态锁: {lock_path}，退出")
            lock_f.close()
            return
        lock_f.write(str(os.getpid()) + "\n")
        lock_f.flush()

        done = load_state(STATE)
        # A completed final file is also a valid resume signal even if the
        # state file was lost; process_item checks sizes before downloading.
        if done:
            log(f"状态文件已有 {len(done)} 条记录")
        state_f = open(STATE, "a", encoding="utf-8")
        prog = ParallelProgress(len(items), total, PARALLEL) if PARALLEL > 1 else Progress(len(items), total)
        t0 = time.time()
        try:
            downloaded, skipped, failed = await download_all(raw, items, DEST, prog, state_f, PARALLEL)
        finally:
            prog.close()
            state_f.close()
            lock_f.close()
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
    finally:
        try:
            raw.close()
        except Exception:
            pass


if __name__ == "__main__":
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        print("已中断", file=sys.stderr)
