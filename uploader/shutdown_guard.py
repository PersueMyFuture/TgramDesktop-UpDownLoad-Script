#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""任务完成后的关机倒计时窗口。

设计目标：
  * 完成上传/下载后不立即关机，先弹出一个带倒计时的窗口；
  * 窗口里有“取消”按钮，点击后中止本次关机，机器继续运行；
  * 没有图形会话时默认跳过自动关机，避免用户无法取消。

用法：
  from shutdown_guard import countdown_shutdown
  countdown_shutdown(60, title="上传完成", text="全部文件已上传完成")

也可直接运行做测试：
  python3 shutdown_guard.py --seconds 10 --no-poweroff
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time

DEFAULT_SECONDS = 60


def _log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _has_gui() -> bool:
    """有显示会话并且有 zenity 才弹窗；否则不自动关机。"""
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) and bool(shutil.which("zenity"))


def poweroff(command: str | None = None) -> bool:
    """执行关机：优先自定义命令，否则 systemctl，失败回退 login1 D-Bus。"""
    if command:
        rc = os.system(command)
        if rc == 0:
            return True
    rc = os.system("systemctl poweroff")
    if rc == 0:
        return True
    rc = os.system(
        "dbus-send --system --print-reply --dest=org.freedesktop.login1 "
        "/org/freedesktop/login1 org.freedesktop.login1.Manager.PowerOff boolean:true"
    )
    return rc == 0


def countdown_shutdown(
    seconds: int = DEFAULT_SECONDS,
    *,
    title: str = "任务完成",
    text: str = "全部文件已传输完成",
    do_poweroff: bool = True,
    poweroff_command: str | None = None,
    logger=_log,
) -> bool:
    """显示倒计时窗口；倒计时结束才关机。

    返回 True 表示已经执行关机命令；False 表示用户取消、窗口异常或没有图形会话。
    """
    seconds = max(0, int(seconds))

    # 显式关闭弹窗时保留旧行为（适合无人值守/无图形环境）。
    if os.environ.get("TG_SHUTDOWN_DIALOG", "1") == "0":
        logger(f"已禁用关机弹窗，{seconds} 秒后自动关机")
        time.sleep(seconds)
        if do_poweroff:
            return poweroff(poweroff_command)
        logger("测试模式：不执行关机")
        return True

    if not _has_gui():
        logger("未检测到图形会话或 zenity，已跳过自动关机（避免无法取消）")
        return False

    if seconds <= 0:
        logger("关机倒计时为 0，立即执行关机")
        return poweroff(poweroff_command) if do_poweroff else True

    cmd = [
        "zenity",
        "--progress",
        f"--title={title}",
        f"--text={text}",
        "--percentage=0",
        "--auto-close",
        "--modal",
        "--width=520",
        "--cancel-label=取消本次关机",
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
    except OSError as exc:
        logger(f"无法打开关机倒计时窗口：{exc}；已跳过自动关机")
        return False

    logger(f"已弹出关机倒计时：{seconds} 秒内可点“取消”中止本次关机")
    deadline = time.monotonic() + seconds
    last_pct = -1
    canceled = False
    try:
        while True:
            remaining = max(0, int(round(deadline - time.monotonic())))
            pct = min(100, max(0, int((seconds - remaining) * 100 / seconds)))
            if pct != last_pct:
                try:
                    assert proc.stdin is not None
                    # 先更新文字，再写百分比：百分比到 100 时 zenity 会立刻
                    # auto-close，之后再写任何内容都会 BrokenPipe。
                    if pct < 100:
                        proc.stdin.write(
                            f"#上传完成：{remaining} 秒后自动关机\n"
                            f"#点击“取消”可中止本次关机\n"
                        )
                        proc.stdin.write(f"{pct}\n")
                        proc.stdin.flush()
                    else:
                        proc.stdin.write("100\n")
                        proc.stdin.flush()
                except (BrokenPipeError, ValueError):
                    # 100% 自动关闭时写入管道断开是正常现象；未到 100% 才算取消。
                    if pct < 100:
                        canceled = True
                        break
                last_pct = pct

            rc = proc.poll()
            if rc is not None:
                # 正常走到 100% 时 zenity 会以 0 退出；提前退出说明用户取消/关闭。
                if rc == 0 and remaining <= 0:
                    break
                canceled = True
                break

            if remaining <= 0:
                break
            time.sleep(min(0.4, max(0.05, deadline - time.monotonic())))

        if not canceled:
            # 让 zenity 收到 100% 后正常关闭；等不到就强制关掉，不阻塞上传进程。
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                rc = proc.wait(timeout=2)
                if rc != 0:
                    canceled = True
            except subprocess.TimeoutExpired:
                proc.terminate()
                canceled = True
    finally:
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1)
            except Exception:
                pass
        if proc.poll() is not None:
            try:
                err = proc.stderr.read() if proc.stderr else ""
            except Exception:
                err = ""
            if err.strip():
                logger(f"关机窗口输出：{err.strip()[:300]}")

    if canceled:
        logger("已取消自动关机，机器保持开机")
        return False

    logger("关机倒计时结束")
    if not do_poweroff:
        logger("测试模式：不执行关机")
        return True
    ok = poweroff(poweroff_command)
    logger("已执行关机命令" if ok else "关机命令执行失败，请手动关机")
    return ok


def _main() -> int:
    ap = argparse.ArgumentParser(description="任务完成后弹出关机倒计时窗口")
    ap.add_argument("--seconds", type=int, default=int(os.environ.get("TG_SHUTDOWN_DELAY", str(DEFAULT_SECONDS))),
                    help="倒计时秒数（默认 60）")
    ap.add_argument("--title", default="任务完成")
    ap.add_argument("--text", default="全部文件已传输完成")
    ap.add_argument("--no-poweroff", action="store_true", help="测试：只倒计时，不真正关机")
    args = ap.parse_args()
    return 0 if countdown_shutdown(
        args.seconds, title=args.title, text=args.text, do_poweroff=not args.no_poweroff
    ) else 1


if __name__ == "__main__":
    sys.exit(_main())
