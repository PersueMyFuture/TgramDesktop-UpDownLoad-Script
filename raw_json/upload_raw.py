#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Raw-JSON TDLib batch uploader.

Same business layer as tdlib_uploader (scan -> directory markers -> split ->
state -> upload), but the transport is ctypes + libtdjson JSON requests instead
of aiotdlib.  No generated td_api types are used anywhere.

Example:
  python3 upload_raw.py --src /data/photos --chat -1001234567890 --topic 42 \
      --data-dir ./tdlib_data --tdlib-lib /path/libtdjson.so --yes

Environment variables mirror the CLI: TG_SRC, TG_CHAT, TG_TOPIC, TG_STATE,
TG_PART_DIR, TG_TDLIB_DATA, TG_TDLIB_LIB, TG_DB_KEY, TG_API_ID, TG_API_HASH,
TG_PHONE, TG_2FA, TG_CODE_FILE, TG_PROXY, TG_TDLIB_LOG, TG_PART_LIMIT,
TG_PARALLEL.
"""
import argparse
import asyncio
import fcntl
import os
import re
import sys
import time

APP_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, APP_DIR)

from raw_td import RawTDClient
from shutdown_guard import countdown_shutdown
from upload_core import human, load_state, scan, upload


def env_int(name, default=0):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


DEFAULT_LIB = os.environ.get("TG_TDLIB_LIB", "")
DEFAULT_DATA = os.environ.get("TG_TDLIB_DATA", os.path.join(APP_DIR, "tdlib_data"))
DEFAULT_STATE = os.environ.get("TG_STATE", os.path.join(APP_DIR, "upload_state_raw.jsonl"))
DEFAULT_PART = os.environ.get("TG_PART_DIR", os.path.join(APP_DIR, "parts"))
DEFAULT_CHAT = os.environ.get("TG_CHAT", "")
DEFAULT_TOPIC = env_int("TG_TOPIC", 0)
DEFAULT_DB_KEY = os.environ.get("TG_DB_KEY", "")
DEFAULT_PROXY = os.environ.get("TG_PROXY", "")
DEFAULT_LOG = os.environ.get("TG_TDLIB_LOG", os.path.join(APP_DIR, "tdlib_upload_raw.log"))
DEFAULT_API_ID = env_int("TG_API_ID", 0)
DEFAULT_API_HASH = os.environ.get("TG_API_HASH", "")
DEFAULT_PHONE = os.environ.get("TG_PHONE", "")
DEFAULT_PASSWORD = os.environ.get("TG_2FA", "")
DEFAULT_CODE_FILE = os.environ.get("TG_CODE_FILE", "")


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def die(msg, code=2):
    print(f"错误: {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


def resolve_tdlib_paths(root):
    """Accept either <root>/.aiotdlib/hash/{database,files} or <root>/{database,files}."""
    db = os.path.join(root, "database")
    files = os.path.join(root, "files")
    if os.path.isdir(db):
        return db, files
    for dirpath, _dirnames, filenames in os.walk(root):
        if os.path.basename(dirpath) == "database" and "db.sqlite" in filenames:
            return dirpath, os.path.join(os.path.dirname(dirpath), "files")
    return root, root


def parse_chat_spec(spec):
    s = (spec or "").strip()
    if not s:
        return None, None
    m = re.match(r"^(?:https?://)?t\.me/c/(\d+)(?:/(\d+))?/?$", s)
    if m:
        return int("-100" + m.group(1)), (int(m.group(2)) if m.group(2) else None)
    m = re.match(r"^(?:https?://)?t\.me/([^/?#]+)(?:/(\d+))?/?$", s)
    if m:
        name = m.group(1)
        if name not in ("c", "joinchat", "+"):
            return "@" + name, (int(m.group(2)) if m.group(2) else None)
    if s.lower() == "me":
        return "me", None
    if s.startswith("@"):
        return s, None
    try:
        return int(s), None
    except ValueError:
        return s, None


def resolve_chat(raw, spec):
    parsed, link_topic = parse_chat_spec(spec)
    if parsed == "me":
        me = raw.get_me()
        chat = raw.get_chat(me["id"])
    elif isinstance(parsed, str) and parsed.startswith("@"):
        chat = raw.search_public_chat(parsed[1:])
    else:
        chat = raw.get_chat(parsed)
    log(f"目标会话: {chat.get('id')} {chat.get('title') or ''} {chat.get('type', {}).get('@type', '')}")
    return int(chat["id"]), int(link_topic or 0)


class RawBackend:
    def __init__(self, raw, chat_id, topic_id, part_dir, retry=5, retry_wait=10,
                 clean_scope_all=True, clean_all_pins=True):
        self.raw = raw
        self.chat_id = chat_id
        self.topic_id = topic_id
        self.part_dir = part_dir
        self.retry = retry
        self.retry_wait = retry_wait
        self.clean_scope_all = clean_scope_all
        self.clean_all_pins = clean_all_pins

    async def send_text(self, text):
        return await asyncio.to_thread(self.raw.send_text, self.chat_id, text, self.topic_id)

    async def send_document(self, path):
        return await asyncio.to_thread(self.raw.send_document, self.chat_id, path, self.topic_id)

    async def send_album(self, paths):
        return await asyncio.to_thread(self.raw.send_album, self.chat_id, paths, self.topic_id)

    async def pin_message(self, message_id):
        return await asyncio.to_thread(self.raw.pin_message, self.chat_id, message_id)

    async def cleanup_pins(self):
        # Safety stop: never delete directory markers or unpin resource messages
        # automatically.  The intended cleanup target is only Telegram's
        # "pinned message" service bubble, handled by a separate confirmed step.
        log("自动清理已暂停：未删除任何目录标记/置顶消息")
        return 0, 0


async def amain():
    ap = argparse.ArgumentParser(description="Raw-JSON TDLib 批量上传器（不依赖 aiotdlib）")
    ap.add_argument("--src", default=os.environ.get("TG_SRC", ""), help="要上传的目录（递归）")
    ap.add_argument("--chat", default=DEFAULT_CHAT, help="数字 id、@username、t.me/... 或 me")
    ap.add_argument("--topic", type=int, default=DEFAULT_TOPIC, help="论坛话题根消息 id；留空=主区")
    ap.add_argument("--thread-id", type=int, default=0, help="兼容旧参数；等价于 topic = thread_id >> 20")
    ap.add_argument("--state", default=DEFAULT_STATE, help="断点续传状态 JSONL")
    ap.add_argument("--part-dir", default=DEFAULT_PART, help="分卷临时目录")
    ap.add_argument("--limit", type=int, default=env_int("TG_PART_LIMIT", 1900 * 1024 * 1024),
                    help="单文件分卷阈值（字节，默认 1900MiB）")
    ap.add_argument("--parallel", type=int, default=env_int("TG_PARALLEL", 4),
                    help="同一目录内并发上传文件数（默认 4，最大 16）")
    ap.add_argument("--album-size", type=int, default=env_int("TG_ALBUM", 10),
                    help="同一目录每 N 个文件合成一个 Telegram 文件组（2-10，默认 10；0/1=关闭）")
    ap.add_argument("--max-files", type=int, default=0, help="本轮最多上传多少个文件")
    ap.add_argument("--shutdown", action="store_true", help="全部完成后自动关机")
    ap.add_argument("--shutdown-delay", type=int, default=env_int("TG_SHUTDOWN_DELAY", 60),
                    help="关机倒计时秒数（默认 60；窗口内可取消）")
    ap.add_argument("--no-pin", action="store_true", help="不置顶目录标记")
    ap.add_argument("--no-clean-pins", action="store_true",
                    help="兼容参数：当前不执行自动清理")
    ap.add_argument("--clean-pins-scope", choices=("topic", "all"), default="all",
                    help="兼容参数：当前不执行自动清理")
    ap.add_argument("--clean-pins-mode", choices=("system", "all"), default="all",
                    help="兼容参数：当前不执行自动清理")
    ap.add_argument("--dry-run", action="store_true", help="只扫描并打印，不连接 Telegram")
    ap.add_argument("--data-dir", default=DEFAULT_DATA, help="TDLib 数据库根目录（database/ 与 files/）")
    ap.add_argument("--tdlib-lib", default=DEFAULT_LIB, help="libtdjson.so 路径")
    ap.add_argument("--db-key", default=DEFAULT_DB_KEY, help="TDLib 数据库密钥（aiotdlib 旧库为 YWlvdGRsaWI=）")
    ap.add_argument("--api-id", type=int, default=DEFAULT_API_ID)
    ap.add_argument("--api-hash", default=DEFAULT_API_HASH)
    ap.add_argument("--phone", default=DEFAULT_PHONE, help="登录手机号（含区号）")
    ap.add_argument("--password", default=DEFAULT_PASSWORD, help="2FA 密码")
    ap.add_argument("--code-file", default=DEFAULT_CODE_FILE, help="从文件读取登录验证码")
    ap.add_argument("--proxy", default=DEFAULT_PROXY, help="MTProxy host:port:secret[:sni]")
    ap.add_argument("--log", default=DEFAULT_LOG, help="TDLib 日志")
    ap.add_argument("--yes", action="store_true", help="兼容旧脚本；上传器默认不交互确认")
    args = ap.parse_args()

    if not args.src:
        die("--src 或 TG_SRC 必填")
    if not os.path.isdir(args.src):
        die(f"源目录不存在: {args.src}")
    if args.thread_id and not args.topic:
        args.topic = args.thread_id >> 20

    groups, total_files, total_bytes = scan(args.src)
    done = load_state(args.state) if os.path.exists(args.state) else {}
    pending = 0
    pending_bytes = 0
    for rel, d, files in groups:
        for f in files:
            rp = os.path.join(rel, f) if rel else f
            if ("file:" + rp) not in done:
                pending += 1
                pending_bytes += os.path.getsize(os.path.join(d, f))
    log(f"源: {args.src}")
    log(f"目录 {len(groups)} 个，文件 {total_files} 个，{human(total_bytes)} ({total_bytes} 字节)")
    log(f"状态 {args.state}: {len(done)} 条；待传 {pending} 个文件，{human(pending_bytes)}")
    log(f"目标 {args.chat or '(未设置)'} topic {args.topic} | 数据 {args.data_dir} | 分卷 {human(args.limit)} | 并发 {args.parallel}")
    if args.dry_run:
        log("DRY RUN，不连接 Telegram、不发送")
        return
    if not args.chat:
        die("缺少 --chat 或 TG_CHAT")
    if not args.api_id or not args.api_hash:
        die("缺少 API 凭据：请设置 TG_API_ID / TG_API_HASH（https://my.telegram.org）")
    if not args.tdlib_lib:
        die("缺少 --tdlib-lib 或 TG_TDLIB_LIB（例如 /path/libtdjson.so）")
    if not os.path.exists(args.tdlib_lib):
        die(f"libtdjson 不存在: {args.tdlib_lib}")

    os.makedirs(args.part_dir, exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(args.state)) or ".", exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(args.log)) or ".", exist_ok=True)

    lock_path = os.path.abspath(args.state) + ".lock"
    lock_f = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log(f"已有进程持有状态锁: {lock_path}，退出")
        lock_f.close()
        return
    lock_f.write(str(os.getpid()) + "\n")
    lock_f.flush()
    log(f"状态锁: {lock_path} (pid {os.getpid()})")

    db_dir, files_dir = resolve_tdlib_paths(args.data_dir)
    os.makedirs(db_dir, exist_ok=True)
    os.makedirs(files_dir, exist_ok=True)
    log(f"TDLib DB: {db_dir} | files: {files_dir}")

    raw = RawTDClient(args.tdlib_lib, args.api_id, args.api_hash,
                      db_dir, files_dir, log_path=args.log,
                      database_encryption_key=args.db_key)
    raw.start()
    state_f = None
    try:
        code = None
        if args.code_file and os.path.exists(args.code_file):
            code = open(args.code_file, encoding="utf-8").read().strip() or None
        raw.login(args.phone or None, args.password or None, code=code, timeout=180)
        log("TDLib 已登录")
        if args.proxy:
            try:
                parts = args.proxy.split(":")
                if len(parts) < 3:
                    raise ValueError("需要 host:port:secret[:sni]")
                host, port, secret = parts[0], int(parts[1]), parts[2]
                raw.add_proxy(host, port, secret)
                log(f"已启用 MTProxy: {host}:{port}")
            except Exception as e:
                log(f"添加代理失败: {type(e).__name__}: {e}")
                raise
        chat_id, link_topic = resolve_chat(raw, args.chat)
        if link_topic and not args.topic:
            args.topic = link_topic
            log(f"从链接得到话题根消息: {args.topic}")

        state_f = open(args.state, "a", encoding="utf-8")
        backend = RawBackend(raw, chat_id, args.topic, args.part_dir,
                             clean_scope_all=(args.clean_pins_scope == "all"),
                             clean_all_pins=(args.clean_pins_mode == "all"))
        new = await upload(backend, groups, total_files, total_bytes, done, state_f,
                           limit=args.limit, parallel=args.parallel,
                           pin=not args.no_pin, max_files=args.max_files,
                           clean_pins=not args.no_clean_pins,
                           album_size=args.album_size)
        log(f"本轮完成，新上传 {new} 个文件")
    finally:
        if state_f:
            state_f.close()
        try:
            raw.close()
        except Exception as e:
            log(f"TDLib close: {type(e).__name__}: {str(e)[:100]}")
        lock_f.close()

    if args.shutdown:
        delay = max(0, int(args.shutdown_delay))
        log(f"全部完成，弹出关机倒计时（{delay} 秒，可取消）")
        done_shutdown = await asyncio.to_thread(
            countdown_shutdown,
            delay,
            title="上传完成",
            text=f"全部文件已上传完成（{delay} 秒后关机）",
            poweroff_command=os.environ.get("TG_SHUTDOWN_CMD", "systemctl poweroff"),
        )
        if done_shutdown:
            log("已执行关机")
        else:
            log("已取消自动关机，机器保持开机")


def main():
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        print("已中断", file=sys.stderr)


if __name__ == "__main__":
    main()
