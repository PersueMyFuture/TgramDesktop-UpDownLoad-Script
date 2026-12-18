#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TDLib uploader for Telegram forum topics.

Why TDLib: the high-level aiotdlib send_document hardcodes message_thread_id=0,
so it cannot post to a forum topic. This script uses the raw sendMessage
request and computes the TDLib thread id from the topic root message id:

    TDLib message_thread_id = topic_root_message_id << 20

Example: topic root 12345 -> 12345 * 1048576 = 12944670720.

The tool keeps the same state format as uploader/tg_upload.py, so an upload
started with Telethon can be resumed with this script (same state file).
"""
import argparse
import asyncio
from collections import deque
import getpass
import hashlib
import json
import math
import os
import random
import re
import shutil
import sys
import tempfile
import time

APP_DIR = os.path.dirname(os.path.abspath(__file__))

from shutdown_guard import countdown_shutdown

try:
    from aiotdlib import Client, ClientSettings, ClientProxySettings, ClientProxyType
    from aiotdlib.api import InputMessageDocument, InputMessageText, MessageSendOptions
    from aiotdlib.utils import make_input_file
    TD_IMPORT_ERROR = None
except Exception as _exc:  # dependency is optional until an upload is attempted
    Client = None
    ClientSettings = None
    ClientProxySettings = None
    ClientProxyType = None
    InputMessageDocument = None
    InputMessageText = None
    MessageSendOptions = None
    make_input_file = None
    TD_IMPORT_ERROR = _exc

def env_int(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default

SRC = os.environ.get("TG_SRC", "")
CHAT = os.environ.get("TG_CHAT", "")
TOPIC = env_int("TG_TOPIC", 0)
STATE = os.environ.get("TG_STATE", os.path.join(APP_DIR, "upload_state.jsonl"))
PART_DIR = os.environ.get("TG_PART_DIR", os.path.join(APP_DIR, "parts"))
LIMIT = env_int("TG_LIMIT", 1900 * 1024 * 1024)
DATA_DIR = os.environ.get("TG_TDLIB_DATA", os.path.join(APP_DIR, "tdlib_data"))
TDLIB_LIB = os.environ.get("TG_TDLIB_LIB", "")
CODE_FILE = os.environ.get("TG_CODE_FILE", "")
PASSWORD = os.environ.get("TG_2FA", "")
PHONE = os.environ.get("TG_PHONE", "")
API_ID = env_int("TG_API_ID", 0)
API_HASH = os.environ.get("TG_API_HASH", "")
RETRY = env_int("TG_RETRY", 5)
RETRY_WAIT = env_int("TG_RETRY_WAIT", 10)
SKIP_HIDDEN = os.environ.get("TG_SKIP_HIDDEN", "1") != "0"
THREAD_ID = 0
SHUTDOWN = False
SHUTDOWN_DELAY = env_int("TG_SHUTDOWN_DELAY", 60)
MAX_FILES = 0
DRY = False
PIN = os.environ.get("TG_PIN_MARKERS", "1") != "0"
PARALLEL = env_int("TG_PARALLEL", 1)
RATE_RETRY = env_int("TG_RATE_RETRY", 20)
RATE_MARGIN = env_int("TG_RATE_MARGIN", 3)

# Shared flood-wait deadline across all concurrent upload workers.
RATE_UNTIL = 0.0

def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)

def human(n):
    n = int(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return (f"{n:.1f}{unit}" if unit != "B" else f"{n}B")
        n /= 1024

def fmt_eta(sec):
    sec = int(max(0, sec))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m{sec % 60:02d}s"
    return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"

def scan(src):
    if os.path.isfile(src):
        d = os.path.dirname(os.path.abspath(src))
        name = os.path.basename(src)
        return [("", d, [name])], 1, os.path.getsize(src)
    groups = []
    total = 0
    for dirpath, dirnames, filenames in os.walk(src):
        if SKIP_HIDDEN:
            dirnames[:] = [x for x in dirnames if not x.startswith(".")]
        dirnames[:] = sorted(dirnames)
        files = sorted(
            f for f in filenames
            if os.path.isfile(os.path.join(dirpath, f))
            and not (SKIP_HIDDEN and f.startswith("."))
        )
        if not files:
            continue
        rel = os.path.relpath(dirpath, src)
        if rel == ".":
            rel = ""
        groups.append((rel, dirpath, files))
        total += len(files)
    total_bytes = sum(
        os.path.getsize(os.path.join(d, f))
        for _, d, fs in groups for f in fs
    )
    return groups, total, total_bytes

def load_state(path):
    done = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                    done[d["key"]] = d
                except Exception:
                    pass
    return done

def save_state(f, **kw):
    f.write(json.dumps(kw, ensure_ascii=False) + "\n")
    f.flush()
    try:
        os.fsync(f.fileno())
    except Exception:
        pass

def split_one(path, relpath, idx, size):
    os.makedirs(PART_DIR, exist_ok=True)
    base = os.path.basename(path)
    part_name = f"{base}.part{idx + 1:03d}"
    digest = hashlib.sha1(relpath.encode("utf-8")).hexdigest()[:10]
    tmp_dir = tempfile.mkdtemp(prefix=f"{idx:03d}_{digest}_", dir=PART_DIR)
    tmp = os.path.join(tmp_dir, part_name)
    off = idx * LIMIT
    left = min(LIMIT, size - off)
    if left <= 0:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise ValueError("bad part offset")
    try:
        with open(path, "rb") as src, open(tmp, "wb") as dst:
            src.seek(off)
            while left:
                buf = src.read(min(1024 * 1024, left))
                if not buf:
                    break
                dst.write(buf)
                left -= len(buf)
        if os.path.getsize(tmp) != min(LIMIT, size - off):
            raise IOError("part size mismatch")
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    return tmp, part_name


def cleanup_part(tmp):
    try:
        os.remove(tmp)
    except OSError:
        pass
    shutil.rmtree(os.path.dirname(tmp), ignore_errors=True)

def render_tree(src, groups, total_files, total_bytes):
    lines = [
        f"# 目录树: {os.path.basename(os.path.abspath(src))}",
        "",
        f"- 文件: {total_files}",
        f"- 体积: {human(total_bytes)} ({total_bytes} 字节)",
        "",
    ]
    for rel, _d, files in groups:
        lines.append(f"## {rel or '.'}")
        for f in files:
            p = os.path.join(_d, f)
            size = os.path.getsize(p)
            extra = ""
            if size > LIMIT:
                extra = f"（将分卷 {math.ceil(size / LIMIT)} 份）"
            lines.append(f"- {f} — {human(size)}{extra}")
        lines.append("")
    return "\n".join(lines)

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
            return await asyncio.to_thread(getpass.getpass, "2FA 密码: ")
else:
    TDClient = None

def send_options():
    return MessageSendOptions(paid_message_star_count=0, sending_id=0)

async def send_text(c, chat_id, text):
    content = InputMessageText(text=await c.parse_text(text), clear_draft=True)
    return await c.api.send_message(
        chat_id=chat_id,
        message_thread_id=THREAD_ID,
        reply_to=None,
        options=send_options(),
        reply_markup=None,
        input_message_content=content,
        request_timeout=600,
    )

async def send_doc(c, chat_id, path):
    content = InputMessageDocument(
        document=make_input_file(path),
        caption=await c.parse_text(""),
        disable_content_type_detection=True,
    )
    return await c.api.send_message(
        chat_id=chat_id,
        message_thread_id=THREAD_ID,
        reply_to=None,
        options=send_options(),
        reply_markup=None,
        input_message_content=content,
        request_timeout=7200,
    )

async def pin_marker(c, chat_id, message, label):
    if not PIN:
        return
    try:
        await c.api.pin_chat_message(
            chat_id=chat_id, message_id=message.id,
            disable_notification=True, only_for_self=False,
        )
        log(f"已置顶目录标记: {label}")
    except Exception as e:
        log(f"置顶失败({type(e).__name__}: {str(e)[:120]})，继续上传")

def parse_retry_after(exc):
    m = re.search(r"retry after\s+(\d+)", str(exc), re.I)
    return int(m.group(1)) if m else None


async def wait_rate_gate():
    """Wait until the shared Telegram flood-wait deadline has passed."""
    while True:
        delay = RATE_UNTIL - time.monotonic()
        if delay <= 0:
            return
        await asyncio.sleep(min(delay, 30))


async def retry_send(label, fn):
    """Retry a send, honoring Telegram's flood-wait (retry after N). """
    global RATE_UNTIL
    attempt = 0
    rate_attempt = 0
    while attempt < RETRY:
        await wait_rate_gate()
        try:
            return await fn()
        except Exception as e:
            retry_after = parse_retry_after(e)
            if retry_after is not None:
                rate_attempt += 1
                if rate_attempt > RATE_RETRY:
                    log(f"{label} 限流重试已达上限 {RATE_RETRY}")
                    raise
                wait_s = retry_after + RATE_MARGIN + random.uniform(0.5, 1.5)
                RATE_UNTIL = max(RATE_UNTIL, time.monotonic() + wait_s)
                log(f"{label} 触发限流(retry after {retry_after}s)，等待 {wait_s:.1f}s 后重试（限流 {rate_attempt}/{RATE_RETRY}）")
                continue
            attempt += 1
            wait_s = RETRY_WAIT * attempt
            log(f"{label} 失败({type(e).__name__}: {str(e)[:160]})，{wait_s}s 后重试 {attempt}/{RETRY}")
            if attempt >= RETRY:
                raise
            await asyncio.sleep(wait_s)
    raise RuntimeError(f"{label} 重试次数用尽")

def parse_chat_spec(spec):
    spec = (spec or "").strip()
    if not spec:
        raise SystemExit("缺少 --chat 或 TG_CHAT")
    m = re.match(r"^(?:https?://)?t\.me/c/(\d+)(?:/.*)?$", spec)
    if m:
        return int("-100" + m.group(1))
    if spec.lower() in ("me", "self", "saved"):
        return "me"
    m = re.match(r"^(?:https?://)?t\.me/([A-Za-z0-9_]{3,})(?:/.*)?$", spec)
    if m:
        return "@" + m.group(1)
    if spec.startswith("@"):
        return spec
    try:
        return int(spec)
    except ValueError:
        raise SystemExit(f"无法识别的会话: {spec}（支持数字 id、@username、t.me/...）")

async def resolve_chat(c, spec):
    parsed = parse_chat_spec(spec)
    log(f"解析目标会话: {spec!r} -> {parsed!r}")
    last = None
    for attempt in range(4):
        try:
            if parsed == "me":
                me = await c.api.get_me()
                chat = await c.get_chat(me.id, force_update=True)
            elif isinstance(parsed, str) and parsed.startswith("@"):
                chat = await c.api.search_public_chat(username=parsed[1:])
            else:
                chat = await c.api.get_chat(parsed)
            log(f"目标会话: {chat.id} {getattr(chat, 'title', '')}")
            return chat.id
        except Exception as e:
            last = e
            msg = str(e)
            if "Chat not found" not in msg or attempt == 3:
                raise
            log(f"会话尚未同步（{msg[:80]}），{3}s 后重试 {attempt + 1}/4")
            await asyncio.sleep(3)
    raise last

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
        host=host,
        port=port,
        type=ClientProxyType.MTPROTO,
        secret=secret,
    )

class UploadStats:
    def __init__(self, total_files, total_bytes, remaining, done, state_f):
        self.total_files = total_files
        self.total_bytes = total_bytes
        self.remaining = remaining
        self.done = done
        self.state_f = state_f
        self.new_files = 0
        self.new_bytes = 0
        self.t0 = time.time()
        self.recent = deque(maxlen=20)  # (start_ts, end_ts, size)
        self.active = 0
        self.started = 0
        self.max_reached = False
        self.stop_event = asyncio.Event()

    def start(self, relpath, size):
        self.started += 1
        self.active += 1
        log(f"[开始 {self.started}/{self.total_files}] {relpath} ({human(size)}) | 并发 {self.active}")
        return time.time()

    def finish(self, relpath, size, start_ts):
        file_dt = max(0.001, time.time() - start_ts)
        file_speed = size / file_dt
        self.active = max(0, self.active - 1)
        self.new_files += 1
        self.new_bytes += size
        self.remaining = max(0, self.remaining - size)
        # 秒传文件不代表真实网络速度，不纳入近期窗口
        if file_dt >= 0.5:
            self.recent.append((start_ts, time.time(), size))
        events = list(self.recent)
        if len(events) > 1:
            span = max(e for _, e, _ in events) - min(s for s, _, _ in events)
            recent_speed = sum(sz for _, _, sz in events) / max(0.001, span)
        elif events:
            recent_speed = file_speed
        else:
            recent_speed = file_speed if file_dt >= 0.5 else (self.new_bytes / max(0.001, time.time() - self.t0))
        avg_speed = self.new_bytes / max(0.001, time.time() - self.t0)
        eta = self.remaining / recent_speed if recent_speed > 0 else 0
        file_speed_text = "秒传" if file_dt < 0.5 else f"{human(file_speed)}/s"
        log(f"  ✔ 已传 {self.new_files} 个新文件 | 单文件 {file_speed_text} ({human(size)} / {file_dt:.1f}s) | 本轮总平均 {human(avg_speed)}/s | 剩余 {human(self.remaining)} | ETA {fmt_eta(eta)}（按近期 {human(recent_speed)}/s） | 并发 {self.active}")
        if MAX_FILES and self.new_files >= MAX_FILES and not self.max_reached:
            self.max_reached = True
            self.stop_event.set()
            log(f"达到 --max-files={MAX_FILES}，停止")

async def upload_file(c, chat_id, rel, directory, filename, stats):
    relpath = os.path.join(rel, filename) if rel else filename
    fkey = "file:" + relpath
    if fkey in stats.done or stats.stop_event.is_set():
        return
    path = os.path.join(directory, filename)
    size = os.path.getsize(path)
    total_parts = math.ceil(size / LIMIT) if size > LIMIT else 1
    missing = []
    if size > LIMIT:
        missing = [i for i in range(total_parts) if f"part:{relpath}:{i + 1}" not in stats.done]
        if not missing:
            save_state(stats.state_f, key=fkey, kind="file", path=relpath, size=size, parts=total_parts, ts=time.time())
            stats.done[fkey] = True
            return
    start_ts = stats.start(relpath, size)
    try:
        if size > LIMIT:
            for i in missing:
                pkey = f"part:{relpath}:{i + 1}"
                tmp, part_name = await asyncio.to_thread(split_one, path, relpath, i, size)
                try:
                    log(f"  分卷 {i + 1}/{total_parts}: {relpath} -> {part_name} ({human(os.path.getsize(tmp))})")
                    m = await retry_send(f"分卷 {part_name}", lambda tmp=tmp: send_doc(c, chat_id, tmp))
                    save_state(
                        stats.state_f, key=pkey, kind="part", path=relpath,
                        name=part_name, size=os.path.getsize(tmp),
                        id=getattr(m, "id", None), ts=time.time(),
                    )
                    stats.done[pkey] = True
                finally:
                    cleanup_part(tmp)
            save_state(stats.state_f, key=fkey, kind="file", path=relpath, size=size, parts=total_parts, ts=time.time())
            stats.done[fkey] = True
        else:
            m = await retry_send(f"文件 {relpath}", lambda path=path: send_doc(c, chat_id, path))
            save_state(stats.state_f, key=fkey, kind="file", path=relpath, size=size, id=getattr(m, "id", None), ts=time.time())
            stats.done[fkey] = True
    except BaseException:
        stats.active = max(0, stats.active - 1)
        log(f"  ✘ 失败: {relpath}")
        raise
    stats.finish(relpath, size, start_ts)

async def upload(c, chat_id, groups, total_files, total_bytes, done, state_f):
    remaining = 0
    for rr, _dd, ffs in groups:
        for ff in ffs:
            rp = os.path.join(rr, ff) if rr else ff
            if ("file:" + rp) not in done:
                remaining += os.path.getsize(os.path.join(_dd, ff))
    stats = UploadStats(total_files, total_bytes, remaining, done, state_f)
    parallel = max(1, min(PARALLEL, 16))
    log(f"待扫描文件: {total_files} 个, {human(total_bytes)}；状态已有 {len(done)} 条记录")
    log(f"同一目录内并发 {parallel} 个文件；目录之间串行")
    sem = asyncio.Semaphore(parallel)

    async def guarded(rel, directory, filename):
        async with sem:
            return await upload_file(c, chat_id, rel, directory, filename, stats)

    for rel, d, files in groups:
        if stats.stop_event.is_set():
            break
        dir_key = "dir:" + (rel or ".")
        if dir_key not in done:
            text = "📁 " + (rel or ".")
            m = await retry_send(f"目录标记 {text}", lambda text=text: send_text(c, chat_id, text))
            save_state(state_f, key=dir_key, kind="text", text=text, id=getattr(m, "id", None), ts=time.time())
            done[dir_key] = True
            log(f"目录标记: {text}")
            await pin_marker(c, chat_id, m, text)
        tasks = [asyncio.create_task(guarded(rel, d, f)) for f in files]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        if stats.max_reached:
            break
    return stats.new_files, not stats.max_reached

async def main():
    global SRC, CHAT, TOPIC, STATE, PART_DIR, LIMIT, DATA_DIR, TDLIB_LIB, CODE_FILE, PASSWORD, PHONE
    global API_ID, API_HASH, RETRY, RETRY_WAIT, SKIP_HIDDEN, THREAD_ID, SHUTDOWN, SHUTDOWN_DELAY, MAX_FILES, DRY, PIN, PARALLEL
    ap = argparse.ArgumentParser(description="Telegram TDLib 批量上传器（支持论坛话题）")
    ap.add_argument("--src", default=SRC, help="源目录或单个文件")
    ap.add_argument("--chat", default=CHAT, help="目标会话：数字 id、@username、t.me/... 或 me")
    ap.add_argument("--topic", type=int, default=TOPIC, help="论坛话题根消息 id；留空=主区")
    ap.add_argument("--thread-id", type=int, default=0, help="直接指定 TDLib message_thread_id（高级）")
    ap.add_argument("--state", default=STATE, help="断点续传状态文件")
    ap.add_argument("--part-dir", default=PART_DIR, help="分卷临时目录")
    ap.add_argument("--data-dir", default=DATA_DIR, help="TDLib 数据库目录")
    ap.add_argument("--tdlib-lib", default=TDLIB_LIB, help="libtdjson 路径；留空=aiotdlib 自带")
    ap.add_argument("--limit", type=int, default=LIMIT, help="单文件上限字节，默认 1.9GiB")
    ap.add_argument("--phone", default=PHONE, help="首次登录手机号（含区号）")
    ap.add_argument("--code-file", default=CODE_FILE, help="从文件读取登录验证码，适合无人值守")
    ap.add_argument("--tree", action="store_true", help="只打印目录树，不登录")
    ap.add_argument("--tree-file", default="", help="把目录树写入 .md 文件")
    ap.add_argument("--dry-run", action="store_true", help="只扫描并打印，不登录")
    ap.add_argument("--max-files", type=int, default=0, help="本次最多上传多少个新文件")
    ap.add_argument("--parallel", type=int, default=PARALLEL, help="同一目录内并发上传文件数（1-16，默认 1；目录之间串行）")
    ap.add_argument("--yes", action="store_true", help="跳过确认")
    ap.add_argument("--shutdown", action="store_true", help="全部完成后自动关机")
    ap.add_argument("--shutdown-delay", type=int, default=SHUTDOWN_DELAY,
                    help="关机倒计时秒数（默认 60；窗口内可取消）")
    ap.add_argument("--no-pin", action="store_true", help="不置顶目录标记")
    args = ap.parse_args()

    SRC = args.src
    CHAT = args.chat
    TOPIC = args.topic
    STATE = args.state
    PART_DIR = args.part_dir
    DATA_DIR = args.data_dir
    TDLIB_LIB = args.tdlib_lib.strip()
    LIMIT = args.limit
    if LIMIT <= 0:
        raise SystemExit("--limit 必须大于 0")
    PHONE = args.phone
    CODE_FILE = args.code_file
    MAX_FILES = args.max_files
    PARALLEL = max(1, min(args.parallel, 16))
    SHUTDOWN = args.shutdown
    SHUTDOWN_DELAY = max(0, int(args.shutdown_delay))
    DRY = args.dry_run
    PIN = (not args.no_pin) and os.environ.get("TG_PIN_MARKERS", "1") != "0"
    THREAD_ID = args.thread_id if args.thread_id else (TOPIC << 20 if TOPIC else 0)

    if not SRC:
        raise SystemExit("缺少 --src 或 TG_SRC")
    if not os.path.exists(SRC):
        raise SystemExit(f"源路径不存在: {SRC}")

    groups, total_files, total_bytes = scan(SRC)
    tree_text = render_tree(SRC, groups, total_files, total_bytes)
    if args.tree or args.tree_file:
        if args.tree:
            print(tree_text)
        if args.tree_file:
            out = args.tree_file
            os.makedirs(os.path.dirname(os.path.abspath(out)) or ".", exist_ok=True)
            with open(out, "w", encoding="utf-8") as fh:
                fh.write(tree_text)
            log(f"目录树已写入: {out}")
        if not args.dry_run:
            return

    done = load_state(STATE)
    pending = 0
    pending_bytes = 0
    for rel, d, files in groups:
        for f in files:
            rp = os.path.join(rel, f) if rel else f
            if ("file:" + rp) not in done:
                pending += 1
                pending_bytes += os.path.getsize(os.path.join(d, f))
    log(f"源: {SRC}")
    log(f"目录 {len(groups)} 个，文件 {total_files} 个，{human(total_bytes)} ({total_bytes} 字节)")
    log(f"状态记录 {len(done)} 条；待传 {pending} 个文件，{human(pending_bytes)}")
    log(f"目标 {CHAT or '(未设置)'} topic {TOPIC or '(主区)'}，TDLib thread_id {THREAD_ID}")
    log(f"TDLib 数据: {DATA_DIR} | 分卷上限 {human(LIMIT)} | 同目录并发 {PARALLEL}")
    log(f"TDLib 二进制: {TDLIB_LIB or 'aiotdlib 自带'}")

    if DRY:
        print("DRY RUN，不发送")
        return

    if TD_IMPORT_ERROR is not None:
        raise SystemExit(
            "缺少 aiotdlib/TDLib 依赖。请先执行: python3 -m pip install -r requirements.txt\n"
            f"原始错误: {TD_IMPORT_ERROR}"
        )

    if not API_ID or not API_HASH:
        raise SystemExit("缺少 API 凭据：请设置 TG_API_ID 和 TG_API_HASH（https://my.telegram.org）")
    if not PHONE:
        PHONE = await asyncio.to_thread(input, "手机号（含区号，如 +8613800138000）: ")
        PHONE = PHONE.strip()
    if not PHONE:
        raise SystemExit("缺少手机号：请设置 TG_PHONE 或用 --phone")
    if not CHAT:
        raise SystemExit("缺少目标会话：请用 --chat 或 TG_CHAT")

    if not args.yes:
        print(tree_text[:4000])
        ans = await asyncio.to_thread(input, "确认上传以上目录? 输入 yes 继续: ")
        if ans.strip().lower() not in ("yes", "y"):
            log("已取消")
            return

    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(PART_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(STATE)) or ".", exist_ok=True)

    s = ClientSettings(
        api_id=API_ID,
        api_hash=API_HASH,
        phone_number=PHONE,
        password=PASSWORD,
        files_directory=DATA_DIR,
        tdlib_verbosity=0,
        proxy_settings=build_proxy(),
        library_path=TDLIB_LIB or None,
    )
    c = TDClient(s)
    log("启动 TDLib ...")
    await c.start()
    me = await c.api.get_me()
    log(f"已登录，MY_ID={me.id}")
    chat_id = await resolve_chat(c, CHAT)
    state_f = open(STATE, "a", encoding="utf-8")
    complete = False
    try:
        new, complete = await upload(c, chat_id, groups, total_files, total_bytes, done, state_f)
        log(f"本轮完成，新上传 {new} 个文件")
    finally:
        state_f.close()
        try:
            await c.stop()
        except BaseException as e:
            log(f"TDLib stop: {type(e).__name__}: {str(e)[:80]}")
    if SHUTDOWN and complete:
        log(f"全部完成，弹出关机倒计时（{SHUTDOWN_DELAY} 秒，可取消）")
        done_shutdown = await asyncio.to_thread(
            countdown_shutdown,
            SHUTDOWN_DELAY,
            title="上传完成",
            text=f"全部文件已上传完成（{SHUTDOWN_DELAY} 秒后关机）",
            poweroff_command=os.environ.get("TG_SHUTDOWN_CMD", "systemctl poweroff"),
        )
        if done_shutdown:
            log("已执行关机")
        else:
            log("已取消自动关机，机器保持开机")

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("已中断", file=sys.stderr)
