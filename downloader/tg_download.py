#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tg_download.py —— 通用 Telegram 批量下载器（MTProto / Telethon）

按话题/会话批量下载媒体文件到本地，自动按上传时的「📁 路径」标记重建目录结构。
可配置账号、目标会话、话题、下载目录、扩展名/大小/日期过滤，支持断点续传。

用法示例：
  python3 tg_download.py --chat -1001234567890 --topic 12345 --dest ./downloads
  python3 tg_download.py --chat me --dest ./saved
  python3 tg_download.py --chat https://t.me/c/1234567890/12345 --dest ./out --dry-run
  python3 tg_download.py --chat @channel --ext mp4 --min-size 100M

依赖：telethon>=1.30；可选 python-socks（SOCKS5）、TelethonFakeTLS+faketls_conn（MTProxy Fake-TLS）。
"""
import argparse
import asyncio
import getpass
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime, timezone

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if os.path.isdir(os.path.join(APP_DIR, "vendor")):
    sys.path.insert(0, os.path.join(APP_DIR, "vendor"))
sys.path.insert(0, APP_DIR)

try:
    from telethon import TelegramClient, functions, types
    from telethon.errors import (
        AuthKeyDuplicatedError, FloodWaitError, PasswordHashInvalidError,
        PhoneCodeExpiredError, PhoneCodeInvalidError, PhoneNumberInvalidError,
        SessionPasswordNeededError,
    )
except ImportError:
    sys.exit("缺少依赖 telethon：pip install telethon（或用内置 vendor/ 的 run.sh 启动）")

# ============================ 配置（命令行 > 环境变量 > config.json > 默认） ============================
CONFIG_PATH = os.environ.get("TG_CONFIG", os.path.join(APP_DIR, "config.json"))


def _load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"[警告] 配置文件读取失败 {CONFIG_PATH}: {e}", file=sys.stderr)
        return {}


CFG = _load_config()


def _cfg(name, key, default=""):
    """环境变量优先，其次 config.json，最后默认值。"""
    if name in os.environ:
        return os.environ[name]
    v = CFG.get(key)
    return str(v) if v is not None else default


def save_config(updates):
    """把若干键写入 config.json（0600）。只写传入的键；值为空则删除该键。"""
    data = _load_config()
    for k, v in updates.items():
        if v is None or v == "":
            data.pop(k, None)
        else:
            data[k] = v
    os.makedirs(os.path.dirname(CONFIG_PATH) or ".", exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
    os.chmod(tmp, 0o600)
    os.replace(tmp, CONFIG_PATH)
    return CONFIG_PATH


def _cfg_dest():
    d = _cfg("TG_DEST", "dest", os.path.join(APP_DIR, "downloads"))
    return os.path.expanduser(d)


API_ID = int(_cfg("TG_API_ID", "api_id", "0") or 0)
API_HASH = _cfg("TG_API_HASH", "api_hash", "")
SESSION = os.path.expanduser(_cfg("TG_SESSION", "session", os.path.join(APP_DIR, "session", "download")))

CHAT = _cfg("TG_CHAT", "chat", "")              # 目标对话：@username、t.me 链接、-100xxxx
TOPIC = _cfg("TG_TOPIC", "topic", "")           # 论坛话题 id（话题根消息 id），留空=整个会话
DEST = _cfg_dest()

# MTProxy / 代理：留空=直连。格式 host:port:secret[:sni]
PROXY = _cfg("TG_PROXY", "proxy", "")
PROXY_HOST = _cfg("TG_PROXY_HOST", "proxy_host", "")
PROXY_PORT = int(_cfg("TG_PROXY_PORT", "proxy_port", "0") or 0)
PROXY_SECRET = _cfg("TG_PROXY_SECRET", "proxy_secret", "")
PROXY_SNI = _cfg("TG_PROXY_SNI", "sni", "www.microsoft.com")
SOCKS = _cfg("TG_SOCKS", "socks", "")
PROXIES = _cfg("TG_PROXIES", "proxies", "")          # 多代理池：换行/分号分隔
CONNS = int(_cfg("TG_CONNS", "conns", "4") or 4)      # 连接池大小（大文件分块/多文件并发共用）
PARALLEL = int(_cfg("TG_PARALLEL", "parallel", "0") or 0)  # 多文件并发数；0=自动（有代理池时=代理数）
PIECE = int(_cfg("TG_PIECE", "piece", str(1024 * 1024)))  # 并行分块大小
BIG_THRESHOLD = int(_cfg("TG_BIG_THRESHOLD", "big_threshold", str(20 * 1024 * 1024)))
PHONE = _cfg("TG_PHONE", "phone", "")

EXT_FILTER = os.environ.get("TG_EXT", "")        # 只下载这些扩展名，逗号分隔，如 jpg,mp4；留空=全部媒体
MIN_SIZE = int(os.environ.get("TG_MIN_SIZE", "0"))
MAX_SIZE = int(os.environ.get("TG_MAX_SIZE", "0"))  # 0=不限
SINCE = os.environ.get("TG_SINCE", "")          # YYYY-MM-DD [HH:MM[:SS]]，含）
UNTIL = os.environ.get("TG_UNTIL", "")          # YYYY-MM-DD [HH:MM[:SS]]，含
LIMIT = int(os.environ.get("TG_LIMIT", "0"))    # 最多下载多少个文件，0=不限
MIN_ID = int(os.environ.get("TG_MIN_ID", "0") or 0)   # 消息 id 下限（含）
MAX_ID = int(os.environ.get("TG_MAX_ID", "0") or 0)   # 消息 id 上限（含）
IDS = os.environ.get("TG_IDS", "")              # 精确消息 id/区间，如 100-200,305
SHOW_IDS = os.environ.get("TG_SHOW_IDS", "0") not in ("0", "false", "no")  # 清单里显示消息 id
SAVE_TEXT = os.environ.get("TG_SAVE_TEXT", "0") not in ("0", "false", "no")
FLAT = os.environ.get("TG_FLAT", "0") not in ("0", "false", "no")          # 忽略 📁 标记，全部平铺
ALL_TOPICS = os.environ.get("TG_ALL_TOPICS", "0") not in ("0", "false", "no")
TOPIC_DIRS = os.environ.get("TG_TOPIC_DIRS", "1") not in ("0", "false", "no")
RETRY = int(os.environ.get("TG_RETRY", "5"))
RETRY_WAIT = int(os.environ.get("TG_RETRY_WAIT", "8"))
CONNECT_RETRIES = int(os.environ.get("TG_CONNECT_RETRIES", "6"))
CONNECT_WAIT = int(os.environ.get("TG_CONNECT_WAIT", "10"))
CHUNK = int(os.environ.get("TG_CHUNK", str(512 * 1024)))
DIR_MARKER = "📁"
INVENTORY_FILE = os.environ.get("TG_TREE_FILE", "")
TREE_EXPORT = os.environ.get("TG_TREE", "1") not in ("0", "false", "no")          # 下载前默认导出目录树
MANIFEST_EXPORT = os.environ.get("TG_MANIFEST", "1") not in ("0", "false", "no")  # 下载前默认导出清单
SHUTDOWN = os.environ.get("TG_SHUTDOWN", "0") not in ("0", "false", "no")        # 完成后自动关机
SHUTDOWN_DELAY = int(os.environ.get("TG_SHUTDOWN_DELAY", "30"))
SHUTDOWN_CMD = os.environ.get("TG_SHUTDOWN_CMD", "systemctl poweroff")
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
            "  2) 运行 ./run.sh --setup 写入 config.json，或设置 TG_API_ID / TG_API_HASH")


def proxy_from_input(txt):
    """把用户输入的代理转成配置字典。支持：
    - t.me/proxy?server=..&port=..&secret=..（含 sni 参数）
    - host:port:secret[:sni]
    - socks5://user:pass@host:port
    """
    from urllib.parse import parse_qs, unquote, urlparse
    txt = (txt or "").strip()
    if not txt:
        return {}
    if "proxy?server=" in txt or txt.startswith("tg://proxy"):
        q = parse_qs(txt.split("?", 1)[-1])
        server = unquote(q.get("server", [""])[0])
        port = q.get("port", [""])[0]
        secret = q.get("secret", [""])[0]
        if not (server and port and secret):
            die("代理链接缺少 server/port/secret 参数")
        sni = q.get("sni", [""])[0] or PROXY_SNI
        return {"proxy": f"{server}:{port}:{secret}:{sni}"}
    if txt.startswith("socks5://") or txt.startswith("socks://"):
        u = urlparse(txt)
        if not (u.hostname and u.port):
            die("SOCKS 地址应为 socks5://user:pass@host:port")
        auth = f":{unquote(u.username)}:{unquote(u.password)}" if u.username else ""
        return {"socks": f"{u.hostname}:{u.port}{auth}"}
    if txt.count(":") >= 2:
        return {"proxy": txt}
    die("代理格式无法识别：请粘贴 t.me/proxy 链接，或 host:port:secret[:sni]，或 socks5://host:port")


def setup_wizard():
    """交互式配置向导：输入后写入 config.json，下次自动读取。"""
    def ask(label, cur, secret_output=False):
        shown = cur if cur else "未设置"
        v = input(f"{label}（回车保留 {shown}）: ").strip()
        return v if v else cur

    cur = _load_config()
    log(f"配置文件: {CONFIG_PATH}")
    chat = ask("目标会话（@name / t.me 链接 / -100xxxx / me）", str(cur.get("chat", "")))
    if not chat:
        die("目标会话不能为空")
    topic = ask("话题 id（论坛话题根消息 id，留空=整个会话）", str(cur.get("topic", "")))
    dest = ask("下载目录", str(cur.get("dest", "")))
    proxy_txt = ask("单代理：粘贴 t.me/proxy 链接 / host:port:secret[:sni] / socks5://…（留空=直连）",
                    str(cur.get("proxy", "")))
    proxies_txt = ask("多代理池：每行或分号分隔一个代理，填了就忽略上面的单代理（留空=不用）",
                      str(cur.get("proxies", "")))
    conns_s = ask("连接池大小（大文件分块 / 多文件并发共用，1=单连接）", str(cur.get("conns", CONNS)))
    parallel_s = ask("同时下载的文件数（1=顺序；留空=有代理池时等于代理数）", str(cur.get("parallel", PARALLEL) or ""))
    phone = ask("手机号（登录用，含区号）", str(cur.get("phone", PHONE)))

    updates = {"chat": chat, "topic": topic, "dest": dest, "phone": phone}
    try:
        conns = int(conns_s)
    except ValueError:
        conns = CONNS
    updates["conns"] = conns
    try:
        updates["parallel"] = max(1, int(parallel_s)) if parallel_s else 0
    except ValueError:
        updates["parallel"] = 0
    updates["proxies"] = proxies_txt
    if proxy_txt != str(cur.get("proxy", "")) or proxy_txt.startswith("socks"):
        got = proxy_from_input(proxy_txt)
        updates["proxy"] = got.get("proxy", "")
        updates["socks"] = got.get("socks", "")
    save_config(updates)
    log(f"已保存到 {CONFIG_PATH}（权限 600），下次启动自动读取")


def human(n):
    if n is None:
        return "?"
    if n < 0:
        return "-" + human(-n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{n}B"
        n /= 1024


def parse_size(s):
    """'100M'/'1.5G'/字节数 → int。"""
    if isinstance(s, int):
        return s
    t = str(s).strip().upper()
    m = re.fullmatch(r"([0-9.]+)\s*([KMGT]?)(?:I?B)?", t)
    if not m:
        die(f"无法识别的体积: {s}（示例 100M、1.5G、500000000）")
    v = float(m.group(1))
    unit = m.group(2)
    mul = {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}[unit]
    return int(v * mul)


def fmt_eta(sec):
    sec = int(sec)
    if sec <= 0:
        return "--"
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m{sec % 60:02d}s"
    return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"


# ------------------------------ 路径安全 ------------------------------

_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_component(name, fallback="_"):
    name = _BAD.sub("_", str(name)).strip().rstrip(".").strip()
    if not name or name in (".", ".."):
        name = fallback
    if name.split(".")[0].upper() in _RESERVED:
        name = "_" + name
    return name[:180]


def safe_relpath(path):
    parts = []
    for p in str(path).replace("\\", "/").split("/"):
        p = p.strip()
        if p and p not in (".", ".."):
            parts.append(safe_component(p))
    return os.path.join(*parts) if parts else ""


def marker_path(text):
    """从「📁 相对/路径」消息里取出路径；不是标记返回 None。"""
    t = (text or "").strip()
    if not t.startswith(DIR_MARKER):
        return None
    rest = t[len(DIR_MARKER):].strip()
    return safe_relpath(rest) if rest else ""


# ------------------------------ 登录 / 连接 ------------------------------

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
    kwargs = dict(connection_retries=2, timeout=60, request_retries=3,
                  device_model="tg_download", system_version="Python")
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


async def manual_login(client):
    if not sys.stdin.isatty():
        die("session 未授权，且当前不是交互终端，无法输入验证码。\n"
            "  解决：在终端里首次运行并完成登录（会生成 session/download.session），"
            "或把已登录的 session 放到该路径 / 用 TG_SESSION 指定")
    default_phone = PHONE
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
    try:
        save_config({"phone": phone})
        log(f"手机号已保存到 {CONFIG_PATH}")
    except Exception as e:
        log(f"保存配置失败（不影响下载）：{e}")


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
            log(f"{wait} 秒后重试……（网络或代理不稳时可稍后再试，已下载的文件会自动跳过）")
            await asyncio.sleep(wait)
    die(f"连接 Telegram 失败：{type(last).__name__}: {last}\n"
        "  排查：1) 代理是否可用（MTProxy 可能临时限流/失效）2) 换网络或换节点 3) 稍后重跑，命令不变即可续传")


# ------------------------------ 终端进度 ------------------------------

class Progress:
    """两行动态区：第 1 行当前文件（独立行），第 2 行进度条（单行覆盖刷新）。"""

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

    def file_done(self, name, size, secs=None):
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
    """多文件并发时的一行聚合进度：总文件/总字节/实时速度/ETA/活跃文件数。"""

    def __init__(self, total_files, total_bytes, tty=None):
        self.total_files = max(total_files, 1)
        self.total_bytes = max(total_bytes, 1)
        self.files_done = 0
        self.bytes_done = 0
        self.failed = 0
        self.active = {}          # name -> [cur, total]
        self.t0 = time.time()
        self.speed = 0.0
        self.last_t = self.t0
        self.last_b = 0
        self.last_draw = 0.0
        self.tty = sys.stdout.isatty() if tty is None else tty
        self._drawn = False
        global ACTIVE_PROG
        ACTIVE_PROG = self

    def _width(self):
        return shutil.get_terminal_size((100, 24)).columns

    def _done_bytes(self):
        return self.bytes_done + sum(v[0] for v in self.active.values())

    def _suffix(self):
        done = self._done_bytes()
        el = max(time.time() - self.t0, 0.001)
        sp = self.speed or done / el
        left = max(self.total_bytes - done, 0)
        return sp, (left / sp if sp > 0 else 0)

    def _line(self):
        done = self._done_bytes()
        pct = min(done / self.total_bytes * 100, 100.0)
        cols = self._width()
        sp, eta = self._suffix()
        head = f"[{self.files_done}/{self.total_files}] {pct:5.1f}%"
        mid = f"{human(done)}/{human(self.total_bytes)}  {human(sp)}/s  剩余 {fmt_eta(eta)}  并发 {len(self.active)}"
        bar_w = max(min(cols - len(head) - len(mid) - 8, 24), 8)
        filled = int(bar_w * pct / 100)
        bar = "█" * filled + "░" * (bar_w - filled)
        return (f"{head} |{bar}| {mid}")[:cols]

    def _draw(self):
        if not self.tty:
            return
        sys.stdout.write("\r\033[K" + self._line())
        sys.stdout.flush()
        self._drawn = True

    def clear_lines(self):
        if self.tty and self._drawn:
            sys.stdout.write("\r\033[K")
            sys.stdout.flush()
            self._drawn = False

    def after_log(self):
        if self.tty:
            self._draw()

    def file_start(self, name, size):
        self.active[name] = [0, max(int(size or 0), 0)]
        if self.tty:
            self._draw()
        self.last_draw = time.time()

    def update(self, cur, tot, name=""):
        if name:
            self.active[name] = [cur, tot]
        now = time.time()
        if now - self.last_t >= 1.0:
            done = self._done_bytes()
            inst = max((done - self.last_b) / (now - self.last_t), 0.0)
            self.speed = inst if self.speed <= 0 else self.speed * 0.7 + inst * 0.3
            self.last_t, self.last_b = now, done
        if self.tty:
            if now - self.last_draw >= 0.2:
                self._draw()
                self.last_draw = now
        elif now - self.last_draw >= 5.0:
            print(self._line(), flush=True)
            self.last_draw = now

    def file_done(self, name, size, secs=None):
        self.active.pop(name, None)
        self.files_done += 1
        self.bytes_done += size
        self.clear_lines()
        extra = f"  {secs:.1f}s  {human(size / secs) if secs else ''}/s" if secs else ""
        print(f"✔ [{self.files_done}/{self.total_files}] {name}  {human(size)}{extra}", flush=True)
        self.last_draw = 0.0
        if self.tty:
            self._draw()

    def file_failed(self, name):
        self.active.pop(name, None)
        self.failed += 1
        self.clear_lines()
        print(f"✘ {name} 下载失败（下次重跑会重试）", flush=True)
        self.last_draw = 0.0
        if self.tty:
            self._draw()

    def close(self):
        global ACTIVE_PROG
        self.clear_lines()
        ACTIVE_PROG = None


# ------------------------------ 会话 / 消息解析 ------------------------------

def normalize_chat(chat, topic=""):
    """t.me 链接归一化；链接尾部的数字识别为话题/消息 id。
    https://t.me/c/1234567890/12345 → (-1001234567890, "12345")"""
    c = str(chat).strip()
    m = re.match(r"^(?:https?://)?t\.me/(?:c/)?([^/\s]+)(?:/(\d+))?", c)
    if m:
        tail, msgid = m.group(1), m.group(2)
        chat_out = int("-100" + tail) if tail.isdigit() else "@" + tail
        if msgid and not topic:
            topic = msgid
            log(f"已从链接解析出话题/消息 id: {topic}（如不对可用 --topic 覆盖）")
        return chat_out, topic
    return (int(c) if c.lstrip("-").isdigit() else c), topic


async def resolve_entity(client, chat):
    try:
        return await client.get_entity(chat)
    except Exception as e:
        die(f"找不到会话 {chat}：{type(e).__name__}: {e}\n"
            "  确认账号已加入该群/频道；私有群可用 -100xxxx 或 t.me/c 链接")


LOCAL_TZ = datetime.now().astimezone().tzinfo or timezone.utc


def _date_bound(s, end=False):
    """解析时间边界。支持 YYYY-MM-DD、YYYY-MM-DD HH:MM[:SS]、ISO（可带 +08:00/Z）。
    不带时区按本机时区解释；只写日期时，起始=当天 00:00:00，结束=当天 23:59:59.999999。"""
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
    """把 '100-200,305' 展开成 id 集合；空串返回 None。"""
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


def real_media(msg):
    """有真实文件/图片就返回 True；网页预览里的图片也能下（download_media 会取最大尺寸）。"""
    return bool(msg.document or msg.photo)


def media_size(msg):
    if not real_media(msg):
        return None
    f = getattr(msg, "file", None)
    return getattr(f, "size", None) if f else None


def media_name(msg, idx):
    f = getattr(msg, "file", None)
    name = getattr(f, "name", None) if f else None
    if name:
        return name
    ext = (getattr(f, "ext", None) or "").lstrip(".") if f else ""
    if not ext:
        if msg.photo:
            ext = "jpg"
        elif msg.video:
            ext = "mp4"
        elif msg.audio:
            ext = "mp3"
        else:
            ext = "bin"
    return f"{msg.date:%Y%m%d_%H%M%S}_{msg.id}.{ext}"


def want(msg):
    """返回 (kind, size)：kind = media/text/None。"""
    if real_media(msg):
        return "media", media_size(msg)
    if SAVE_TEXT and (msg.message or "").strip() and marker_path(msg.message) is None:
        return "text", len(msg.message.encode("utf-8"))
    return None, None


def size_ok(size):
    if size is None:
        return True
    if MIN_SIZE and size < MIN_SIZE:
        return False
    if MAX_SIZE and size > MAX_SIZE:
        return False
    return True


def ext_ok(name):
    if not EXT_FILTER:
        return True
    wanted = {e.strip().lower().lstrip(".") for e in EXT_FILTER.split(",") if e.strip()}
    return os.path.splitext(name)[1].lower().lstrip(".") in wanted


def unique_path(path, size, msg_id):
    """已存在同名且大小一致 → 返回 None 表示跳过；否则加 (id) 去重。"""
    if not os.path.exists(path):
        return path
    try:
        if size is not None and os.path.getsize(path) == size:
            return None
    except OSError:
        pass
    stem, ext = os.path.splitext(path)
    cand = f"{stem} ({msg_id}){ext}"
    n = 2
    while os.path.exists(cand):
        cand = f"{stem} ({msg_id}-{n}){ext}"
        n += 1
    return cand


async def list_topics(client, entity):
    """枚举论坛话题，返回 [(topic_id, title)]。"""
    topics = []
    offset_topic = 0
    while True:
        res = await client(functions.channels.GetForumTopicsRequest(
            channel=entity, offset_date=None, offset_id=0, offset_topic=offset_topic, limit=100))
        batch = list(res.topics)
        topics.extend((t.id, getattr(t, "title", str(t.id))) for t in batch)
        if len(batch) < 100:
            break
        offset_topic = batch[-1].id
    return topics


async def collect(source, ent, topic, all_topics):
    """收集待下载消息：[(folder_base, folder_rel, msg)]，以及 (files,total_bytes)。"""
    items = []
    since, until = _date_bound(SINCE), _date_bound(UNTIL, end=True)
    id_set = parse_ids(IDS)
    topic_list = []
    if all_topics:
        if not getattr(ent, "forum", False):
            die("该会话不是论坛（没有话题），不能使用 --all-topics")
        topic_list = await list_topics(source, ent)
        log(f"论坛话题: {len(topic_list)} 个")
    elif topic:
        topic_list = [(int(topic), str(topic))]

    def iter_for(tid):
        kw = dict(reverse=True, wait_time=1)
        if tid:
            kw["reply_to"] = int(tid)
        return source.iter_messages(ent, **kw)

    if all_topics:
        iterator = [(tid, (safe_component(title, str(tid)) if TOPIC_DIRS else ""), iter_for(tid if tid != 1 else None))
                    for tid, title in topic_list]
    elif topic:
        iterator = [(int(topic), "", iter_for(int(topic)))]
    else:
        iterator = [(None, "", iter_for(None))]

    for iter_tid, base, it in iterator:
        async for msg in it:
            if MAX_ID and msg.id > MAX_ID:
                continue
            if MIN_ID and msg.id < MIN_ID:
                break
            if id_set and msg.id not in id_set:
                continue
            if iter_tid == 1 and getattr(getattr(msg, "reply_to", None), "reply_to_msg_id", None):
                continue  # 论坛「General」只收不属于其他话题的消息
            if until and msg.date > until:
                break
            if since and msg.date < since:
                continue
            mp = marker_path(msg.message)
            if mp is not None:
                items.append(("marker", os.path.join(base, mp) if base else mp, msg))
                continue
            kind, size = want(msg)
            if not kind:
                continue
            name = media_name(msg, len(items)) if kind == "media" else f"{msg.date:%Y%m%d_%H%M%S}_{msg.id}.txt"
            if kind == "media" and not ext_ok(name):
                continue
            if not size_ok(size):
                continue
            items.append(("item", name, msg))
    return items


def build_plan(items):
    """按标记把消息映射到目录，返回 [(relpath, msg, kind, size)] 与统计。"""
    cur = ""
    plan = []
    total = 0
    for kind, val, msg in items:
        if kind == "marker":
            cur = val
            continue
        if isinstance(val, str) and kind == "item":
            name = safe_component(val, f"file_{msg.id}")
        else:
            name = safe_component(str(val), f"file_{msg.id}")
        rel = os.path.join(cur, name) if cur else name
        size = media_size(msg) if kind == "item" and (msg.document or msg.photo) else None
        if kind == "item" and size is None and SAVE_TEXT and (msg.message or "").strip():
            size = len(msg.message.encode("utf-8"))
        plan.append((rel, msg, kind, size))
        total += size or 0
        if LIMIT and len(plan) >= LIMIT:
            break
    return plan, total


def render_inventory(plan, dest, show_ids=False):
    groups = {}
    for rel, msg, kind, size in plan:
        groups.setdefault(os.path.dirname(rel), []).append((os.path.basename(rel), size, msg.id))
    lines = ["# Telegram 下载清单", "", f"- 目标目录: {dest}", f"- 文件数: {len(plan)}",
             f"- 总体积: {human(sum((s or 0) for _, _, _, s in plan))}", ""]
    for d in sorted(groups):
        lines.append(f"## {d or '(根目录)'}")
        lines.append("")
        for name, size, mid in groups[d]:
            tag = f"  (id={mid})" if show_ids else ""
            lines.append((f"- {name}  {human(size)}" if size is not None else f"- {name}") + tag)
        lines.append("")
    return "\n".join(lines)


def dump_inventory(text, path):
    if not path:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    log(f"下载清单已保存: {path}")


def render_manifest(plan):
    """清单 CSV：相对路径/字节/大小/消息 id/类型。"""
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["相对路径", "字节", "大小", "消息id", "类型"])
    for rel, msg, kind, size in plan:
        w.writerow([rel, size if size is not None else "", human(size) if size is not None else "",
                    msg.id, "文本" if kind == "text" else "媒体"])
    return buf.getvalue()


def dump_manifest(text, path):
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    log(f"文件清单已保存: {path}")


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


# ------------------------------ 下载 ------------------------------

class _CdnRedirect(Exception):
    pass


def export_session_string(client):
    from telethon.sessions import StringSession
    sess = client.session
    ss = StringSession()
    ss.set_dc(sess.dc_id, sess.server_address, sess.port)
    ss.auth_key = sess.auth_key
    return ss.save()


def make_client_from_session(session_str, proxy_spec=None):
    from telethon.sessions import StringSession
    kwargs, _ = _client_kwargs(proxy_spec)
    return TelegramClient(StringSession(session_str), API_ID, API_HASH, **kwargs)


async def open_pool(main, conns, proxy_specs=None):
    """在主连接之外再开 conns-1 条连接；每条连接按代理池轮询绑定一个代理。"""
    proxy_specs = proxy_specs or []
    n = max(conns, len(proxy_specs) or 1)
    if n <= 1:
        return [main]
    try:
        ss = export_session_string(main)
    except Exception as e:
        log(f"无法导出 session，改用单连接：{type(e).__name__}: {e}")
        return [main]
    extra = []
    pool_specs = [proxy_specs[0]["desc"] if proxy_specs else "默认"]
    for i in range(n - 1):
        spec = proxy_specs[(i + 1) % len(proxy_specs)] if proxy_specs else None
        try:
            c = make_client_from_session(ss, proxy_spec=spec)
            await c.connect()
            if not await c.is_user_authorized():
                raise RuntimeError("附加连接未授权")
            extra.append(c)
            pool_specs.append(spec["desc"] if spec else "默认")
        except Exception as e:
            log(f"附加连接 {i + 2} 失败（将用现有 {len(extra) + 1} 条）：{type(e).__name__}: {str(e)[:80]}")
            continue
    log(f"并发连接: {1 + len(extra)} 条（" + " | ".join(pool_specs) + "）")
    return [main] + extra


def _document_location(doc):
    return types.InputDocumentFileLocation(
        id=doc.id, access_hash=doc.access_hash,
        file_reference=doc.file_reference or b"", thumb_size="")


async def download_parallel(clients, msg, path, prog, label):
    """多连接分块下载（仅文档），成功返回字节数；失败抛异常由调用方回退单连接。"""
    doc = msg.document
    size = doc.size
    if not size:
        raise ValueError("文件大小未知")
    parts = (size + PIECE - 1) // PIECE
    location = _document_location(doc)
    tmp = path + ".part"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    os.ftruncate(fd, size)
    next_idx = 0
    done = 0
    lock = asyncio.Lock()

    async def worker(c):
        nonlocal next_idx, done
        while True:
            async with lock:
                i = next_idx
                next_idx += 1
            if i >= parts:
                return
            off = i * PIECE
            limit = min(PIECE, size - off)
            last = None
            for attempt in range(1, RETRY + 1):
                try:
                    res = await c(functions.upload.GetFileRequest(location=location, offset=off, limit=limit))
                    if isinstance(res, types.upload.FileCdnRedirect):
                        raise _CdnRedirect("CDN 重定向")
                    data = res.bytes
                    if not data:
                        raise IOError("返回空数据")
                    if len(data) != limit:
                        raise IOError(f"分块长度不符：{len(data)}/{limit}（offset={off}）")
                    n = os.pwrite(fd, data, off)
                    if n != len(data):
                        raise IOError(f"写入不完整：{n}/{len(data)}（offset={off}）")
                    async with lock:
                        done += len(data)
                        prog.update(done, size, label)
                    last = None
                    break
                except FloodWaitError as e:
                    last = e
                    await asyncio.sleep(e.seconds + 1)
                except Exception as e:
                    last = e
                    if attempt < RETRY:
                        await asyncio.sleep(min(2 * attempt, 8))
            if last is not None:
                raise last

    try:
        results = await asyncio.gather(*[worker(c) for c in clients], return_exceptions=True)
        for r in results:
            if isinstance(r, BaseException):
                raise r
        os.close(fd)
        fd = -1
        if done != size:
            raise IOError(f"数据不足：{done}/{size}")
        if os.path.getsize(tmp) != size:
            raise IOError(f"大小不符：{os.path.getsize(tmp)}/{size}")
        os.replace(tmp, path)
        try:
            os.utime(path, (msg.date.timestamp(), msg.date.timestamp()))
        except OSError:
            pass
        return size
    finally:
        if fd >= 0:
            os.close(fd)


async def download_one(client, msg, path, prog, label, clients=None):
    size = media_size(msg) or 0
    tmp = path + ".part"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    if clients and len(clients) > 1 and msg.document and size >= BIG_THRESHOLD:
        try:
            return await download_parallel(clients, msg, path, prog, label)
        except Exception as e:
            log(f"  并行下载失败，回退单连接：{type(e).__name__}: {str(e)[:100]}")
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            prog.update(0, size, label)
    attempt = 0
    while True:
        done = 0
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
            def _cb(cur, tot):
                nonlocal done
                done = cur
                prog.update(cur, tot or size, label)

            await client.download_media(msg, file=tmp, progress_callback=_cb)
            done = os.path.getsize(tmp)
            os.replace(tmp, path)
            try:
                os.utime(path, (msg.date.timestamp(), msg.date.timestamp()))
            except OSError:
                pass
            return done
        except FloodWaitError as e:
            attempt += 1
            log(f"  限流，等待 {e.seconds}s 后重试（{attempt}/{RETRY}）")
            await asyncio.sleep(e.seconds + 2)
            if attempt >= RETRY:
                raise
        except Exception:
            attempt += 1
            if attempt >= RETRY:
                raise
            e = sys.exc_info()[1]
            log(f"  下载失败（{attempt}/{RETRY}）{type(e).__name__}: {str(e)[:100]}，{RETRY_WAIT * attempt}s 后重试: {path}")
            await asyncio.sleep(RETRY_WAIT * attempt)
        finally:
            if attempt:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass
                prog.update(0, size, label)


async def save_text(msg, path):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(msg.message or "")


async def download_all(client, plan, dest, prog, clients=None):
    skipped = 0
    failed = []
    for idx, (rel, msg, kind, size) in enumerate(plan, 1):
        path = os.path.join(dest, rel)
        if kind == "text":
            if not os.path.exists(path):
                await save_text(msg, path)
            prog.file_done(rel, size or 0, None)
            continue
        target = unique_path(path, size, msg.id)
        if target is None:
            skipped += 1
            prog.file_done(rel, size or 0, None)
            continue
        label = os.path.basename(target)
        prog.begin_file(label, idx, len(plan))
        t0 = time.time()
        try:
            got = await download_one(client, msg, target, prog, label, clients)
        except Exception as e:
            failed.append((rel, f"{type(e).__name__}: {e}"))
            log(f"✘ {rel} 下载失败：{type(e).__name__}: {str(e)[:120]}")
            prog.cur_name = ""
            prog.clear_lines()
            continue
        prog.file_done(rel, got, time.time() - t0)
    return skipped, failed


async def download_all_parallel(clients, plan, dest, prog, parallel=4):
    """多文件并发下载：每个活跃文件独占一条连接/代理；文本与已存在文件先顺序处理。"""
    skipped = 0
    failed = []
    pending = []
    for idx, (rel, msg, kind, size) in enumerate(plan, 1):
        path = os.path.join(dest, rel)
        if kind == "text":
            if not os.path.exists(path):
                await save_text(msg, path)
            prog.file_done(rel, size or 0, None)
            continue
        target = unique_path(path, size, msg.id)
        if target is None:
            skipped += 1
            prog.file_done(rel, size or 0, None)
            continue
        pending.append((idx, rel, msg, kind, size))
    if not pending:
        return skipped, failed

    q = asyncio.Queue()
    for item in pending:
        q.put_nowait(item)

    async def worker(cli):
        nonlocal skipped
        while True:
            try:
                idx, rel, msg, kind, size = q.get_nowait()
            except asyncio.QueueEmpty:
                return
            path = os.path.join(dest, rel)
            target = unique_path(path, size, msg.id)
            if target is None:
                skipped += 1
                prog.file_done(rel, size or 0, None)
                continue
            prog.file_start(rel, size or 0)
            t0 = time.time()
            try:
                got = await download_one(cli, msg, target, prog, rel, clients=None)
            except Exception as e:
                failed.append((rel, f"{type(e).__name__}: {e}"))
                log(f"✘ {rel} 下载失败：{type(e).__name__}: {str(e)[:120]}")
                prog.file_failed(rel)
                continue
            prog.file_done(rel, got, time.time() - t0)

    n = min(max(1, parallel), len(clients))
    log(f"多文件并发: {n} 个文件（{n} 条连接/代理）")
    await asyncio.gather(*[worker(clients[i]) for i in range(n)])
    return skipped, failed


# ------------------------------ 主流程 ------------------------------

def build_args():
    ap = argparse.ArgumentParser(
        description="Telegram 批量下载器：按话题/会话下载媒体，自动重建目录结构，支持断点续传",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""示例:
  ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads
  ./run.sh --chat me --dest ./saved
  ./run.sh --chat https://t.me/c/1234567890/12345 --dest ./out --dry-run
  ./run.sh --chat @channel --ext mp4 --min-size 100M
""")
    ap.add_argument("chat_pos", nargs="?", help="目标会话（也可用 --chat）")
    ap.add_argument("--chat", help="目标会话：@username、t.me 链接、-100xxxxxxxxxx")
    ap.add_argument("--topic", help="论坛话题 id（话题根消息 id）；也可直接给带尾号的 t.me 链接")
    ap.add_argument("--dest", "-d", help="下载目录（默认 ./downloads）")
    ap.add_argument("--ext", help="只下载这些扩展名，逗号分隔：jpg,mp4")
    ap.add_argument("--min-size", help="最小体积，如 100K / 10M / 1G")
    ap.add_argument("--max-size", help="最大体积")
    ap.add_argument("--since", help="起始时间：YYYY-MM-DD 或 'YYYY-MM-DD HH:MM[:SS]'（含，按本机时区）")
    ap.add_argument("--until", help="结束时间：同上（含；只写日期=含当天）")
    ap.add_argument("--min-id", type=int, help="只下载消息 id >= 此值")
    ap.add_argument("--max-id", type=int, help="只下载消息 id <= 此值")
    ap.add_argument("--ids", help="精确消息 id/区间：100-200,305,400-410")
    ap.add_argument("--show-ids", action="store_true", help="清单中显示每条消息的 id（收藏夹查 id 用）")
    ap.add_argument("--limit", type=int, help="最多下载多少个文件，0=不限")
    ap.add_argument("--save-text", action="store_true", help="同时保存普通文本消息为 .txt")
    ap.add_argument("--flat", action="store_true", help="忽略 📁 标记，全部平铺到同一目录")
    ap.add_argument("--all-topics", action="store_true", help="论坛：下载全部话题（按话题标题分目录）")
    ap.add_argument("--no-topic-dirs", action="store_true", help="配合 --all-topics：不建话题标题目录")
    ap.add_argument("--dry-run", "--list", action="store_true", help="只列出将下载的文件和体积，不下载")
    ap.add_argument("--tree-file", help="目录树保存路径（默认 下载目录/目录树.md）")
    ap.add_argument("--no-tree", action="store_true", help="不导出目录树（默认导出）")
    ap.add_argument("--no-manifest", action="store_true", help="不导出清单 CSV（默认导出）")
    ap.add_argument("--shutdown", action="store_true", help="全部下载完成后自动关机（默认不关）")
    ap.add_argument("--login", action="store_true", help="强制重新登录（旧 session 备份为 *.bak.session）")
    ap.add_argument("--yes", "-y", action="store_true", help="跳过开始前确认")
    ap.add_argument("--conns", type=int, default=None, help="连接池大小（默认 4；只给 --proxies 时=代理数；大文件分块/多文件并发共用）")
    ap.add_argument("--parallel", type=int, default=None, help="多文件并发数（默认：有 --proxies 时=代理数，否则 1；1=顺序）")
    ap.add_argument("--proxies", default=None, help="多代理池：换行/分号分隔，支持 host:port:secret[:sni]、t.me/proxy 链接、socks5://、http://")
    ap.add_argument("--proxy", help="单代理 MTProxy：t.me/proxy 链接或 host:port:secret[:sni]")
    ap.add_argument("--socks", help="单代理 SOCKS5：host:port[:user:pass] 或 socks5://user:pass@host:port")
    ap.add_argument("--setup", action="store_true", help="交互式配置向导：会话/目录/代理/手机号，保存到 config.json")
    ap.add_argument("--save", action="store_true", help="把本次参数保存到 config.json，下次自动使用")
    return ap.parse_args()


async def amain():
    global CHAT, TOPIC, DEST, EXT_FILTER, MIN_SIZE, MAX_SIZE, SINCE, UNTIL, LIMIT, MIN_ID, MAX_ID, IDS
    global SAVE_TEXT, FLAT, ALL_TOPICS, TOPIC_DIRS, INVENTORY_FILE, SESSION, SHOW_IDS
    global PROXY, SOCKS, PROXIES, CONNS, PARALLEL, PHONE, TREE_EXPORT, MANIFEST_EXPORT, SHUTDOWN

    args = build_args()
    if args.setup:
        setup_wizard()
        return
    require_api()
    chat = args.chat or args.chat_pos or CHAT
    if not chat:
        die("缺少目标会话：--chat @name / -100xxxx / t.me 链接")
    topic = args.topic or TOPIC
    chat, topic = normalize_chat(chat, topic)
    if args.dest:
        DEST = args.dest
    if args.ext:
        EXT_FILTER = args.ext
    if args.min_size:
        MIN_SIZE = parse_size(args.min_size)
    if args.max_size:
        MAX_SIZE = parse_size(args.max_size)
    if args.since:
        SINCE = args.since
    if args.until:
        UNTIL = args.until
    if args.min_id is not None:
        MIN_ID = args.min_id
    if args.max_id is not None:
        MAX_ID = args.max_id
    if args.ids:
        IDS = args.ids
    SHOW_IDS = SHOW_IDS or args.show_ids
    if SINCE:
        _date_bound(SINCE)
    if UNTIL:
        _date_bound(UNTIL, end=True)
    parse_ids(IDS)
    if args.limit is not None:
        LIMIT = args.limit
    SAVE_TEXT = SAVE_TEXT or args.save_text
    FLAT = FLAT or args.flat
    ALL_TOPICS = ALL_TOPICS or args.all_topics
    if args.no_topic_dirs:
        TOPIC_DIRS = False
    if args.tree_file:
        INVENTORY_FILE = args.tree_file
    if args.no_tree or not TREE_EXPORT:
        TREE_EXPORT = False
    if args.no_manifest or not MANIFEST_EXPORT:
        MANIFEST_EXPORT = False
    if args.shutdown:
        SHUTDOWN = True
    if args.proxies is not None:
        PROXIES = args.proxies
    if args.proxies is not None and (args.proxy or args.socks):
        die("--proxies 与 --proxy/--socks 不能同时使用（多代理请全部写进 --proxies）")
    specs = _parse_proxies(PROXIES)
    if args.proxy:
        got = proxy_from_input(args.proxy)
        PROXY, SOCKS = got.get("proxy", ""), got.get("socks", "")
        PROXIES, specs = "", []
    elif args.socks:
        SOCKS = proxy_from_input(args.socks).get("socks", "") if "://" in args.socks else args.socks
        PROXY = ""
        PROXIES, specs = "", []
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
    if args.save:
        cfg = {"chat": chat, "topic": topic, "dest": DEST, "phone": PHONE,
               "conns": CONNS, "parallel": PARALLEL, "proxies": PROXIES,
               "proxy": PROXY, "socks": SOCKS}
        save_config(cfg)
        log(f"配置已保存: {CONFIG_PATH}")

    log(f"目标会话: {chat}" + (f"  话题: {topic}" if topic else "") + f"  下载到: {os.path.abspath(DEST)}")
    client = await connect_or_login(SESSION, force=args.login,
                                    proxy_spec=specs[0] if specs else None)
    try:
        ent = await resolve_entity(client, chat)
        title = getattr(ent, "title", None) or getattr(ent, "username", None) or chat
        log(f"会话: {title}（id={getattr(ent, 'id', '?')}）")
        items = await collect(client, ent, topic, ALL_TOPICS)
        plan, total = build_plan(items)
        inv = render_inventory(plan, DEST, show_ids=SHOW_IDS)
        tree_path = ""
        if TREE_EXPORT:
            tree_path = INVENTORY_FILE or os.path.join(DEST, "目录树.md")
            dump_inventory(inv, tree_path)
        if MANIFEST_EXPORT:
            dump_manifest(render_manifest(plan), os.path.join(DEST, "清单.csv"))
        if not plan:
            log("没有符合条件的文件（检查 --ext/--min-size/--since/--topic）")
            return
        log(f"待下载: {len(plan)} 个文件 / {human(total)}")
        print(inv if not tree_path else "", flush=True)
        if args.dry_run:
            log("--dry-run：仅列出，不下载")
            return
        os.makedirs(DEST, exist_ok=True)
        if not args.yes:
            ans = input(f"确认下载到 {os.path.abspath(DEST)} ? 输入 yes 继续: ").strip().lower()
            if ans not in ("yes", "y", "是"):
                log("已取消")
                return
        prog = ParallelProgress(len(plan), total) if PARALLEL > 1 else Progress(len(plan), total)
        t0 = time.time()
        need_pool = total >= BIG_THRESHOLD or PARALLEL > 1 or len(specs) > 1
        clients = await open_pool(client, CONNS, specs) if need_pool else [client]
        try:
            if PARALLEL > 1:
                skipped, failed = await download_all_parallel(clients, plan, DEST, prog, parallel=PARALLEL)
            else:
                skipped, failed = await download_all(client, plan, DEST, prog, clients)
        finally:
            prog.close()
            for extra in clients[1:]:
                try:
                    await extra.disconnect()
                except Exception:
                    pass
        log(f"全部完成：{len(plan) - len(failed) - skipped} 个下载，{skipped} 个已存在跳过，"
            f"{len(failed)} 个失败，耗时 {(time.time() - t0) / 60:.1f} 分钟")
        if failed:
            log("失败清单：")
            for rel, err in failed:
                log(f"  - {rel}: {err}")
            log("有失败项，跳过自动关机")
            sys.exit(2)
        if SHUTDOWN:
            log(f"下载完成，{SHUTDOWN_DELAY} 秒后自动关机（可按 Ctrl+C 取消）")
            await asyncio.sleep(SHUTDOWN_DELAY)
            poweroff()
    finally:
        await client.disconnect()


def main():
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        print("\n已中断。重跑同一命令会跳过已下载的文件。", file=sys.stderr)
        sys.exit(130)


if __name__ == "__main__":
    main()
