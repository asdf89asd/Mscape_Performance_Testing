#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通用工具：目录管理、全局实时日志总线、可中止命令执行与文件读取。"""

import os
import re
import signal
import subprocess
import threading
import time
from collections import deque
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Set

try:
    import pwd
except ImportError:
    pwd = None  # Windows 本地测试兼容

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROFILES_DIR = os.path.join(BASE_DIR, "profiles")
BASELINES_DIR = os.path.join(BASE_DIR, "baselines")
REPORTS_DIR = os.path.join(BASE_DIR, "reports")
LOGS_DIR = os.path.join(BASE_DIR, "logs")
ASSETS_DIR = os.path.join(BASE_DIR, "assets")
WEB_DIR = os.path.join(BASE_DIR, "web")
NATIVE_SRC_DIR = os.path.join(BASE_DIR, "native_src")
NATIVE_BIN_DIR = os.path.join(BASE_DIR, "assets", "native_bins")

for _d in (PROFILES_DIR, BASELINES_DIR, REPORTS_DIR, LOGS_DIR, ASSETS_DIR, NATIVE_BIN_DIR):
    os.makedirs(_d, exist_ok=True)


def ts_now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def ts_file() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


class LogBus:
    """线程安全的全局实时日志与通道日志总线。"""

    def __init__(self, maxlen: int = 4000):
        self._lock = threading.Lock()
        self._entries: deque = deque(maxlen=maxlen)
        self._channels: Dict[str, deque] = {}
        self._seq = 0
        self._session_file: Optional[str] = None
        self._listeners: List[Callable[[Dict[str, Any]], None]] = []

    def add_listener(self, cb: Callable[[Dict[str, Any]], None]):
        with self._lock:
            if cb not in self._listeners:
                self._listeners.append(cb)

    def set_session_file(self, path: Optional[str]):
        with self._lock:
            self._session_file = path

    def log(self, module: str, message: str, level: str = "INFO") -> Dict[str, Any]:
        ch = (module or "system").lower()
        entry = {
            "seq": 0,
            "ts": ts_now(),
            "module": module,
            "channel": ch,
            "level": level.upper(),
            "message": str(message),
        }
        with self._lock:
            self._seq += 1
            entry["seq"] = self._seq
            self._entries.append(entry)
            q = self._channels.get(ch)
            if q is None:
                q = deque(maxlen=300)
                self._channels[ch] = q
            q.append(entry)
            listeners = list(self._listeners)
            if self._session_file:
                try:
                    with open(self._session_file, "a", encoding="utf-8") as fp:
                        fp.write("[{}] [{}] [{}] {}\n".format(
                            entry["ts"], entry["level"], entry["module"], entry["message"]
                        ))
                except Exception:
                    pass
        for cb in listeners:
            try:
                cb(entry)
            except Exception:
                pass
        return entry

    def since(self, after_seq: int = 0, limit: int = 400) -> Dict[str, Any]:
        with self._lock:
            items = [e for e in self._entries if e["seq"] > after_seq]
            if len(items) > limit:
                items = items[-limit:]
            return {"last_seq": self._seq, "items": items}

    def get_channel_logs(self, channels: List[str], limit: int = 80) -> Dict[str, List[Dict[str, Any]]]:
        with self._lock:
            out: Dict[str, List[Dict[str, Any]]] = {}
            for ch in channels:
                q = self._channels.get(ch)
                out[ch] = list(q)[-limit:] if q else []
            return out

    def clear(self):
        with self._lock:
            self._entries.clear()
            self._channels.clear()


LOG_BUS = LogBus()

_ACTIVE_CMD_LOCK = threading.Lock()
_ACTIVE_CMD_PROCS: Set[subprocess.Popen] = set()


def abort_active_commands():
    """强制终止当前所有通过 run_cmd 启动的外部子进程，确保停止按钮即时生效。"""
    with _ACTIVE_CMD_LOCK:
        procs = list(_ACTIVE_CMD_PROCS)
    for proc in procs:
        if proc.poll() is None:
            try:
                if hasattr(os, "killpg"):
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                else:
                    proc.terminate()
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass
    time.sleep(0.1)
    for proc in procs:
        if proc.poll() is None:
            try:
                if hasattr(os, "killpg"):
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                else:
                    proc.kill()
            except Exception:
                pass


def run_cmd(
    cmd,
    timeout: float = 30.0,
    env: Optional[Dict[str, str]] = None,
    cwd: Optional[str] = None,
    shell: Optional[bool] = None,
    cancel_event: Optional[threading.Event] = None,
) -> subprocess.CompletedProcess:
    """跨 Python 3.6~3.14 兼容的系统命令执行器，支持 cancel_event 毫秒级中止。"""
    if shell is None:
        shell = isinstance(cmd, str)
    if cancel_event and cancel_event.is_set():
        return subprocess.CompletedProcess(cmd, 130, "", "测试已停止")

    popen_kwargs: Dict[str, Any] = {
        "shell": shell,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "universal_newlines": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": env,
        "cwd": cwd,
    }
    if hasattr(os, "setsid"):
        popen_kwargs["preexec_fn"] = os.setsid

    try:
        proc = subprocess.Popen(cmd, **popen_kwargs)
    except FileNotFoundError as e:
        return subprocess.CompletedProcess(cmd, 127, "", "命令不存在: {}".format(e))
    except Exception as e:
        return subprocess.CompletedProcess(cmd, 1, "", str(e))

    with _ACTIVE_CMD_LOCK:
        _ACTIVE_CMD_PROCS.add(proc)

    deadline = time.time() + float(timeout)
    try:
        while proc.poll() is None:
            if cancel_event and cancel_event.is_set():
                try:
                    if hasattr(os, "killpg"):
                        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    else:
                        proc.terminate()
                except Exception:
                    proc.terminate()
                try:
                    out, err = proc.communicate(timeout=1.0)
                except Exception:
                    proc.kill()
                    out, err = proc.communicate()
                return subprocess.CompletedProcess(cmd, 130, out or "", "测试已被用户中止")
            if time.time() >= deadline:
                try:
                    if hasattr(os, "killpg"):
                        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    else:
                        proc.terminate()
                except Exception:
                    proc.terminate()
                try:
                    out, err = proc.communicate(timeout=1.0)
                except Exception:
                    proc.kill()
                    out, err = proc.communicate()
                return subprocess.CompletedProcess(cmd, 124, out or "", "{}\n命令执行超时 ({}s)".format(err or "", timeout).strip())
            time.sleep(0.06)
        out, err = proc.communicate()
        return subprocess.CompletedProcess(cmd, proc.returncode, out or "", err or "")
    finally:
        with _ACTIVE_CMD_LOCK:
            _ACTIVE_CMD_PROCS.discard(proc)


def read_text(path: str, default: str = "") -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except Exception:
        return default


def get_primary_mac() -> str:
    """获取主以太网卡 MAC 地址（用于报告命名）。"""
    net_dir = "/sys/class/net"
    if not os.path.isdir(net_dir):
        return "unknown"
    candidates = sorted(
        n for n in os.listdir(net_dir)
        if n.startswith(("eth", "mgbe", "enp", "eno"))
    )
    for iface in candidates:
        mac = read_text(os.path.join(net_dir, iface, "address")).replace(":", "")
        if mac and mac != "000000000000":
            return mac
    return "unknown"


def get_app_version() -> str:
    v = read_text(os.path.join(BASE_DIR, "VERSION"), "1.0.0")
    return v or "1.0.0"


def get_deb_package_info() -> Dict[str, Any]:
    ver = get_app_version()
    r = run_cmd("dpkg-query -W -f='${Status}|${Version}' jetson-protocol-bench 2>/dev/null", timeout=3)
    if r.returncode == 0 and "installed" in r.stdout:
        parts = r.stdout.strip().split("|")
        return {"package": "jetson-protocol-bench", "installed": True, "version": parts[-1] if parts else ver, "status": "已安装"}
    return {"package": "jetson-protocol-bench", "installed": False, "version": ver, "status": "开发/绿色运行"}


def parse_dmesg_since(keyword_regex: str, tail_lines: int = 300) -> List[str]:
    """提取最近内核日志中匹配正则的异常行（用于捕获 USB Reset / PCIe AER / CAN Bus-Off 等）。"""
    r = run_cmd("dmesg -T 2>/dev/null | tail -n {}".format(int(tail_lines)), timeout=4)
    if r.returncode != 0 or not r.stdout:
        r = run_cmd("dmesg 2>/dev/null | tail -n {}".format(int(tail_lines)), timeout=4)
    if not r.stdout:
        return []
    pat = re.compile(keyword_regex, re.I)
    return [ln.strip() for ln in r.stdout.splitlines() if pat.search(ln)]
