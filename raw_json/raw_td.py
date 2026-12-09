"""Thin raw TDLib JSON client (ctypes, no aiotdlib/typed schema)."""
import ctypes
import itertools
import json
import os
import shutil
import threading
import time


class TDError(RuntimeError):
    def __init__(self, obj):
        self.code = obj.get("code")
        self.message = obj.get("message", "")
        super().__init__(f"TDLib error {self.code}: {self.message}")


class RawTDClient:
    def __init__(self, lib_path, api_id, api_hash, database_directory,
                 files_directory, log_path=None, database_encryption_key=""):
        self.lib = ctypes.CDLL(lib_path)
        self.lib.td_json_client_create.restype = ctypes.c_void_p
        self.lib.td_json_client_create.argtypes = []
        self.lib.td_json_client_send.restype = None
        self.lib.td_json_client_send.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        self.lib.td_json_client_receive.restype = ctypes.c_char_p
        self.lib.td_json_client_receive.argtypes = [ctypes.c_void_p, ctypes.c_double]
        self.lib.td_json_client_execute.restype = ctypes.c_char_p
        self.lib.td_json_client_execute.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        self.lib.td_json_client_destroy.restype = None
        self.lib.td_json_client_destroy.argtypes = [ctypes.c_void_p]
        self.lib.td_set_log_file_path.restype = ctypes.c_int
        self.lib.td_set_log_file_path.argtypes = [ctypes.c_char_p]
        self.lib.td_set_log_verbosity_level.restype = None
        self.lib.td_set_log_verbosity_level.argtypes = [ctypes.c_int]

        if log_path:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            self.lib.td_set_log_file_path(log_path.encode())
            self.lib.td_set_log_verbosity_level(1)

        self.api_id = api_id
        self.api_hash = api_hash
        self.database_directory = database_directory
        self.files_directory = files_directory
        self.database_encryption_key = database_encryption_key
        self._client = self.lib.td_json_client_create()
        if not self._client:
            raise RuntimeError("td_json_client_create returned NULL")

        self._lock = threading.Lock()
        self._pending = {}
        self._counter = itertools.count(1)
        self._auth_state = None
        self._auth_event = threading.Event()
        self._updates = []
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._update_cb = None

    def start(self):
        self._thread.start()
        return self

    def _send(self, obj):
        data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.lib.td_json_client_send(self._client, data)

    def _loop(self):
        while not self._stop.is_set():
            raw = self.lib.td_json_client_receive(self._client, 0.5)
            if not raw:
                continue
            try:
                obj = json.loads(raw.decode("utf-8"))
            except Exception:
                continue
            extra = obj.get("@extra")
            if extra is not None:
                with self._lock:
                    waiter = self._pending.pop(extra, None)
                if waiter:
                    waiter["result"] = obj
                    waiter["event"].set()
                continue
            if obj.get("@type") == "updateAuthorizationState":
                with self._lock:
                    self._auth_state = obj.get("authorization_state")
                    self._auth_event.set()
            if self._update_cb:
                try:
                    self._update_cb(obj)
                except Exception:
                    pass
            with self._cond:
                self._updates.append(obj)
                if len(self._updates) > 2000:
                    del self._updates[:1000]
                self._cond.notify_all()

    def request(self, method, params=None, timeout=60):
        extra = f"raw{next(self._counter)}"
        payload = {"@type": method}
        if params:
            payload.update(params)
        payload["@extra"] = extra
        waiter = {"event": threading.Event(), "result": None}
        with self._lock:
            self._pending[extra] = waiter
        self._send(payload)
        if not waiter["event"].wait(timeout):
            with self._lock:
                self._pending.pop(extra, None)
            raise TimeoutError(f"TDLib request timeout: {method}")
        result = waiter["result"]
        if result.get("@type") == "error":
            raise TDError(result)
        return result

    def execute(self, method, params=None):
        payload = {"@type": method}
        if params:
            payload.update(params)
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        raw = self.lib.td_json_client_execute(self._client, data)
        if not raw:
            return None
        obj = json.loads(raw.decode("utf-8"))
        if obj.get("@type") == "error":
            raise TDError(obj)
        return obj

    def wait_auth_state(self, timeout=60):
        deadline = time.time() + timeout
        while True:
            with self._lock:
                if self._auth_state is not None:
                    state = self._auth_state
                    self._auth_state = None
                    self._auth_event.clear()
                    return state
            remain = deadline - time.time()
            if remain <= 0:
                raise TimeoutError("等待 authorizationState 超时")
            self._auth_event.wait(min(remain, 1.0))

    def _tdlib_parameters(self):
        return {
            "use_test_dc": False,
            "database_directory": self.database_directory,
            "files_directory": self.files_directory,
            "database_encryption_key": self.database_encryption_key,
            "use_file_database": True,
            "use_chat_info_database": True,
            "use_message_database": True,
            "use_secret_chats": False,
            "api_id": self.api_id,
            "api_hash": self.api_hash,
            "system_language_code": "en",
            "device_model": "raw-tdlib-test",
            "system_version": "Linux",
            "application_version": "0.1",
        }

    def login(self, phone_number=None, password=None, code=None, timeout=90):
        state = self.wait_auth_state(timeout)
        deadline = time.time() + timeout
        while True:
            kind = state.get("@type")
            if kind == "authorizationStateReady":
                return state
            if kind == "authorizationStateWaitTdlibParameters":
                self.request("setTdlibParameters", self._tdlib_parameters(), timeout=60)
            elif kind == "authorizationStateWaitPhoneNumber":
                if not phone_number:
                    raise RuntimeError("需要手机号登录，但未提供 phone_number")
                self.request("setAuthenticationPhoneNumber", {
                    "phone_number": phone_number,
                    "settings": None,
                })
            elif kind == "authorizationStateWaitCode":
                if not code:
                    raise RuntimeError("需要验证码：请用 --code-file 提供，或在 data-dir 中复用已登录会话")
                self.request("checkAuthenticationCode", {"code": str(code)})
            elif kind == "authorizationStateWaitPassword":
                if not password:
                    raise RuntimeError("需要 2FA 密码，但未提供 password")
                self.request("checkAuthenticationPassword", {"password": password})
            elif kind in ("authorizationStateClosing", "authorizationStateClosed", "authorizationStateLoggingOut"):
                raise RuntimeError(f"授权状态不可用: {kind}")
            else:
                raise RuntimeError(f"未处理的授权状态: {kind}")
            remain = deadline - time.time()
            if remain <= 0:
                raise TimeoutError("登录超时")
            state = self.wait_auth_state(remain)

    def wait_update(self, type_name, predicate=None, timeout=60):
        deadline = time.time() + timeout
        while True:
            with self._cond:
                for i, upd in enumerate(self._updates):
                    if upd.get("@type") == type_name and (predicate is None or predicate(upd)):
                        self._updates.pop(i)
                        return upd
            remain = deadline - time.time()
            if remain <= 0:
                raise TimeoutError(f"等待 update {type_name} 超时")
            with self._cond:
                self._cond.wait(min(remain, 1.0))


    @staticmethod
    def _topic(topic_id):
        if not topic_id:
            return None
        return {"@type": "messageTopicForum", "forum_topic_id": int(topic_id)}

    def add_proxy(self, host, port, secret):
        return self.request("addProxy", {
            "proxy": {
                "@type": "proxy",
                "server": host,
                "port": int(port),
                "type": {"@type": "proxyTypeMtproto", "secret": secret},
            },
            "enable": True,
            "comment": "raw uploader",
        })

    def _wait_send(self, old_message_id, timeout):
        deadline = time.time() + timeout
        while True:
            with self._cond:
                for i, upd in enumerate(self._updates):
                    if upd.get("@type") not in ("updateMessageSendSucceeded", "updateMessageSendFailed"):
                        continue
                    if upd.get("old_message_id") != old_message_id:
                        continue
                    self._updates.pop(i)
                    if upd["@type"] == "updateMessageSendSucceeded":
                        return upd["message"]
                    err = upd.get("error") or {}
                    raise RuntimeError(f"发送失败 {err.get('code')}: {err.get('message')}")
            remain = deadline - time.time()
            if remain <= 0:
                raise TimeoutError(f"等待消息 {old_message_id} 发送结果超时")
            with self._cond:
                self._cond.wait(min(remain, 1.0))

    def send_text(self, chat_id, text, topic_id=0, timeout=600):
        msg = self.request("sendMessage", {
            "chat_id": int(chat_id),
            "topic_id": self._topic(topic_id),
            "reply_to": None,
            "options": None,
            "reply_markup": None,
            "input_message_content": {
                "@type": "inputMessageText",
                "text": {"@type": "formattedText", "text": text, "entities": []},
                "link_preview_options": None,
                "clear_draft": True,
            },
        })
        return self._wait_send(msg["id"], timeout)["id"]

    @staticmethod
    def _document_content(path, caption=None):
        return {
            "@type": "inputMessageDocument",
            "document": {
                "@type": "inputDocument",
                "document": {"@type": "inputFileLocal", "path": path},
                "thumbnail": None,
                "disable_content_type_detection": True,
            },
            "caption": ({"@type": "formattedText", "text": caption, "entities": []}
                        if caption else None),
        }

    def send_document(self, chat_id, path, topic_id=0, timeout=7200, caption=None):
        msg = self.request("sendMessage", {
            "chat_id": int(chat_id),
            "topic_id": self._topic(topic_id),
            "reply_to": None,
            "options": None,
            "reply_markup": None,
            "input_message_content": self._document_content(path, caption),
        })
        return self._wait_send(msg["id"], timeout)["id"]

    def send_album(self, chat_id, paths, topic_id=0, timeout=7200, captions=None):
        """Send 2-10 documents as one Telegram media album.

        Each item stays a document: original filename/bytes, no recompression.
        Albums are sent atomically by Telegram; the returned ids are the real
        message ids after every item finished sending.
        """
        paths = list(paths)
        if not 2 <= len(paths) <= 10:
            raise ValueError("send_album requires 2-10 paths")
        if captions is None:
            captions = [None] * len(paths)
        if len(captions) != len(paths):
            raise ValueError("captions length mismatch")
        resp = self.request("sendMessageAlbum", {
            "chat_id": int(chat_id),
            "topic_id": self._topic(topic_id),
            "reply_to": None,
            "options": None,
            "input_message_contents": [
                self._document_content(p, c) for p, c in zip(paths, captions)
            ],
        }, timeout=timeout)
        messages = resp.get("messages") or []
        if len(messages) != len(paths):
            raise RuntimeError(
                f"sendMessageAlbum returned {len(messages)} messages for {len(paths)} files")
        done = []
        for msg in messages:
            done.append(self._wait_send(msg["id"], timeout))
        return [int(m["id"]) for m in done]

    def pin_message(self, chat_id, message_id):
        return self.request("pinChatMessage", {
            "chat_id": int(chat_id),
            "message_id": int(message_id),
            "disable_notification": True,
            "only_for_self": False,
        })

    def unpin_message(self, chat_id, message_id):
        return self.request("unpinChatMessage", {
            "chat_id": int(chat_id),
            "message_id": int(message_id),
        })

    def unpin_all_topic_messages(self, chat_id, topic_id):
        """Remove every pinned message in one forum topic (single API call)."""
        return self.request("unpinAllForumTopicMessages", {
            "chat_id": int(chat_id),
            "forum_topic_id": int(topic_id),
        }, timeout=120)

    @staticmethod
    def is_folder_marker(message):
        content = message.get("content") or {}
        if content.get("@type") != "messageText":
            return False
        text = (content.get("text") or {}).get("text") or ""
        return text.startswith("📁 ")

    @classmethod
    def is_system_pin(cls, message, topic_name=""):
        """True for pins created by the uploader, not curated resource pins."""
        content = message.get("content") or {}
        typ = content.get("@type")
        if typ == "messageText":
            text = (content.get("text") or {}).get("text") or ""
            if text.startswith("📁"):
                return True
            low = text.lower()
            # Join/split instructions: copy /b v.mp4.part001..., cat v.mp4.part* ...
            if ".part" in low and ("copy /b" in low or "cat " in low or "/media/" in low):
                return True
            if text.startswith("/media/") and ("part" in low or "copy" in low):
                return True
            # Legacy uploader markers: bare relative paths such as "Akt合集\\EX".
            if "://" not in text and " " not in text and ("\\" in text or "/" in text):
                lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
                if lines and all(("\\" in ln or "/" in ln) and ":" not in ln for ln in lines):
                    return True
            return False
        if typ == "messageDocument":
            name = ((content.get("document") or {}).get("file_name") or "")
            low = name.lower()
            if low.endswith(".md"):
                if "目录树" in name or (topic_name and name.startswith(topic_name)):
                    return True
        return False

    def list_forum_topics(self, chat_id, limit=200):
        """Return [(forum_topic_id, name), ...] for a forum chat."""
        res = self.request("getForumTopics", {
            "chat_id": int(chat_id),
            "query": "",
            "offset_date": 0,
            "offset_message_id": 0,
            "offset_forum_topic_id": 0,
            "limit": int(limit),
        }, timeout=120)
        out = []
        for t in res.get("topics") or []:
            info = t.get("info") or {}
            tid = info.get("forum_topic_id")
            if tid:
                out.append((int(tid), info.get("name") or ""))
        return out

    def search_pinned(self, chat_id, topic_id=0, limit=100):
        """Return every pinned message in a chat/topic (paginated)."""
        out, seen, last = [], set(), 0
        while True:
            params = {
                "chat_id": int(chat_id),
                "query": "",
                "sender_id": None,
                "from_message_id": last,
                "offset": 0,
                "limit": limit,
                "filter": {"@type": "searchMessagesFilterPinned"},
            }
            if topic_id:
                params["topic_id"] = {"@type": "messageTopicForum",
                                      "forum_topic_id": int(topic_id)}
            res = self.request("searchChatMessages", params, timeout=120)
            messages = res.get("messages") or []
            fresh = [m for m in messages if m.get("id") not in seen]
            if not fresh:
                break
            for m in fresh:
                seen.add(m.get("id"))
                out.append(m)
            last = messages[-1]["id"]
            if len(messages) < limit:
                break
        return out

    def cleanup_system_pins(self, chat_id, topic_id=0, all_topics=False,
                            all_pins_in_topic=False, delay=0.05, log=print):
        """Unpin uploader system prompts.

        Scans the target topic, or every forum topic with all_topics=True.
        System prompts are 📁 markers, tree *.md documents and split/join
        instructions.  For the target topic, all_pins_in_topic=True also
        removes curated pins; topic 1 (General) is never cleared wholesale.
        """
        targets = []
        if all_topics:
            try:
                targets = self.list_forum_topics(chat_id)
            except Exception as e:
                log(f"枚举话题失败({type(e).__name__}: {str(e)[:160]})，只清理当前话题")
            if topic_id and all(t[0] != int(topic_id) for t in targets):
                targets.append((int(topic_id), ""))
        if not targets:
            targets = [(int(topic_id), "")]

        removed = 0
        total = 0
        for tid, name in targets:
            pinned = self.search_pinned(chat_id, tid)
            if not pinned:
                continue
            if all_pins_in_topic and tid and tid == int(topic_id) and tid != 1:
                victims = list(pinned)
            else:
                victims = [m for m in pinned if self.is_system_pin(m, name)]
            total += len(victims)
            if not victims:
                log(f"话题 {tid} 置顶 {len(pinned)} 条，无系统提示，保留")
                continue
            if len(victims) == len(pinned) and tid and tid != 1:
                try:
                    self.unpin_all_topic_messages(chat_id, tid)
                    removed += len(victims)
                    log(f"已整批取消置顶: 话题 {tid} {len(victims)} 条")
                    continue
                except Exception as e:
                    log(f"整批取消置顶失败 话题 {tid}({type(e).__name__}: {str(e)[:160]})，改为逐条")
            for m in victims:
                mid = m["id"]
                try:
                    self.unpin_message(chat_id, mid)
                    removed += 1
                    log(f"已取消置顶: 话题 {tid} {mid}")
                except Exception as e:
                    log(f"取消置顶失败 话题 {tid} {mid}: {type(e).__name__}: {str(e)[:160]}")
                if delay:
                    time.sleep(delay)
        return removed, total

    # ---- download-side helpers -------------------------------------------------
    def get_me(self):
        return self.request("getMe", timeout=60)

    def get_chat(self, chat_id):
        return self.request("getChat", {"chat_id": int(chat_id)}, timeout=60)

    def search_public_chat(self, username):
        return self.request("searchPublicChat", {"username": username.lstrip("@")}, timeout=60)

    def get_chat_history(self, chat_id, topic_id=0, from_message_id=0, limit=100,
                         only_local=False, timeout=120):
        """Return one page of history, newest first.

        For a forum topic, TDLib wants the encoded message-thread id
        (topic_id << 20) and getMessageThreadHistory.  Plain getChatHistory
        with topic_id has surprising paging semantics in TDLib 1.8.71.
        """
        if topic_id:
            return self.request("getMessageThreadHistory", {
                "chat_id": int(chat_id),
                "message_id": int(topic_id) << 20,
                "from_message_id": int(from_message_id or 0),
                "offset": 0,
                "limit": int(limit),
            }, timeout=timeout)
        return self.request("getChatHistory", {
            "chat_id": int(chat_id),
            "from_message_id": int(from_message_id or 0),
            "offset": 0,
            "limit": int(limit),
            "only_local": bool(only_local),
        }, timeout=timeout)

    def get_file(self, file_id, timeout=60):
        return self.request("getFile", {"file_id": int(file_id)}, timeout=timeout)

    @staticmethod
    def _file_size(file_obj):
        if not file_obj:
            return 0
        try:
            return int(file_obj.get("size") or file_obj.get("expected_size") or 0)
        except (TypeError, ValueError, AttributeError):
            return 0

    def download_file(self, file_id, dest_path, expected_size=0, progress=None,
                      timeout=6 * 3600, poll=0.5):
        """Download a TDLib file and move the completed local file to dest_path.

        Returns (bytes_written, elapsed_seconds).  progress(downloaded, total)
        is called while polling.  This is a blocking method; call it through
        asyncio.to_thread from the download loop.
        """
        file_id = int(file_id)
        dest_path = os.path.abspath(dest_path)
        os.makedirs(os.path.dirname(dest_path) or ".", exist_ok=True)
        t0 = time.time()
        file_obj = self.request("downloadFile", {
            "file_id": file_id,
            "priority": 1,
            "offset": 0,
            "limit": 0,
            "synchronous": False,
        }, timeout=120)
        last_bytes = -1
        last_progress_at = t0
        stall = 0
        while True:
            local = (file_obj or {}).get("local") or {}
            downloaded = int(local.get("downloaded_size") or 0)
            total = int(local.get("size") or 0) or self._file_size(file_obj) or int(expected_size or 0)
            if progress:
                try:
                    progress(downloaded, total)
                except Exception:
                    pass
            if local.get("is_downloading_completed"):
                src = local.get("path") or ""
                if not src or not os.path.exists(src):
                    raise RuntimeError(f"TDLib 已完成但找不到本地文件: {src!r}")
                if os.path.abspath(src) != dest_path:
                    os.makedirs(os.path.dirname(dest_path) or ".", exist_ok=True)
                    try:
                        os.replace(src, dest_path)
                    except OSError:
                        shutil.copy2(src, dest_path)
                        try:
                            os.remove(src)
                        except OSError:
                            pass
                got = os.path.getsize(dest_path)
                if expected_size and got != int(expected_size):
                    raise RuntimeError(f"大小不一致: 期望 {expected_size}, 实得 {got}")
                if progress:
                    try:
                        progress(got, got)
                    except Exception:
                        pass
                return got, time.time() - t0
            if downloaded == last_bytes:
                stall += 1
            else:
                stall = 0
                last_bytes = downloaded
                last_progress_at = time.time()
            if not local.get("is_downloading_active") and stall >= 4:
                # A queued download can lose its slot; nudge TDLib from the
                # current offset instead of restarting from zero.
                try:
                    self.request("downloadFile", {
                        "file_id": file_id,
                        "priority": 1,
                        "offset": downloaded,
                        "limit": 0,
                        "synchronous": False,
                    }, timeout=120)
                except Exception:
                    pass
                stall = 0
            if time.time() - last_progress_at > 300:
                raise TimeoutError(f"下载停滞超过 300 秒: file_id={file_id}")
            if time.time() - t0 > timeout:
                raise TimeoutError(f"下载超时 {timeout}s: file_id={file_id}")
            time.sleep(max(0.1, poll))
            file_obj = self.get_file(file_id, timeout=60)

    def close(self):
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=3)
        if self._client:
            self.lib.td_json_client_destroy(self._client)
            self._client = None
