"""
submit_dingtalk_log.py
将周报文本自动粘贴到钉钉日志输入区并发送（Windows UI 自动化）。
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple


def _import_pywinauto():
    try:
        from pywinauto import Desktop
        from pywinauto.keyboard import send_keys
        return Desktop, send_keys
    except Exception:
        print("缺少依赖：pywinauto")
        print("请先执行：pip install pywinauto")
        sys.exit(1)


def read_report_text(text_arg: Optional[str], file_arg: Optional[str]) -> str:
    if text_arg and text_arg.strip():
        return text_arg.strip()

    if file_arg:
        path = Path(file_arg)
        if not path.exists():
            raise FileNotFoundError(f"文件不存在：{path}")
        return path.read_text(encoding="utf-8").strip()

    print("请输入周报内容，单独输入 END 结束：")
    lines: List[str] = []
    while True:
        line = input()
        if line.strip() == "END":
            break
        lines.append(line)
    return "\n".join(lines).strip()


def set_clipboard_text(text: str) -> None:
    import tkinter as tk

    root = tk.Tk()
    root.withdraw()
    root.clipboard_clear()
    root.clipboard_append(text)
    root.update()
    root.destroy()


def candidate_dingtalk_paths() -> List[Path]:
    local_app = Path(os.environ.get("LOCALAPPDATA", ""))
    program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    program_files_x86 = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
    candidates = [
        local_app / "DingTalk" / "main" / "current" / "DingTalk.exe",
        local_app / "Programs" / "DingTalk" / "DingTalk.exe",
        program_files / "DingDing" / "main" / "current" / "DingTalk.exe",
        program_files_x86 / "DingDing" / "main" / "current" / "DingTalk.exe",
        program_files / "DingTalk" / "DingTalk.exe",
        program_files_x86 / "DingTalk" / "DingTalk.exe",
    ]
    return [p for p in candidates if p.exists()]


def _safe_popen(cmd: Sequence[str]) -> bool:
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False


def try_launch_dingtalk(exe_path: Optional[str]) -> Tuple[bool, List[str]]:
    tried: List[str] = []
    started = False

    if exe_path:
        exe = Path(exe_path)
        tried.append(str(exe))
        if exe.exists() and _safe_popen([str(exe)]):
            started = True

    tried.append("dingtalk://dingtalkclient")
    try:
        os.startfile("dingtalk://dingtalkclient")  # type: ignore[attr-defined]
        started = True
    except Exception:
        pass
    if _safe_popen(["cmd", "/c", "start", "", "dingtalk://dingtalkclient"]):
        started = True

    exe_in_path = shutil.which("DingTalk.exe")
    if exe_in_path:
        tried.append(exe_in_path)
        if _safe_popen([exe_in_path]):
            started = True

    for p in candidate_dingtalk_paths():
        sp = str(p)
        if sp not in tried:
            tried.append(sp)
        if _safe_popen([sp]):
            started = True
            break

    return started, tried


def _normalize(s: str) -> str:
    return re.sub(r"\s+", "", (s or "").lower())


def _window_text(window) -> str:
    try:
        return window.window_text() or ""
    except Exception:
        return ""


def find_dingtalk_windows(desktop, title_re: str) -> List:
    pattern = re.compile(title_re, re.IGNORECASE)
    out = []
    for w in desktop.windows():
        text = _window_text(w)
        if text and pattern.search(text):
            out.append(w)
    return out


def pick_best_window(desktop, title_re: str):
    wins = find_dingtalk_windows(desktop, title_re)
    if not wins:
        return None
    visible = []
    for w in wins:
        try:
            if w.is_visible():
                visible.append(w)
        except Exception:
            continue
    candidates = visible or wins

    best = None
    best_area = -1
    for w in candidates:
        try:
            r = w.rectangle()
            area = max(0, r.right - r.left) * max(0, r.bottom - r.top)
        except Exception:
            area = 0
        if area > best_area:
            best = w
            best_area = area
    return best


def wait_for_dingtalk_window(desktop, title_re: str, timeout_sec: float):
    end_at = time.time() + timeout_sec
    while time.time() < end_at:
        win = pick_best_window(desktop, title_re)
        if win is not None:
            return win
        time.sleep(0.5)
    return None


def bring_to_front(window) -> None:
    try:
        window.restore()
    except Exception:
        pass
    try:
        window.set_focus()
    except Exception:
        pass
    time.sleep(0.4)


def _iter_clickable_controls(window) -> Iterable:
    for ct in ["Button", "Text", "MenuItem", "ListItem", "TabItem", "Hyperlink"]:
        try:
            for c in window.descendants(control_type=ct):
                yield c
        except Exception:
            continue


def click_by_keywords(window, keywords: Sequence[str]) -> bool:
    keys = [_normalize(k) for k in keywords if k.strip()]
    if not keys:
        return False

    for c in _iter_clickable_controls(window):
        try:
            text = _normalize(c.window_text() or "")
            if not text:
                continue
            if any(k in text for k in keys):
                c.click_input()
                time.sleep(0.7)
                return True
        except Exception:
            continue
    return False


def try_open_log_editor(desktop, title_re: str, send_keys) -> bool:
    sequences = [
        [["工作台", "应用", "效率套件"], ["日志", "工作日志"], ["写日志", "新建日志", "填写日志", "周报", "日报"]],
        [["日志", "工作日志"], ["写日志", "新建日志", "填写日志", "周报", "日报"]],
        [["写日志", "新建日志", "填写日志", "周报", "日报"]],
    ]

    for seq in sequences:
        ok_all = True
        for step in seq:
            hit = False
            for w in find_dingtalk_windows(desktop, title_re):
                if click_by_keywords(w, step):
                    hit = True
                    break
            if not hit:
                ok_all = False
                break
        if ok_all:
            return True

    # 键盘兜底：搜索“日志”
    try:
        send_keys("^k", pause=0.02)
        time.sleep(0.2)
        send_keys("日志", pause=0.02, with_spaces=True)
        send_keys("{ENTER}", pause=0.02)
        time.sleep(0.8)
    except Exception:
        pass

    for w in find_dingtalk_windows(desktop, title_re):
        if click_by_keywords(w, ["写日志", "新建日志", "填写日志", "周报", "日报", "日志"]):
            return True
    return False


def focus_possible_editor(desktop, title_re: str) -> bool:
    controls = []
    for w in find_dingtalk_windows(desktop, title_re):
        for ct in ["Document", "Edit"]:
            try:
                controls.extend(w.descendants(control_type=ct))
            except Exception:
                pass

    best = None
    best_area = -1
    for c in controls:
        try:
            if not c.is_visible() or not c.is_enabled():
                continue
            r = c.rectangle()
            width = max(0, r.right - r.left)
            height = max(0, r.bottom - r.top)
            area = width * height
            if width < 320 or height < 100:
                continue
            if area > best_area:
                best = c
                best_area = area
        except Exception:
            continue

    if best is None:
        return False

    try:
        best.click_input()
        time.sleep(0.2)
        best.set_focus()
        time.sleep(0.2)
        return True
    except Exception:
        return False


def _is_submit_text(text: str) -> bool:
    t = _normalize(text)
    if t in {"提交", "提交日志"}:
        return True
    return t.startswith("提交") and len(t) <= 4


def click_submit_button(desktop, title_re: str) -> bool:
    for w in find_dingtalk_windows(desktop, title_re):
        for c in _iter_clickable_controls(w):
            try:
                label = c.window_text() or ""
                if not _is_submit_text(label):
                    continue
                if hasattr(c, "is_visible") and not c.is_visible():
                    continue
                if hasattr(c, "is_enabled") and not c.is_enabled():
                    continue
                c.click_input()
                time.sleep(0.5)
                return True
            except Exception:
                continue
    return False


def scroll_and_click_submit(desktop, title_re: str, send_keys, max_scroll: int = 12) -> bool:
    if click_submit_button(desktop, title_re):
        return True

    for _ in range(max_scroll):
        try:
            send_keys("{PGDN}", pause=0.02)
        except Exception:
            pass
        time.sleep(0.25)
        if click_submit_button(desktop, title_re):
            return True

    try:
        send_keys("{END}", pause=0.02)
    except Exception:
        pass
    time.sleep(0.3)
    return click_submit_button(desktop, title_re)


def submit_to_dingtalk(
    report_text: str,
    title_re: str,
    dingtalk_exe: Optional[str],
    launch_timeout: float,
    manual_focus: bool,
    no_submit: bool,
    submit_shortcut: str,
    focus_wait: float,
) -> None:
    Desktop, send_keys = _import_pywinauto()
    desktop = Desktop(backend="uia")

    window = wait_for_dingtalk_window(desktop, title_re, 2)
    if window is None:
        print("[提示] 未检测到钉钉窗口，尝试自动启动...")
        started, tried = try_launch_dingtalk(dingtalk_exe)
        if not started:
            raise RuntimeError("未能自动启动钉钉。")
        window = wait_for_dingtalk_window(desktop, title_re, launch_timeout)
        if window is None:
            lines = "\n".join(f"- {x}" for x in tried)
            raise RuntimeError(f"钉钉可能已启动但未找到窗口，请先手动登录并保持主窗口可见。\n已尝试：\n{lines}")

    bring_to_front(window)

    if not manual_focus:
        opened = try_open_log_editor(desktop, title_re, send_keys)
        if not opened:
            print("[提示] 自动定位“日志”入口失败，将进入手动聚焦模式。")

        focused = focus_possible_editor(desktop, title_re)
        if not focused:
            print(f"[提示] 请在 {focus_wait:.0f} 秒内手动点击到钉钉日志输入框...")
            time.sleep(focus_wait)
    else:
        print(f"[提示] 请在 {focus_wait:.0f} 秒内手动点击到钉钉日志输入框...")
        time.sleep(focus_wait)

    set_clipboard_text(report_text)
    send_keys("^v", pause=0.02)
    time.sleep(0.35)

    if no_submit:
        print("已粘贴到当前输入框（未自动发送）。")
        return

    if scroll_and_click_submit(desktop, title_re, send_keys):
        print("已下拉并点击“提交”按钮。")
        return

    # 最终兜底：保留快捷键提交
    send_keys(submit_shortcut, pause=0.02)
    print("未找到“提交”按钮，已使用快捷键提交。")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="钉钉日志提交器（Windows UI 自动化）")
    parser.add_argument("--text", help="直接传入周报文本")
    parser.add_argument("--file", help="从文件读取周报文本（UTF-8）")
    parser.add_argument("--dingtalk-exe", help="钉钉客户端 exe 路径（可选）")
    parser.add_argument("--launch-timeout", type=float, default=25.0, help="自动启动后等待窗口秒数")
    parser.add_argument("--manual-focus", action="store_true", help="手动聚焦日志输入框后再粘贴")
    parser.add_argument("--no-submit", action="store_true", help="只粘贴，不自动发送")
    parser.add_argument("--title-re", default=r"(钉钉|DingTalk)", help="钉钉窗口标题正则")
    parser.add_argument("--submit-shortcut", default="^({ENTER})", help="发送快捷键，默认 Ctrl+Enter")
    parser.add_argument("--focus-wait", type=float, default=8.0, help="手动聚焦等待秒数")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        report_text = read_report_text(args.text, args.file)
        if not report_text:
            print("周报内容为空，已取消。")
            return 1

        submit_to_dingtalk(
            report_text=report_text,
            title_re=args.title_re,
            dingtalk_exe=args.dingtalk_exe,
            launch_timeout=args.launch_timeout,
            manual_focus=args.manual_focus,
            no_submit=args.no_submit,
            submit_shortcut=args.submit_shortcut,
            focus_wait=args.focus_wait,
        )
        return 0
    except KeyboardInterrupt:
        print("已取消。")
        return 1
    except Exception as e:
        print(f"提交失败：{e}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
