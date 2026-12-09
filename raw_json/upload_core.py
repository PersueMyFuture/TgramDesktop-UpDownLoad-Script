#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Client-agnostic upload business layer: scan, split, state, progress, upload loop."""
import asyncio
import hashlib
import json
import math
import os
import shutil
import tempfile
import time
from collections import deque


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def human(n):
    n = int(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{n}B"
        n /= 1024


def fmt_eta(sec):
    sec = int(max(0, sec))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m{sec % 60:02d}s"
    return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"


def scan(src):
    groups = []
    total = 0
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = sorted(dirnames)
        files = sorted(f for f in filenames if os.path.isfile(os.path.join(dirpath, f)))
        if not files:
            continue
        rel = os.path.relpath(dirpath, src)
        if rel == ".":
            rel = ""
        groups.append((rel, dirpath, files))
        total += len(files)
    total_bytes = sum(os.path.getsize(os.path.join(d, f)) for _, d, fs in groups for f in fs)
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


def split_one(path, relpath, idx, size, part_dir, limit):
    os.makedirs(part_dir, exist_ok=True)
    base = os.path.basename(path)
    part_name = f"{base}.part{idx + 1:03d}"
    digest = hashlib.sha1(relpath.encode("utf-8")).hexdigest()[:10]
    tmp_dir = tempfile.mkdtemp(prefix=f"{idx:03d}_{digest}_", dir=part_dir)
    tmp = os.path.join(tmp_dir, part_name)
    off = idx * limit
    left = min(limit, size - off)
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
        if os.path.getsize(tmp) != min(limit, size - off):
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


class UploadStats:
    def __init__(self, total_files, total_bytes, remaining, done, state_f, max_files=0):
        self.total_files = total_files
        self.total_bytes = total_bytes
        self.remaining = remaining
        self.done = done
        self.state_f = state_f
        self.max_files = max_files
        self.new_files = 0
        self.new_bytes = 0
        self.t0 = time.time()
        self.recent = deque(maxlen=20)
        self.active = 0
        self.started = 0
        self.max_reached = False
        self.stop_event = asyncio.Event()

    def start(self, relpath, size):
        self.started += 1
        self.active += 1
        log(f"[开始 {self.started}/{self.total_files}] {relpath} ({human(size)}) | 并发 {self.active}")
        return time.time()

    def _record(self, start_ts, size, count):
        elapsed = max(0.001, time.time() - start_ts)
        speed = size / elapsed
        self.active = max(0, self.active - count)
        self.new_files += count
        self.new_bytes += size
        self.remaining = max(0, self.remaining - size)
        if elapsed >= 0.5:
            self.recent.append((start_ts, time.time(), size))
        events = list(self.recent)
        if len(events) > 1:
            span = max(e for _, e, _ in events) - min(s for s, _, _ in events)
            recent_speed = sum(sz for _, _, sz in events) / max(0.001, span)
        elif events:
            recent_speed = speed
        else:
            recent_speed = speed if elapsed >= 0.5 else (self.new_bytes / max(0.001, time.time() - self.t0))
        avg_speed = self.new_bytes / max(0.001, time.time() - self.t0)
        eta = self.remaining / recent_speed if recent_speed > 0 else 0
        speed_text = "秒传" if elapsed < 0.5 else f"{human(speed)}/s"
        self.last_speed_text = speed_text
        self.last_elapsed = elapsed
        self.last_recent_speed = recent_speed
        self.last_avg_speed = avg_speed
        self.last_eta = eta
        return elapsed, speed, recent_speed, avg_speed, eta

    def finish(self, relpath, size, start_ts):
        file_dt, file_speed, recent_speed, avg_speed, eta = self._record(start_ts, size, 1)
        speed_text = "秒传" if file_dt < 0.5 else f"{human(file_speed)}/s"
        log(f"  ✔ 已传 {self.new_files} 个新文件 | 单文件 {speed_text} ({human(size)} / {file_dt:.1f}s) "
            f"| 本轮总平均 {human(avg_speed)}/s | 剩余 {human(self.remaining)} | ETA {fmt_eta(eta)}"
            f"（按近期 {human(recent_speed)}/s） | 并发 {self.active}")
        if self.max_files and self.new_files >= self.max_files and not self.max_reached:
            self.max_reached = True
            self.stop_event.set()
            log(f"达到 --max-files={self.max_files}，停止")

    def start_many(self, relpath, items):
        total = sum(size for _, size in items)
        self.started += len(items)
        self.active += len(items)
        log(f"[开始 {self.started}/{self.total_files}] 文件组 {relpath} "
            f"({len(items)} 个, {human(total)}) | 并发 {self.active}")
        return time.time()

    def finish_many(self, relpath, items, start_ts):
        total = sum(size for _, size in items)
        elapsed, speed, recent_speed, avg_speed, eta = self._record(start_ts, total, len(items))
        log(f"  ✔ 文件组 {len(items)} 个 | 单组 {human(total)} / {elapsed:.1f}s "
            f"| 本轮总平均 {human(avg_speed)}/s | 剩余 {human(self.remaining)} | ETA {fmt_eta(eta)}"
            f"（按近期 {human(recent_speed)}/s） | 并发 {self.active} | {relpath}")
        if self.max_files and self.new_files >= self.max_files and not self.max_reached:
            self.max_reached = True
            self.stop_event.set()
            log(f"达到 --max-files={self.max_files}，停止")


async def retry_send(label, fn, retry=5, retry_wait=10):
    last = None
    for attempt in range(retry):
        try:
            return await fn()
        except Exception as e:
            last = e
            log(f"{label} 失败({type(e).__name__}: {str(e)[:160]})，{retry_wait}s 后重试 {attempt + 1}/{retry}")
            if attempt == retry - 1:
                raise
            await asyncio.sleep(retry_wait * (attempt + 1))
    raise last


async def upload_file(backend, rel, directory, filename, stats, limit):
    relpath = os.path.join(rel, filename) if rel else filename
    fkey = "file:" + relpath
    if fkey in stats.done or stats.stop_event.is_set():
        return
    path = os.path.join(directory, filename)
    size = os.path.getsize(path)
    total_parts = math.ceil(size / limit) if size > limit else 1
    missing = []
    if size > limit:
        missing = [i for i in range(total_parts) if f"part:{relpath}:{i + 1}" not in stats.done]
        if not missing:
            save_state(stats.state_f, key=fkey, kind="file", path=relpath, size=size,
                       parts=total_parts, ts=time.time())
            stats.done[fkey] = True
            return
    start_ts = stats.start(relpath, size)
    try:
        if size > limit:
            for i in missing:
                pkey = f"part:{relpath}:{i + 1}"
                tmp, part_name = await asyncio.to_thread(split_one, path, relpath, i, size, backend.part_dir, limit)
                try:
                    log(f"  分卷 {i + 1}/{total_parts}: {relpath} -> {part_name} ({human(os.path.getsize(tmp))})")
                    m = await retry_send(f"分卷 {part_name}",
                                         lambda tmp=tmp: backend.send_document(tmp),
                                         backend.retry, backend.retry_wait)
                    save_state(stats.state_f, key=pkey, kind="part", path=relpath,
                               name=part_name, size=os.path.getsize(tmp), id=m, ts=time.time())
                    stats.done[pkey] = True
                finally:
                    cleanup_part(tmp)
            save_state(stats.state_f, key=fkey, kind="file", path=relpath, size=size,
                       parts=total_parts, ts=time.time())
            stats.done[fkey] = True
        else:
            m = await retry_send(f"文件 {relpath}",
                                 lambda path=path: backend.send_document(path),
                                 backend.retry, backend.retry_wait)
            save_state(stats.state_f, key=fkey, kind="file", path=relpath, size=size,
                       id=m, ts=time.time())
            stats.done[fkey] = True
    except BaseException:
        stats.active = max(0, stats.active - 1)
        log(f"  ✘ 失败: {relpath}")
        raise
    stats.finish(relpath, size, start_ts)


async def upload_album(backend, rel, directory, filenames, stats, limit):
    """Send one folder batch as one Telegram media album (2-10 documents)."""
    items = []
    for filename in filenames:
        relpath = os.path.join(rel, filename) if rel else filename
        fkey = "file:" + relpath
        if fkey in stats.done or stats.stop_event.is_set():
            continue
        path = os.path.join(directory, filename)
        size = os.path.getsize(path)
        if size > limit:
            raise ValueError(f"album item too large: {relpath}")
        items.append((filename, path, size, relpath))
    if not items:
        return
    send_album = getattr(backend, "send_album", None)
    if send_album is None or len(items) == 1:
        for filename, path, size, relpath in items:
            await upload_file(backend, rel, directory, filename, stats, limit)
        return
    start_ts = stats.start_many(rel or ".", [(rp, size) for _, _, size, rp in items])
    try:
        ids = await retry_send(
            f"文件组 {rel or '.'} ({len(items)} 个)",
            lambda: send_album([path for _, path, _, _ in items]),
            backend.retry, backend.retry_wait,
        )
        if ids is None or len(ids) != len(items):
            raise RuntimeError(
                f"相册返回消息数 {0 if ids is None else len(ids)} != 文件数 {len(items)}")
        for (filename, path, size, relpath), mid in zip(items, ids):
            save_state(stats.state_f, key="file:" + relpath, kind="file", path=relpath,
                       size=size, id=mid, album=len(items), ts=time.time())
            stats.done["file:" + relpath] = True
    except BaseException:
        stats.active = max(0, stats.active - len(items))
        log(f"  ✘ 失败: 文件组 {rel or '.'} ({len(items)} 个)")
        raise
    stats.finish_many(rel or ".", [(rp, size) for _, _, size, rp in items], start_ts)


async def upload(backend, groups, total_files, total_bytes, done, state_f, limit=1900 * 1024 * 1024,
                 parallel=1, pin=True, max_files=0, clean_pins=True, album_size=0):
    remaining = 0
    for rr, dd, ffs in groups:
        for ff in ffs:
            rp = os.path.join(rr, ff) if rr else ff
            if ("file:" + rp) not in done:
                remaining += os.path.getsize(os.path.join(dd, ff))
    stats = UploadStats(total_files, total_bytes, remaining, done, state_f, max_files)
    parallel = max(1, min(parallel, 16))
    log(f"待扫描文件: {total_files} 个, {human(total_bytes)}；状态已有 {len(done)} 条记录")
    log(f"同一目录内并发 {parallel} 个文件；目录之间串行")
    sem = asyncio.Semaphore(parallel)

    async def guarded(rel, directory, filename):
        async with sem:
            return await upload_file(backend, rel, directory, filename, stats, limit)

    async def guarded_album(rel, directory, filenames):
        async with sem:
            return await upload_album(backend, rel, directory, filenames, stats, limit)

    album_size = max(0, min(int(album_size or 0), 10))
    log("文件组: " + (f"每 {album_size} 个同目录文件一组（Telegram 上限 10）" if album_size >= 2 else "关闭"))

    for rel, d, files in groups:
        if stats.stop_event.is_set():
            break
        dir_key = "dir:" + (rel or ".")
        if dir_key not in done:
            text = "📁 " + (rel or ".")
            m = await retry_send(f"目录标记 {text}", lambda text=text: backend.send_text(text),
                                 backend.retry, backend.retry_wait)
            save_state(state_f, key=dir_key, kind="text", text=text, id=m, ts=time.time())
            done[dir_key] = True
            log(f"目录标记: {text}")
            if pin:
                try:
                    await backend.pin_message(m)
                    log(f"已置顶目录标记: {text}")
                except Exception as e:
                    log(f"置顶失败({type(e).__name__}: {str(e)[:120]})，继续上传")
        tasks = []
        if album_size >= 2:
            pending = []
            for f in files:
                rp = os.path.join(rel, f) if rel else f
                if ("file:" + rp) not in done:
                    pending.append(f)
            normal = [f for f in pending
                      if os.path.getsize(os.path.join(d, f)) <= limit]
            big = [f for f in pending
                   if os.path.getsize(os.path.join(d, f)) > limit]
            planned = 0
            for i in range(0, len(normal), album_size):
                chunk = normal[i:i + album_size]
                if max_files:
                    room = max_files - stats.new_files - planned
                    if room <= 0:
                        break
                    chunk = chunk[:room]
                if len(chunk) >= 2:
                    tasks.append(asyncio.create_task(guarded_album(rel, d, chunk)))
                else:
                    for f in chunk:
                        tasks.append(asyncio.create_task(guarded(rel, d, f)))
                planned += len(chunk)
            for f in big:
                tasks.append(asyncio.create_task(guarded(rel, d, f)))
        else:
            tasks = [asyncio.create_task(guarded(rel, d, f)) for f in files]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        if stats.max_reached:
            break
    if clean_pins and not stats.max_reached and not stats.stop_event.is_set():
        cleanup = getattr(backend, "cleanup_pins", None)
        if cleanup:
            try:
                removed, total = await cleanup()
                log(f"清理步骤完成（当前不执行自动清理）: {removed}/{total} 条")
            except Exception as e:
                log(f"清理置顶失败({type(e).__name__}: {str(e)[:160]})，不影响上传结果")
    return stats.new_files
