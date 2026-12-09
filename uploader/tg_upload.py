#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tg_upload.py —— 通用 Telegram 批量上传器（MTProto / Telethon）

按目录结构批量上传文件到 Telegram 会话（支持论坛话题 topic），可导出目录树核对范围。
用法示例：
  python3 tg_upload.py --src /data/photos --tree
  python3 tg_upload.py --src /data/photos --tree-file tree.md
  python3 tg_upload.py --src /data/photos --chat -1001234567890 --topic 12345
  python3 tg_upload.py --file /data/a.zip --chat @mychannel
  python3 tg_upload.py --src /data/photos --dry-run

依赖：telethon>=1.30；可选 python-socks（SOCKS5 代理）、TelethonFakeTLS+faketls_conn（MTProxy Fake-TLS）。
"""
import argparse
import csv
import io
import asyncio
import getpass
import json
import os
import random
import re
import shutil
import sys
import time
from datetime import datetime

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if os.path.isdir(os.path.join(APP_DIR, "vendor")):
    sys.path.insert(0, os.path.join(APP_DIR, "vendor"))
sys.path.insert(0, APP_DIR)

from shutdown_guard import countdown_shutdown

try:
    from telethon import TelegramClient, functions, types
    from telethon.sessions import StringSession
    from telethon.errors import (
        AuthKeyDuplicatedError, FloodWaitError, PasswordHashInvalidError,
        PhoneCodeExpiredError, PhoneCodeInvalidError, PhoneNumberInvalidError,
        SessionPasswordNeededError,
    )
except ImportError:
    sys.exit("缺少依赖 telethon：pip install telethon（或用内置 vendor/ 的 run.sh 启动）")

# ============================ 配置（均可用环境变量/命令行覆盖） ============================
API_ID = int(os.environ.get("TG_API_ID", "0") or 0)
API_HASH = os.environ.get("TG_API_HASH", "")
SESSION = os.environ.get("TG_SESSION", os.path.join(APP_DIR, "session", "upload"))

CHAT = os.environ.get("TG_CHAT", "")            # 目标对话：@username、t.me 链接、-100xxxx（群/频道 id）
TOPIC = os.environ.get("TG_TOPIC", "")          # 论坛话题 id（topic 的根消息 id），留空=普通会话

# MTProxy / 代理：留空=直连。格式 host:port:secret[:sni]
PROXY = os.environ.get("TG_PROXY", "")
PROXY_HOST = os.environ.get("TG_PROXY_HOST", "")
PROXY_PORT = int(os.environ.get("TG_PROXY_PORT", "0") or 0)
PROXY_SECRET = os.environ.get("TG_PROXY_SECRET", "")
PROXY_SNI = os.environ.get("TG_PROXY_SNI", "www.microsoft.com")
SOCKS = os.environ.get("TG_SOCKS", "")           # SOCKS5 代理 host:port[:user:pass]（需 python-socks）
PROXIES = os.environ.get("TG_PROXIES", "")       # 多代理池：换行/分号分隔；每连接轮询一个代理

SRC = os.environ.get("TG_SRC", "")              # 源文件或目录
TREE_FILE = os.environ.get("TG_TREE_FILE", "")  # 目录树导出路径（.md）；留空则只打印
TREE_UPLOAD = os.environ.get("TG_TREE_UPLOAD", "1") not in ("0", "false", "no")      # 上传前先发目录树
MANIFEST_UPLOAD = os.environ.get("TG_MANIFEST_UPLOAD", "1") not in ("0", "false", "no")  # 上传前先发清单
PIN_MARKERS = os.environ.get("TG_PIN_MARKERS", "1") not in ("0", "false", "no")      # 目录标记自动置顶
SHUTDOWN = os.environ.get("TG_SHUTDOWN", "0") not in ("0", "false", "no")            # 完成后自动关机
SHUTDOWN_DELAY = int(os.environ.get("TG_SHUTDOWN_DELAY", "60"))
SHUTDOWN_CMD = os.environ.get("TG_SHUTDOWN_CMD", "systemctl poweroff")
STATE_FILE = os.environ.get("TG_STATE", os.path.join(APP_DIR, "upload_state.jsonl"))
PART_DIR = os.environ.get("TG_PART_DIR", os.path.join(APP_DIR, "parts"))

LIMIT = int(os.environ.get("TG_LIMIT", str(int(1.9 * 1024 ** 3))))  # 单文件上限，超出则分卷
RETRY = int(os.environ.get("TG_RETRY", "5"))
RETRY_WAIT = int(os.environ.get("TG_RETRY_WAIT", "8"))
CONNECT_RETRIES = int(os.environ.get("TG_CONNECT_RETRIES", "6"))
CONNECT_WAIT = int(os.environ.get("TG_CONNECT_WAIT", "10"))
FORCE_DOCUMENT = os.environ.get("TG_FORCE_DOCUMENT", "1") not in ("0", "false", "no")
SKIP_HIDDEN = os.environ.get("TG_SKIP_HIDDEN", "1") not in ("0", "false", "no")
DIR_MARKER = "📁 {path}"                        # 每个目录前的分隔消息
PART_FMT = "{name}.part{n:03d}"
CONNS = int(os.environ.get("TG_CONNS", "6"))     # 连接池大小（分块并行/多文件并发共用）
PARALLEL = int(os.environ.get("TG_PARALLEL", "0") or 0)  # 多文件并发数；0=自动（有代理池时=代理数，否则 1）
ALBUM_SIZE = int(os.environ.get("TG_ALBUM", "10") or 0)  # 同目录文件组（相册）每组的文件数；0/1=关闭，2-10=启用
BIG_THRESHOLD = int(os.environ.get("TG_BIG_THRESHOLD", str(1 * 1024 * 1024)))  # 超过该大小走分块并行（默认 1MB）
CHUNK = 512 * 1024                               # 分块大小
# =========================================================================================


ACTIVE_PROG = None


def log(msg):
    p = ACTIVE_PROG
    if p is not None and p.tty:
        p.clear_lines()
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)
    if p is not None and p.tty:
        p.after_log()


def die(msg, code=1):
    print(f"错误: {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


def require_api():
    if not API_ID or not API_HASH:
        die("缺少 Telegram API 凭据：\n"
            "  1) 打开 https://my.telegram.org → API development tools 申请 api_id / api_hash\n"
            "  2) 设置环境变量 TG_API_ID / TG_API_HASH 后重新运行")


# ------------------------------ 目录扫描 / 目录树 ------------------------------

def human(n):
    if n < 0:
        return "-" + human(-n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{n}B"
        n /= 1024


def scan(src):
    """返回 (groups, total_files, total_bytes)。groups: [(相对目录, 绝对目录, [文件名...])]"""
    if os.path.isfile(src):
        parent = os.path.dirname(os.path.abspath(src))
        return [("", parent, [os.path.basename(src)])], 1, os.path.getsize(src)
    if not os.path.isdir(src):
        die(f"路径不存在或不可读: {src}")
    groups = []
    total = 0
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = sorted(d for d in dirnames if not (SKIP_HIDDEN and d.startswith(".")))
        files = sorted(f for f in filenames
                       if not (SKIP_HIDDEN and f.startswith(".")) and os.path.isfile(os.path.join(dirpath, f)))
        if not files:
            continue
        rel = os.path.relpath(dirpath, src)
        if rel == ".":
            rel = ""
        groups.append((rel, dirpath, files))
        total += len(files)
    total_bytes = sum(os.path.getsize(os.path.join(d, f)) for _, d, fs in groups for f in fs)
    return groups, total, total_bytes


def render_tree(src, groups):
    lines = [f"# 上传目录树：{os.path.abspath(src)}", "",
             f"生成时间：{datetime.now():%Y-%m-%d %H:%M:%S}", "",
             "| 目录 | 文件数 | 体积 |", "|---|---|---|"]
    total = 0
    tb = 0
    for rel, d, files in groups:
        size = sum(os.path.getsize(os.path.join(d, f)) for f in files)
        tb += size
        total += len(files)
        lines.append(f"| {rel or '.'} | {len(files)} | {human(size)} |")
    lines += ["", f"合计：{len(groups)} 个目录，{total} 个文件，{human(tb)}（{tb} 字节）", "", "## 明细", ""]
    for rel, d, files in groups:
        lines.append(f"### {rel or '.'}")
        for f in files:
            p = os.path.join(d, f)
            size = os.path.getsize(p)
            mark = f"  ← 超限，将分卷 {(-(-size // LIMIT))} 份" if size > LIMIT else ""
            lines.append(f"- {f}  {human(size)}（{size} 字节）{mark}")
        lines.append("")
    return "\n".join(lines), total, tb


def dump_tree(tree_md: str, path: str):
    if not path:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(tree_md + "\n")
    log(f"目录树已保存: {path}")


def render_manifest(groups):
    """清单 CSV：目录/文件名/相对路径/字节/可读大小/分卷数。"""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["目录", "文件名", "相对路径", "字节", "大小", "分卷数"])
    for rel, d, files in groups:
        for f in files:
            size = os.path.getsize(os.path.join(d, f))
            relpath = os.path.join(rel, f) if rel else f
            w.writerow([rel or ".", f, relpath, size, human(size), -(-size // LIMIT) if size > LIMIT else 1])
    return buf.getvalue()


def write_temp(name, text):
    d = os.path.join(PART_DIR, "meta")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


async def pin_message(client, ent, mid):
    """把目录标记置顶；不取消之前置顶的标记。"""
    if not PIN_MARKERS or not mid:
        return
    try:
        await client(functions.messages.UpdatePinnedMessageRequest(
            peer=ent, id=mid, silent=True, pm_oneside=True))
        log(f"  已置顶目录标记 mid={mid}")
    except Exception as e:
        log(f"  置顶失败（不影响上传）：{type(e).__name__}: {str(e)[:80]}")


def poweroff():
    """完成后关机：优先 systemctl，失败回退 login1 D-Bus。"""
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


# ------------------------------ 登录 ------------------------------

def _parse_proxy_entry(txt):
    """解析单个代理：host:port:secret[:sni] / t.me/proxy 链接 / socks5://... / http://..."""
    from urllib.parse import parse_qs, unquote, urlparse
    s = (txt or "").strip()
    if not s:
        return None
    if "proxy?server=" in s or s.startswith("tg://proxy"):
        q = parse_qs(s.split("?", 1)[-1])
        server = unquote(q.get("server", [""])[0])
        port = q.get("port", [""])[0]
        secret = q.get("secret", [""])[0]
        if not (server and port and secret):
            die(f"代理链接缺少 server/port/secret：{s[:80]}")
        try:
            port_i = int(port)
        except ValueError:
            die(f"代理端口不对：{port}")
        sni = q.get("sni", [""])[0] or PROXY_SNI
        return {"kind": "mtproxy", "host": server, "port": port_i, "secret": secret,
                "sni": sni, "desc": f"MTProxy {server}:{port_i}"}
    if s.startswith(("socks5://", "socks://", "http://", "https://")):
        u = urlparse(s)
        if not (u.hostname and u.port):
            die(f"代理地址应为 scheme://[user:pass@]host:port：{s[:80]}")
        kind = "http" if u.scheme in ("http", "https") else "socks5"
        return {"kind": kind, "host": u.hostname, "port": int(u.port),
                "username": unquote(u.username) if u.username else "",
                "password": unquote(u.password) if u.password else "",
                "desc": f"{kind.upper()} {u.hostname}:{u.port}"}
    parts = s.split(":")
    if len(parts) >= 3:
        try:
            port_i = int(parts[1])
        except ValueError:
            die(f"代理端口不对：{parts[1]}")
        sni = parts[3] if len(parts) > 3 else PROXY_SNI
        return {"kind": "mtproxy", "host": parts[0], "port": port_i, "secret": parts[2],
                "sni": sni, "desc": f"MTProxy {parts[0]}:{port_i}"}
    die(f"代理格式无法识别：{s[:80]}（支持 host:port:secret[:sni]、t.me/proxy 链接、socks5://、http://）")


def _parse_proxies(raw):
    return [_parse_proxy_entry(x) for x in re.split(r"[\n;]+", raw or "") if x.strip()]


def _legacy_proxy_spec():
    if SOCKS:
        parts = SOCKS.split(":")
        if len(parts) < 2:
            die("TG_SOCKS 格式应为 host:port[:user:pass]")
        return {"kind": "socks5", "host": parts[0], "port": int(parts[1]),
                "username": parts[2] if len(parts) >= 4 else "",
                "password": parts[3] if len(parts) >= 4 else "",
                "desc": f"SOCKS5 {parts[0]}:{parts[1]}"}
    if PROXY or (PROXY_HOST and PROXY_PORT and PROXY_SECRET):
        if PROXY:
            parts = PROXY.split(":")
            if len(parts) < 3:
                die("TG_PROXY 格式应为 host:port:secret[:sni]")
            host, port, secret = parts[0], int(parts[1]), parts[2]
            sni = parts[3] if len(parts) > 3 else PROXY_SNI
        else:
            host, port, secret, sni = PROXY_HOST, PROXY_PORT, PROXY_SECRET, PROXY_SNI
        return {"kind": "mtproxy", "host": host, "port": port, "secret": secret,
                "sni": sni, "desc": f"MTProxy {host}:{port}"}
    return None


def _build_proxy_kwargs(spec):
    if not spec:
        return {}, ""
    kind = spec["kind"]
    if kind == "mtproxy":
        try:
            from faketls_conn import ConnectionTcpMTProxyFakeTLS
        except ImportError:
            die("使用了 MTProxy Fake-TLS，但缺少 faketls_conn.py / TelethonFakeTLS 依赖")
        return ({"connection": ConnectionTcpMTProxyFakeTLS,
                 "proxy": (spec["host"], spec["port"], spec["secret"], spec["sni"])},
                f"（{spec['desc']}）")
    if kind in ("socks5", "http"):
        if kind == "socks5":
            try:
                import python_socks  # noqa: F401
            except ImportError:
                die("使用 SOCKS5 需要 python-socks：pip install python-socks")
        p = dict(proxy_type=kind, addr=spec["host"], port=spec["port"])
        if spec.get("username"):
            p.update(username=spec["username"], password=spec.get("password", ""))
        return {"proxy": p}, f"（{spec['desc']}）"
    die(f"未知代理类型：{kind}")


def _client_kwargs(proxy_spec=None):
    kwargs = dict(connection_retries=2, timeout=60, request_retries=3)
    if proxy_spec is None:
        if PROXIES:
            specs = _parse_proxies(PROXIES)
            proxy_spec = specs[0] if specs else _legacy_proxy_spec()
        else:
            proxy_spec = _legacy_proxy_spec()
    pk, proxy_desc = _build_proxy_kwargs(proxy_spec)
    kwargs.update(pk)
    return kwargs, proxy_desc


def make_client(session_path, proxy_spec=None):
    kwargs, proxy_desc = _client_kwargs(proxy_spec)
    os.makedirs(os.path.dirname(os.path.abspath(session_path)) or ".", exist_ok=True)
    return TelegramClient(session_path, API_ID, API_HASH, **kwargs), proxy_desc


def make_client_from_session(session_str, proxy_spec=None):
    """用导出的 StringSession 再开一条独立连接（同一账号，独立 TCP）。"""
    kwargs, _ = _client_kwargs(proxy_spec)
    return TelegramClient(StringSession(session_str), API_ID, API_HASH, **kwargs)


def export_session_string(client):
    """把已登录 session 导出成 StringSession（SQLiteSession.save() 只落盘，不返回字符串）。"""
    s = client.session
    ss = StringSession()
    ss.set_dc(s.dc_id, s.server_address, s.port)
    ss.auth_key = s.auth_key
    return ss.save()


async def open_pool(main_client, conns, proxy_specs=None):
    """返回 [main_client] + 额外连接；每条连接按 proxy_specs 轮询绑定一个代理。"""
    specs = proxy_specs or []
    n = max(conns, len(specs) if specs else 1)
    pool = [main_client]
    pool_specs = [specs[0] if specs else None]
    if n <= 1:
        return pool
    try:
        ss = export_session_string(main_client)
    except Exception as e:
        log(f"无法导出 session 供并发使用（{type(e).__name__}），退回单连接")
        return pool
    for i in range(n - 1):
        spec = specs[(i + 1) % len(specs)] if specs else None
        try:
            c = make_client_from_session(ss, spec)
            await c.connect()
            if not await c.is_user_authorized():
                await c.disconnect()
                log("并发连接未授权，退回已有连接")
                break
            pool.append(c)
            pool_specs.append(spec)
        except Exception as e:
            name = (spec or {}).get("desc", "默认代理")
            log(f"并发连接 {i + 2} 打开失败（{name}：{type(e).__name__}: {str(e)[:80]}），继续用已有 {len(pool)} 条")
            continue
    if len(pool) > 1:
        labels = [(s or {}).get("desc", "默认") for s in pool_specs]
        log(f"并发连接: {len(pool)} 条（" + " | ".join(labels) + "）")
    return pool


async def manual_login(client):
    default_phone = os.environ.get("TG_PHONE", "")
    tip = f"（回车用 {default_phone}）" if default_phone else ""
    phone = ""
    while not phone:
        phone = input(f"手机号（含区号，例如 +8613800138000）{tip}: ").strip() or default_phone
    while True:
        try:
            sent = await client.send_code_request(phone)
            break
        except PhoneNumberInvalidError:
            phone = input("手机号无效，请重新输入: ").strip()
        except FloodWaitError as e:
            die(f"发送验证码被限流，需等待 {e.seconds} 秒")
    stype = getattr(getattr(sent, "type", None), "__name__", "-")
    log(f"验证码已发送（{stype}），请查看已登录该账号的 Telegram 客户端")
    while True:
        code = input("验证码: ").strip()
        try:
            await client.sign_in(phone=phone, code=code)
            break
        except SessionPasswordNeededError:
            while True:
                try:
                    await client.sign_in(password=getpass.getpass("两步验证密码: "))
                    break
                except PasswordHashInvalidError:
                    log("密码错误，请重试")
            break
        except PhoneCodeInvalidError:
            log("验证码错误，请重试")
        except PhoneCodeExpiredError:
            die("验证码已过期，请重新运行")
        except FloodWaitError as e:
            die(f"登录被限流，需等待 {e.seconds} 秒")
    log("登录成功，session 已保存，继续执行")


async def _connect_once(session_path, force=False, proxy_spec=None):
    if force:
        if os.path.exists(session_path + ".session"):
            os.replace(session_path + ".session", session_path + ".bak.session")
            log("旧 session 已备份为 *.bak.session")
    client, proxy_desc = make_client(session_path, proxy_spec)
    try:
        await client.connect()
    except AuthKeyDuplicatedError:
        await client.disconnect()
        if os.path.exists(session_path + ".session"):
            os.replace(session_path + ".session", session_path + ".bad.session")
        log("session 失效（AuthKeyDuplicated），已备份，转手动登录")
        client, proxy_desc = make_client(session_path, proxy_spec)
        await client.connect()
    if not await client.is_user_authorized():
        await manual_login(client)
    me = await client.get_me()
    log(f"已登录: {me.first_name or ''} @{me.username or '-'} id={me.id}{proxy_desc}")
    return client


async def connect_or_login(session_path, force=False, retries=None, proxy_spec=None):
    retries = retries or CONNECT_RETRIES
    last = None
    for attempt in range(1, retries + 1):
        try:
            return await _connect_once(session_path, force=force, proxy_spec=proxy_spec)
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception as e:
            last = e
            if attempt >= retries:
                break
            wait = CONNECT_WAIT * attempt
            log(f"连接失败（第 {attempt}/{retries} 次）{type(e).__name__}: {str(e)[:100]}")
            log(f"{wait} 秒后重试……（网络或代理不稳时可稍后再试，上传会从记录续传）")
            await asyncio.sleep(wait)
    die(f"连接 Telegram 失败：{type(last).__name__}: {last}\n"
        "  排查：1) 代理是否可用（MTProxy 可能临时限流/失效）2) 换网络或换节点 3) 稍后重跑，命令不变即可续传")


# ------------------------------ 终端进度 ------------------------------

class Progress:
    """两行动态区：第 1 行当前文件（独立行），第 2 行进度条（单行覆盖刷新）；
    完成记录/日志总是清掉动态区后独占新行输出。"""

    def __init__(self, total_files, total_bytes, tty=None):
        self.total_files = max(total_files, 1)
        self.total_bytes = max(total_bytes, 1)
        self.files_done = 0
        self.bytes_done = 0
        self.cur_name = ""
        self.cur_idx = 0
        self.cur_total = 0
        self.cur_cur = 0
        self.cur_tot = 0
        self.t0 = time.time()
        self.speed = 0.0
        self.last_t = self.t0
        self.last_b = 0
        self.last_draw = 0.0
        self.drawn = False
        self.tty = sys.stdout.isatty() if tty is None else tty
        global ACTIVE_PROG
        ACTIVE_PROG = self

    def _width(self):
        return shutil.get_terminal_size((100, 24)).columns

    def _name_text(self):
        if not self.cur_name:
            return ""
        n = self.cur_name + (f"  ({self.cur_idx}/{self.cur_total})" if self.cur_total > 1 else "")
        pre = "当前: "
        room = max(self._width() - len(pre) - 2, 10)
        if len(n) > room:
            n = "…" + n[-(room - 1):]
        return pre + n

    def _bar_text(self):
        done = self.bytes_done + self.cur_cur
        pct = min(done / self.total_bytes * 100, 100.0)
        cols = self._width()
        sp, eta = self._suffix()
        shown = self.files_done + (1 if self.cur_name else 0)
        head = f"[{min(shown, self.total_files)}/{self.total_files}] {pct:5.1f}%"
        mid = f"{human(done)}/{human(self.total_bytes)}  {human(sp)}/s  剩余 {fmt_eta(eta)}"
        bar_w = max(min(cols - len(head) - len(mid) - 8, 30), 8)
        filled = int(bar_w * pct / 100)
        bar = "█" * filled + "░" * (bar_w - filled)
        return (f"{head} |{bar}| {mid}")[:cols]

    def _suffix(self):
        el = max(time.time() - self.t0, 0.001)
        avg = self.bytes_done / el
        sp = self.speed or avg
        left = max(self.total_bytes - self.bytes_done - self.cur_cur, 0)
        eta = left / sp if sp > 0 else 0
        return sp, eta

    def _draw(self):
        if not self.tty:
            return
        if self.drawn:
            sys.stdout.write("\r\033[K\033[1A\r\033[K")
        name = self._name_text()
        if name:
            sys.stdout.write(name + "\n")
        sys.stdout.write(self._bar_text() + "\033[K")
        sys.stdout.flush()
        self.drawn = True

    def clear_lines(self):
        if self.tty and self.drawn:
            sys.stdout.write("\r\033[K\033[1A\r\033[K")
            sys.stdout.flush()
            self.drawn = False

    def after_log(self):
        if self.tty and self.cur_name:
            self._draw()

    def begin_file(self, name, idx=1, total=1):
        self.cur_name = name
        self.cur_idx = idx
        self.cur_total = total
        self.cur_cur = 0
        self.cur_tot = 0
        if self.tty:
            self.clear_lines()
            self._draw()
        else:
            print(self._name_text(), flush=True)
        self.last_draw = time.time()

    def update(self, cur, tot, name=""):
        if name:
            self.cur_name = name
        self.cur_cur = cur
        self.cur_tot = tot
        now = time.time()
        if now - self.last_t >= 1.0:
            inst = max((self.bytes_done + cur - self.last_b) / (now - self.last_t), 0.0)
            self.speed = inst if self.speed <= 0 else self.speed * 0.7 + inst * 0.3
            self.last_t, self.last_b = now, self.bytes_done + cur
        if self.tty:
            if now - self.last_draw >= 0.2:
                self._draw()
                self.last_draw = now
        elif now - self.last_draw >= 5.0:
            print(self._bar_text(), flush=True)
            self.last_draw = now

    def file_done(self, name, size, secs):
        self.files_done += 1
        self.bytes_done += size
        self.cur_cur = 0
        self.cur_tot = 0
        self.cur_name = ""
        self.clear_lines()
        mark = "✔" if secs is not None else "↷"
        extra = f"  {secs:.1f}s  {human(size / secs) if secs else ''}/s" if secs else ""
        print(f"{mark} [{self.files_done}/{self.total_files}] {name}  {human(size)}{extra}", flush=True)
        self.last_draw = 0.0

    def close(self):
        global ACTIVE_PROG
        self.clear_lines()
        ACTIVE_PROG = None


class ParallelProgress:
    """多文件并发的聚合进度：一行总进度（总字节/速度/ETA/活跃数）+ 完成记录。"""

    def __init__(self, total_files, total_bytes, tty=None):
        self.total_files = max(total_files, 1)
        self.total_bytes = max(total_bytes, 1)
        self.files_done = 0
        self.bytes_done = 0
        self.active = {}
        self.totals = {}
        self.t0 = time.time()
        self.speed = 0.0
        self.last_t = self.t0
        self.last_b = 0
        self.last_draw = 0.0
        self.drawn = False
        self.tty = sys.stdout.isatty() if tty is None else tty
        global ACTIVE_PROG
        ACTIVE_PROG = self

    def _width(self):
        return shutil.get_terminal_size((100, 24)).columns

    def _sent(self):
        return min(self.bytes_done + sum(self.active.values()), self.total_bytes)

    def _bar_text(self):
        done = self._sent()
        pct = min(done / self.total_bytes * 100, 100.0)
        cols = self._width()
        el = max(time.time() - self.t0, 0.001)
        avg = done / el
        sp = self.speed or avg
        eta = (self.total_bytes - done) / sp if sp > 0 else 0
        head = f"[{min(self.files_done, self.total_files)}/{self.total_files}] {pct:5.1f}%"
        mid = f"{human(done)}/{human(self.total_bytes)}  {human(sp)}/s  剩余 {fmt_eta(eta)}  并发 {len(self.active)}"
        bar_w = max(min(cols - len(head) - len(mid) - 8, 30), 8)
        filled = int(bar_w * pct / 100)
        bar = "█" * filled + "░" * (bar_w - filled)
        return (f"{head} |{bar}| {mid}")[:cols]

    def _draw(self):
        if not self.tty:
            return
        if self.drawn:
            sys.stdout.write("\r\033[K")
        sys.stdout.write(self._bar_text() + "\033[K")
        sys.stdout.flush()
        self.drawn = True

    def clear_lines(self):
        if self.tty and self.drawn:
            sys.stdout.write("\r\033[K")
            sys.stdout.flush()
            self.drawn = False

    def after_log(self):
        if self.tty:
            self._draw()

    def file_start(self, name, size):
        self.active[name] = 0
        self.totals[name] = max(int(size or 0), 1)
        if not self.tty:
            print(f"▶ {name}  {human(size)}", flush=True)
        self.last_draw = 0.0

    def update(self, cur, tot, name=""):
        if name:
            self.active[name] = min(cur, self.totals.get(name, tot or cur))
        now = time.time()
        if now - self.last_t >= 1.0:
            sent = self._sent()
            inst = max((sent - self.last_b) / (now - self.last_t), 0.0)
            self.speed = inst if self.speed <= 0 else self.speed * 0.7 + inst * 0.3
            self.last_t, self.last_b = now, sent
        if self.tty:
            if now - self.last_draw >= 0.2:
                self._draw()
                self.last_draw = now
        elif now - self.last_draw >= 5.0:
            print(self._bar_text(), flush=True)
            self.last_draw = now

    def file_done(self, name, size, secs):
        size = size or 0
        self.files_done += 1
        self.bytes_done += size
        self.active.pop(name, None)
        self.totals.pop(name, None)
        self.clear_lines()
        mark = "✔" if secs is not None else "↷"
        extra = f"  {secs:.1f}s  {human(size / secs) if secs else ''}/s" if secs else ""
        print(f"{mark} [{self.files_done}/{self.total_files}] {name}  {human(size)}{extra}", flush=True)
        self.last_draw = 0.0

    def file_failed(self, name):
        self.active.pop(name, None)
        self.totals.pop(name, None)
        self.clear_lines()
        print(f"✘ {name}", flush=True)
        self.last_draw = 0.0

    def close(self):
        global ACTIVE_PROG
        self.clear_lines()
        ACTIVE_PROG = None


def fmt_eta(sec):
    sec = int(sec)
    if sec <= 0:
        return "--"
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m{sec % 60:02d}s"
    return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"


# ------------------------------ 上传 ------------------------------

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


def normalize_chat(chat):
    """t.me 链接/纯数字 id 归一化：https://t.me/c/1234567890/12345 → -1001234567890"""
    c = str(chat).strip()
    m = re.match(r"^(?:https?://)?t\.me/(?:c/)?([^/\s]+)", c)
    if m:
        tail = m.group(1)
        rest = c[m.end():].strip("/")
        if rest:
            log(f"提示：链接里的 {rest} 看起来是消息/话题 id，如需发到该话题请加 --topic {rest}")
        return int("-100" + tail) if tail.isdigit() else "@" + tail
    return int(c) if c.lstrip("-").isdigit() else c


async def send_text(client, ent, text):
    reply = types.InputReplyToMessage(reply_to_msg_id=TOPIC_ID) if TOPIC_ID else None
    res = await client(functions.messages.SendMessageRequest(
        peer=ent, message=text, random_id=random.getrandbits(63), reply_to=reply))
    for u in res.updates:
        if isinstance(u, (types.UpdateNewChannelMessage, types.UpdateNewMessage)):
            return u.message.id
    return None


async def _upload_big_parallel(clients, ent, path, name, caption, progress=None, label="", base=0):
    size = os.path.getsize(path)
    total = -(-size // CHUNK)
    fid = random.getrandbits(63)
    uploaded = 0
    lock = asyncio.Lock()

    async def worker(cli, indices):
        nonlocal uploaded
        fh = open(path, "rb")
        try:
            for p in indices:
                fh.seek(p * CHUNK)
                data = fh.read(CHUNK)
                attempt = 0
                while True:
                    try:
                        ok = await cli(functions.upload.SaveBigFilePartRequest(
                            file_id=fid, file_part=p, file_total_parts=total, bytes=data))
                        if not ok:
                            raise RuntimeError("saveBigFilePart 返回 False")
                        break
                    except FloodWaitError as e:
                        log(f"  限流，等待 {e.seconds}s")
                        await asyncio.sleep(e.seconds + 2)
                    except Exception:
                        attempt += 1
                        if attempt >= RETRY:
                            raise
                        await asyncio.sleep(RETRY_WAIT * attempt)
                async with lock:
                    uploaded += len(data)
                    cur = min(uploaded, size)
                if progress:
                    progress.update(base + cur, size, label)
        finally:
            fh.close()

    groups = [list(range(i, total, len(clients))) for i in range(len(clients))]
    await asyncio.gather(*[worker(c, g) for c, g in zip(clients, groups) if g])
    media = types.InputMediaUploadedDocument(
        file=types.InputFileBig(id=fid, parts=total, name=name),
        mime_type="application/octet-stream",
        attributes=[types.DocumentAttributeFilename(file_name=name)])
    reply = types.InputReplyToMessage(reply_to_msg_id=TOPIC_ID) if TOPIC_ID else None
    res = await clients[0](functions.messages.SendMediaRequest(
        peer=ent, media=media, message=caption, random_id=random.getrandbits(63), reply_to=reply))
    for u in res.updates:
        if isinstance(u, (types.UpdateNewChannelMessage, types.UpdateNewMessage)):
            return u.message.id
    return None


async def send_part_parallel(clients, ent, path, name, caption="", progress=None, label="", base=0):
    """超过 BIG_THRESHOLD（默认 1MB）的文件切成 512KB 分块，多条连接并发写同一个 file_id（与 Telegram Desktop 同策略）。"""
    size = os.path.getsize(path)
    # --as-media 需要让 Telegram 按媒体处理（可能转码）；分块上传固定按文档发送，故回退单连接 send_file。
    if len(clients) <= 1 or size <= BIG_THRESHOLD or not FORCE_DOCUMENT:
        return await send_part(clients[0], ent, path, name, caption, progress, label, base)
    for attempt in range(RETRY):
        try:
            return await _upload_big_parallel(clients, ent, path, name, caption, progress, label, base)
        except FloodWaitError as e:
            log(f"  限流，等待 {e.seconds}s")
            await asyncio.sleep(e.seconds + 2)
        except Exception as e:
            if progress:
                progress.update(base, size, label)
            if attempt == RETRY - 1:
                raise
            log(f"  上传失败({type(e).__name__}: {str(e)[:120]})，{RETRY_WAIT}s 后重试 {attempt + 1}/{RETRY - 1}")
            await asyncio.sleep(RETRY_WAIT * (attempt + 1))


async def send_part(client, ent, path, name, caption="", progress=None, label="", base=0):
    for attempt in range(RETRY):
        try:
            msg = await client.send_file(
                ent, path, caption=caption, force_document=FORCE_DOCUMENT or name != os.path.basename(path),
                reply_to=TOPIC_ID, attributes=[types.DocumentAttributeFilename(file_name=name)],
                progress_callback=(lambda c, t: progress.update(base + c, t, label)) if progress else None)
            return msg.id
        except FloodWaitError as e:
            log(f"  限流，等待 {e.seconds}s")
            await asyncio.sleep(e.seconds + 2)
        except Exception as e:
            if attempt == RETRY - 1:
                raise
            log(f"  上传失败({type(e).__name__}: {str(e)[:120]})，{RETRY_WAIT}s 后重试 {attempt + 1}/{RETRY - 1}")
            await asyncio.sleep(RETRY_WAIT * (attempt + 1))


def split_parts(path, tmpdir):
    """把大文件切到临时文件，返回 [(part_path, part_name, index, total)]"""
    size = os.path.getsize(path)
    total = -(-size // LIMIT)
    base = os.path.basename(path)
    os.makedirs(tmpdir, exist_ok=True)
    outs = []
    with open(path, "rb") as src:
        for i in range(total):
            p = os.path.join(tmpdir, PART_FMT.format(name=base, n=i + 1))
            with open(p, "wb") as dst:
                left = min(LIMIT, size - i * LIMIT)
                while left:
                    buf = src.read(min(1024 * 1024, left))
                    if not buf:
                        break
                    dst.write(buf)
                    left -= len(buf)
            outs.append((p, os.path.basename(p), i + 1, total))
    return outs


async def upload_all(clients, ent, src, groups, total_bytes, state_path, yes=False):
    client = clients[0]
    done = load_state(state_path)
    ent_label = CHAT
    log(f"目标: {ent_label}" + (f"（话题 {TOPIC_ID}）" if TOPIC else "") + f" | 已完成记录: {len(done)}")

    total_files = sum(len(fs) for _, _, fs in groups)
    t0 = time.time()
    parts_sent = 0
    prog = Progress(total_files, total_bytes)
    log(f"终端进度：{'单行刷新' if prog.tty else '每 5 秒采样'}")
    with open(state_path, "a", encoding="utf-8") as sf:
        base = os.path.basename(os.path.abspath(src)) or "upload"
        metas = []
        if TREE_UPLOAD:
            metas.append((f"{base}-目录树.md", render_tree(src, groups)[0]))
        if MANIFEST_UPLOAD:
            metas.append((f"{base}-清单.csv", render_manifest(groups)))
        for name, text in metas:
            key = "meta:" + name
            if key in done:
                log(f"{name} 已上传，跳过")
                continue
            log(f"先上传文件树/清单: {name}")
            path = write_temp(name, text)
            mid = await send_part_parallel([client], ent, path, name,
                                           caption=f"📄 {name}", label=name)
            save_state(sf, key=key, id=mid, ts=time.time(), kind="meta", name=name)
            done[key] = {"key": key, "id": mid}
        for rel, d, files in groups:
            marker_key = "dir:" + rel
            if rel and marker_key not in done:
                if not yes:
                    log(f"将发送目录标记: {DIR_MARKER.format(path=rel)}")
                mid = await send_text(client, ent, DIR_MARKER.format(path=rel))
                save_state(sf, key=marker_key, id=mid, ts=time.time(), kind="text", text=rel)
                done[marker_key] = {"key": marker_key, "id": mid}
                await pin_message(client, ent, mid)
            for name in files:
                relpath = os.path.join(rel, name) if rel else name
                p = os.path.join(d, name)
                size = os.path.getsize(p)
                note = relpath
                if size > LIMIT:
                    total_parts = -(-size // LIMIT)
                    need = [i + 1 for i in range(total_parts) if f"part:{relpath}:{i + 1}" not in done]
                    if not need:
                        log(f"{note} 已全部分卷上传，跳过")
                        prog.file_done(relpath, size, None)
                        continue
                    log(f"{note} {human(size)} 超过上限，分 {total_parts} 卷（待传 {len(need)}）")
                    outs = split_parts(p, os.path.join(PART_DIR, re.sub(r"[^0-9A-Za-z_.-]", "_", relpath)))
                    part_base = 0
                    ft0 = time.time()
                    try:
                        for part_path, part_name, i, total in outs:
                            key = f"part:{relpath}:{i}"
                            if key in done:
                                part_base += os.path.getsize(part_path)
                                continue
                            prog.begin_file(relpath, i, total)
                            mid = await send_part_parallel(clients, ent, part_path, part_name,
                                                           caption=f"{relpath} 分卷 {i}/{total}",
                                                           progress=prog, base=part_base,
                                                           label=relpath)
                            save_state(sf, key=key, id=mid, ts=time.time(), kind="file",
                                       path=relpath, part=i, size=os.path.getsize(part_path))
                            done[key] = {"key": key}
                            parts_sent += 1
                            part_base += os.path.getsize(part_path)
                            log(f"  ✔ {part_name}  mid={mid}")  # noqa: E501
                    finally:
                        prog.file_done(relpath, size, time.time() - ft0)
                        for part_path, *_ in outs:
                            try:
                                os.remove(part_path)
                            except OSError:
                                pass
                        shutil.rmtree(os.path.dirname(outs[0][0]), ignore_errors=True)
                else:
                    key = "file:" + relpath
                    if key in done:
                        log(f"{note} 已上传，跳过")
                        prog.file_done(relpath, size, None)
                        continue
                    ft0 = time.time()
                    prog.begin_file(relpath)
                    mid = await send_part_parallel(clients, ent, p, name, progress=prog, label=relpath)
                    prog.file_done(relpath, size, time.time() - ft0)
                    save_state(sf, key=key, id=mid, ts=time.time(), kind="file", path=relpath, size=size)
                    done[key] = {"key": key}
                    log(f"{note} {human(size)}  mid={mid}")
    prog.close()
    log(f"全部完成：{total_files} 个文件，分卷 {parts_sent} 个，耗时 {(time.time() - t0) / 60:.1f} 分钟")


async def upload_all_parallel(clients, ent, src, groups, total_bytes, state_path, yes=False, parallel=4):
    """多文件并发上传：每个 worker 占一条连接/代理；同目录文件并行，目录标记仍串行先发。"""
    done = load_state(state_path)
    total_files = sum(len(fs) for _, _, fs in groups)
    prog = ParallelProgress(total_files, total_bytes)
    state_lock = asyncio.Lock()
    big_lock = asyncio.Lock()
    parts_sent = 0
    failed = 0
    t0 = time.time()
    log(f"目标: {CHAT}" + (f"（话题 {TOPIC_ID}）" if TOPIC else "") + f" | 已完成记录: {len(done)}")
    log(f"终端进度：{'单行刷新' if prog.tty else '每 5 秒采样'}；多文件并发 {parallel}")
    with open(state_path, "a", encoding="utf-8") as sf:
        base = os.path.basename(os.path.abspath(src)) or "upload"
        metas = []
        if TREE_UPLOAD:
            metas.append((f"{base}-目录树.md", render_tree(src, groups)[0]))
        if MANIFEST_UPLOAD:
            metas.append((f"{base}-清单.csv", render_manifest(groups)))
        for name, text in metas:
            key = "meta:" + name
            if key in done:
                log(f"{name} 已上传，跳过")
                continue
            log(f"先上传文件树/清单: {name}")
            path = write_temp(name, text)
            mid = await send_part_parallel([clients[0]], ent, path, name, caption=f"📄 {name}", label=name)
            save_state(sf, key=key, id=mid, ts=time.time(), kind="meta", name=name)
            done[key] = {"key": key, "id": mid}
        for rel, d, files in groups:
            marker_key = "dir:" + rel
            if rel and marker_key not in done:
                if not yes:
                    log(f"将发送目录标记: {DIR_MARKER.format(path=rel)}")
                mid = await send_text(clients[0], ent, DIR_MARKER.format(path=rel))
                save_state(sf, key=marker_key, id=mid, ts=time.time(), kind="text", text=rel)
                done[marker_key] = {"key": marker_key, "id": mid}
                await pin_message(clients[0], ent, mid)
            pending = []
            for name in files:
                relpath = os.path.join(rel, name) if rel else name
                p = os.path.join(d, name)
                size = os.path.getsize(p)
                if size > LIMIT:
                    total_parts = -(-size // LIMIT)
                    need = [i + 1 for i in range(total_parts) if f"part:{relpath}:{i + 1}" not in done]
                    if not need:
                        log(f"{relpath} 已全部分卷上传，跳过")
                        prog.file_done(relpath, size, None)
                        continue
                    log(f"{relpath} {human(size)} 超过上限，分 {total_parts} 卷（待传 {len(need)}）")
                    pending.append({"relpath": relpath, "path": p, "name": name,
                                    "size": size, "parts": total_parts})
                else:
                    key = "file:" + relpath
                    if key in done:
                        log(f"{relpath} 已上传，跳过")
                        prog.file_done(relpath, size, None)
                        continue
                    pending.append({"relpath": relpath, "path": p, "name": name,
                                    "size": size, "parts": 1})
            if not pending:
                continue
            if ALBUM_SIZE >= 2:
                merged = []
                cur = []
                for item in pending:
                    if item["parts"] == 1:
                        cur.append(item)
                        if len(cur) >= ALBUM_SIZE:
                            merged.append({"album": cur})
                            cur = []
                    else:
                        if cur:
                            merged.append({"album": cur})
                            cur = []
                        merged.append(item)
                if cur:
                    merged.append({"album": cur})
                pending = []
                for item in merged:
                    if "album" in item and len(item["album"]) == 1:
                        pending.append(item["album"][0])
                    else:
                        pending.append(item)
            workers = max(1, min(parallel, len(clients)))
            queue = asyncio.Queue()
            for c in clients[:workers]:
                queue.put_nowait(c)

            async def one_album(item, cli):
                """Send one folder batch as a single Telegram media album."""
                items = item["album"]
                for it in items:
                    prog.file_start(it["relpath"], it["size"])
                ft0 = time.time()
                try:
                    msgs = await cli.send_file(
                        ent, [it["path"] for it in items],
                        force_document=FORCE_DOCUMENT, reply_to=TOPIC_ID)
                    if not isinstance(msgs, (list, tuple)):
                        msgs = [msgs]
                    if len(msgs) != len(items):
                        raise RuntimeError(f"相册返回 {len(msgs)} 条，期望 {len(items)} 条")
                    async with state_lock:
                        for it, msg in zip(items, msgs):
                            save_state(sf, key="file:" + it["relpath"], id=msg.id,
                                       ts=time.time(), kind="file", path=it["relpath"],
                                       size=it["size"], album=len(items))
                            done["file:" + it["relpath"]] = {"key": "file:" + it["relpath"]}
                            log(f"{it['relpath']} {human(it['size'])}  mid={msg.id}")
                    for it in items:
                        prog.file_done(it["relpath"], it["size"], time.time() - ft0)
                except Exception:
                    for it in items:
                        prog.file_failed(it["relpath"])
                    raise

            async def one(item):
                nonlocal parts_sent, failed
                cli = await queue.get()
                if "album" in item:
                    try:
                        await one_album(item, cli)
                    except Exception as e:
                        failed += 1
                        label = item["album"][0]["relpath"]
                        log(f"✘ {label} 等 {len(item['album'])} 个文件组上传失败：{type(e).__name__}: {str(e)[:120]}")
                    finally:
                        queue.put_nowait(cli)
                    return
                relpath = item["relpath"]
                prog.file_start(relpath, item["size"])
                ft0 = time.time()
                try:
                    if item["parts"] > 1:
                        outs = []
                        tmpdir = os.path.join(PART_DIR, re.sub(r"[^0-9A-Za-z_.-]", "_", relpath))
                        try:
                            async with big_lock:
                                outs = split_parts(item["path"], tmpdir)
                                part_base = 0
                                for part_path, part_name, i, total in outs:
                                    key = f"part:{relpath}:{i}"
                                    if key in done:
                                        part_base += os.path.getsize(part_path)
                                        continue
                                    mid = await send_part_parallel(
                                        [cli], ent, part_path, part_name,
                                        caption=f"{relpath} 分卷 {i}/{total}",
                                        progress=prog, base=part_base, label=relpath)
                                    async with state_lock:
                                        save_state(sf, key=key, id=mid, ts=time.time(), kind="file",
                                                   path=relpath, part=i, size=os.path.getsize(part_path))
                                        done[key] = {"key": key}
                                    parts_sent += 1
                                    part_base += os.path.getsize(part_path)
                                    log(f"  ✔ {part_name}  mid={mid}")
                        finally:
                            for part_path, *_ in outs:
                                try:
                                    os.remove(part_path)
                                except OSError:
                                    pass
                            if outs:
                                shutil.rmtree(os.path.dirname(outs[0][0]), ignore_errors=True)
                    else:
                        mid = await send_part_parallel([cli], ent, item["path"], item["name"],
                                                       progress=prog, label=relpath)
                        async with state_lock:
                            save_state(sf, key="file:" + relpath, id=mid, ts=time.time(),
                                       kind="file", path=relpath, size=item["size"])
                            done["file:" + relpath] = {"key": "file:" + relpath}
                        log(f"{relpath} {human(item['size'])}  mid={mid}")
                    prog.file_done(relpath, item["size"], time.time() - ft0)
                except Exception as e:
                    failed += 1
                    log(f"✘ {relpath} 上传失败：{type(e).__name__}: {str(e)[:120]}")
                    prog.file_failed(relpath)
                finally:
                    queue.put_nowait(cli)

            await asyncio.gather(*[asyncio.create_task(one(item)) for item in pending])
    prog.close()
    if failed:
        log(f"结束：{total_files} 个文件，失败 {failed} 个，新增分卷 {parts_sent} 个，"
            f"耗时 {(time.time() - t0) / 60:.1f} 分钟（重跑同一命令会只补失败项）")
    else:
        log(f"全部完成：{total_files} 个文件，新增分卷 {parts_sent} 个，耗时 {(time.time() - t0) / 60:.1f} 分钟")


# ------------------------------ main ------------------------------

TOPIC_ID = None


def parse_args():
    ap = argparse.ArgumentParser(description="Telegram 按目录结构批量上传（MTProto）")
    ap.add_argument("src_pos", nargs="?", help="源文件或目录（等同 --src）")
    ap.add_argument("--src", default=SRC, help="源文件或目录")
    ap.add_argument("--file", help="直接上传单个文件（等同 --src 指向文件）")
    ap.add_argument("--chat", default=CHAT, help="目标对话：@name / t.me 链接 / -100xxxx")
    ap.add_argument("--topic", default=TOPIC, help="论坛话题 id（留空=普通会话）")
    ap.add_argument("--tree", action="store_true", help="只打印目录树，不上传")
    ap.add_argument("--tree-file", default=TREE_FILE, help="目录树保存到文件（.md）")
    ap.add_argument("--dry-run", action="store_true", help="扫描并打印统计，不上传")
    ap.add_argument("--yes", "-y", action="store_true", help="跳过确认提示")
    ap.add_argument("--login", action="store_true", help="强制重新登录（旧 session 备份）")
    ap.add_argument("--limit", type=int, default=LIMIT, help="单文件上限字节数，超出分卷（默认 1.9GiB）")
    ap.add_argument("--conns", type=int, default=None, help="连接池大小（默认 6；只给 --proxies 时=代理数；多文件并发/大文件分块共用）")
    ap.add_argument("--parallel", type=int, default=None, help="多文件并发数（默认：有 --proxies 时=代理数，否则 1；1=顺序上传）")
    ap.add_argument("--album-size", type=int, default=ALBUM_SIZE,
                    help="同目录文件组（相册）每组文件数：2-10 启用，0/1 关闭（默认 10）")
    ap.add_argument("--proxies", default=None, help="多代理池：换行/分号分隔，支持 host:port:secret[:sni]、t.me/proxy 链接、socks5://、http://")
    ap.add_argument("--as-media", action="store_true", help="允许 Telegram 转码/压缩（默认按原文件发送）")
    ap.add_argument("--resume", action="store_true", help="从上传记录续传（默认行为）")
    ap.add_argument("--no-tree-upload", action="store_true", help="不先上传目录树 .md（默认先传）")
    ap.add_argument("--no-manifest", action="store_true", help="不先上传清单 .csv（默认先传）")
    ap.add_argument("--no-pin", action="store_true", help="目录标记不自动置顶（默认置顶）")
    ap.add_argument("--shutdown", action="store_true", help="全部完成后自动关机（默认不关）")
    ap.add_argument("--shutdown-delay", type=int, default=SHUTDOWN_DELAY,
                    help="关机倒计时秒数（默认 60；窗口内可取消）")
    return ap.parse_args()


async def amain():
    global TOPIC_ID, LIMIT, FORCE_DOCUMENT, CONNS, PARALLEL, PROXIES, TREE_UPLOAD, MANIFEST_UPLOAD, PIN_MARKERS, SHUTDOWN, SHUTDOWN_DELAY, ALBUM_SIZE
    args = parse_args()
    if args.album_size and args.album_size not in (0, 1) and not 2 <= args.album_size <= 10:
        die("--album-size 必须是 0/1（关闭）或 2-10（Telegram 单相册上限）")
    ALBUM_SIZE = 0 if args.album_size in (0, 1) else int(args.album_size)
    if args.proxies is not None:
        PROXIES = args.proxies
    specs = _parse_proxies(PROXIES)
    if args.conns is not None:
        CONNS = max(1, args.conns)
    elif specs:
        CONNS = max(1, len(specs))
    else:
        CONNS = max(1, CONNS)
    if args.parallel is not None:
        PARALLEL = max(1, args.parallel)
    elif PARALLEL <= 0:
        PARALLEL = len(specs) if specs else 1
    if PARALLEL > CONNS:
        CONNS = PARALLEL
    if specs:
        log(f"代理池: {len(specs)} 个（" + " | ".join(s["desc"] for s in specs) + "）")
    if args.no_tree_upload:
        TREE_UPLOAD = False
    if args.no_manifest:
        MANIFEST_UPLOAD = False
    if args.no_pin:
        PIN_MARKERS = False
    if args.shutdown:
        SHUTDOWN = True
    SHUTDOWN_DELAY = max(0, int(args.shutdown_delay))
    LIMIT = args.limit
    FORCE_DOCUMENT = not args.as_media
    src = args.file or args.src or args.src_pos
    if not src:
        die("请用 --src 或 --file 指定目标文件/目录")
    chat = args.chat
    if chat:
        chat = normalize_chat(chat)
    TOPIC_ID = int(args.topic) if str(args.topic).strip() else None

    groups, total_files, total_bytes = scan(src)
    tree_md, _, _ = render_tree(src, groups)
    tree_path = args.tree_file
    if tree_path:
        dump_tree(tree_md, tree_path)
    if args.tree or not args.tree_file:
        print(tree_md)
    log(f"待上传: {len(groups)} 组 / {total_files} 个文件 / {human(total_bytes)}（{total_bytes} 字节）")
    if args.tree or args.dry_run:
        log("仅展示目录树，未上传")
        return
    if not chat:
        die("请用 --chat 指定目标对话（@username 或 -100xxxx）")
    if not args.yes:
        ans = input("确认开始上传？输入 yes 继续: ").strip().lower()
        if ans != "yes":
            log("已取消")
            return

    require_api()
    client = await connect_or_login(SESSION, force=args.login,
                                    proxy_spec=specs[0] if specs else None)
    pool = await open_pool(client, CONNS, specs)
    try:
        ent = await client.get_entity(chat)
        title = getattr(ent, "title", None) or getattr(ent, "username", None) or chat
        log(f"目标会话: {title}（id={ent.id}）")
        if PARALLEL > 1 or ALBUM_SIZE >= 2:
            await upload_all_parallel(pool, ent, src, groups, total_bytes, STATE_FILE,
                                      yes=args.yes, parallel=max(PARALLEL, 1))
        else:
            await upload_all(pool, ent, src, groups, total_bytes, STATE_FILE, yes=args.yes)
        if SHUTDOWN:
            log(f"传输完成，弹出关机倒计时（{SHUTDOWN_DELAY} 秒，可取消）")
            done_shutdown = await asyncio.to_thread(
                countdown_shutdown,
                SHUTDOWN_DELAY,
                title="上传完成",
                text=f"全部文件已上传完成（{SHUTDOWN_DELAY} 秒后关机）",
                poweroff_command=SHUTDOWN_CMD,
            )
            if done_shutdown:
                log("已执行关机")
            else:
                log("已取消自动关机，机器保持开机")
    finally:
        for c in pool[1:]:
            try:
                await c.disconnect()
            except Exception:
                pass
        await client.disconnect()


def main():
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        die("已中断（重新运行可从上传记录继续）", 130)
    except Exception as e:
        die(f"{type(e).__name__}: {e}", 1)


if __name__ == "__main__":
    main()