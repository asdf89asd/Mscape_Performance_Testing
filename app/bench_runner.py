#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""协议层性能测试总调度引擎：支持单项压测、全套件矩阵、并发干扰、实时 jtop 温度/功耗叠加采样与毫秒级中止。"""

import os
import shutil
import threading
import time
from typing import Any, Dict, List, Optional

from .benchmarks.can_bench import run_can_bench
from .benchmarks.eth_bench import run_eth_bench
from .benchmarks.gpio_bench import run_gpio_bench
from .benchmarks.i2c_bench import run_i2c_bench
from .benchmarks.interference_bench import run_interference_bench
from .benchmarks.modem5g_bench import run_5g_bench
from .benchmarks.pcie_wifi_bench import run_pcie_wifi_bench
from .benchmarks.serial_bench import run_serial_bench
from .benchmarks.spi_bench import run_spi_bench
from .benchmarks.usb_bench import run_usb_bench
from .diag_monitor import get_jtop_metrics
from .utils import LOG_BUS, NATIVE_BIN_DIR, NATIVE_SRC_DIR, abort_active_commands, run_cmd, ts_now

BENCH_META: Dict[str, Dict[str, Any]] = {
    "gpio": {"label": "GPIO 时序与频率", "fn": run_gpio_bench},
    "serial": {"label": "COM 口 (485/232)", "fn": run_serial_bench},
    "can": {"label": "CAN / CANFD 协议", "fn": run_can_bench},
    "usb": {"label": "USB 2.0/3.2 吞吐", "fn": run_usb_bench},
    "ethernet": {"label": "Ethernet 深度打流", "fn": run_eth_bench},
    "spi": {"label": "SPI 频率与误码", "fn": run_spi_bench},
    "i2c": {"label": "I2C 事务与 NACK", "fn": run_i2c_bench},
    "modem5g": {"label": "5G 模组协议与射频", "fn": run_5g_bench},
    "pcie_wifi": {"label": "PCIe / NVMe & WiFi", "fn": run_pcie_wifi_bench},
    "interference": {"label": "并发交叉干扰对照", "fn": run_interference_bench},
}

# 三档测试剖面预设（快速摸底 / 标准 DVT / 极限烤机）
PRESET_PARAMS: Dict[str, Dict[str, Dict[str, Any]]] = {
    "quick": {
        "gpio": {"samples": 80, "freqs_hz": [10, 100, 500, 1000], "pulses_per_step": 15, "glitch_hold_s": 0.4},
        "serial": {"baudrates": [115200, 460800, 921600], "frame_size": 64, "frame_count": 15, "test_turnaround": True},
        "can": {"load_steps": [20, 50, 80], "step_duration_s": 1.0},
        "usb": {"seq_mb": 64, "rand_ios": 150, "concurrent_ports": True},
        "ethernet": {"duration_s": 4, "parallel": 4, "udp_matrix": True, "udp_bw_mbps": 300},
        "spi": {"freqs_mhz": [1, 5, 10, 20], "rounds": 15, "block_size": 1024},
        "i2c": {"transactions": 200},
        "modem5g": {"ping_count": 20, "duration_s": 5, "test_reconnect": False},
        "pcie_wifi": {"nvme_mb": 128},
    },
    "standard": {
        "gpio": {"samples": 200, "freqs_hz": [10, 50, 100, 250, 500, 1000, 2000, 5000], "pulses_per_step": 30, "glitch_hold_s": 1.0},
        "serial": {"baudrates": [9600, 115200, 230400, 460800, 921600], "frame_size": 128, "frame_count": 30, "test_turnaround": True},
        "can": {"load_steps": [10, 30, 50, 70, 85, 95], "step_duration_s": 1.5},
        "usb": {"seq_mb": 128, "rand_ios": 400, "concurrent_ports": True},
        "ethernet": {"duration_s": 8, "parallel": 4, "udp_matrix": True, "udp_bw_mbps": 500},
        "spi": {"freqs_mhz": [1, 5, 10, 20, 30, 40], "rounds": 25, "block_size": 2048},
        "i2c": {"transactions": 500},
        "modem5g": {"ping_count": 40, "duration_s": 8, "test_reconnect": False},
        "pcie_wifi": {"nvme_mb": 256},
    },
    "extreme": {
        "gpio": {"samples": 600, "freqs_hz": [10, 50, 100, 250, 500, 1000, 2000, 5000, 10000], "pulses_per_step": 50, "glitch_hold_s": 3.0},
        "serial": {"baudrates": [9600, 115200, 230400, 460800, 921600, 1000000, 2000000], "frame_size": 256, "frame_count": 60, "test_turnaround": True},
        "can": {"load_steps": [10, 30, 50, 70, 85, 95], "step_duration_s": 3.0},
        "usb": {"seq_mb": 256, "rand_ios": 1000, "concurrent_ports": True},
        "ethernet": {"duration_s": 15, "parallel": 8, "udp_matrix": True, "udp_bw_mbps": 1000},
        "spi": {"freqs_mhz": [1, 5, 10, 20, 30, 40, 50], "rounds": 50, "block_size": 4096},
        "i2c": {"transactions": 1500},
        "modem5g": {"ping_count": 80, "duration_s": 15, "test_reconnect": True},
        "pcie_wifi": {"nvme_mb": 512},
    },
}


class BenchRunner:
    """线程安全的协议性能压测调度器。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._state: Dict[str, Any] = {
            "running": False,
            "model": "",
            "preset": "standard",
            "queue": [],
            "active_module": "",
            "progress_pct": 0,
            "progress_text": "待机",
            "started_at": "",
            "finished_at": "",
            "results": {},
            "jtop_trace": [],
        }

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "running": self._state["running"],
                "model": self._state["model"],
                "preset": self._state["preset"],
                "queue": list(self._state["queue"]),
                "active_module": self._state["active_module"],
                "progress_pct": self._state["progress_pct"],
                "progress_text": self._state["progress_text"],
                "started_at": self._state["started_at"],
                "finished_at": self._state["finished_at"],
                "results": dict(self._state["results"]),
                "jtop_trace": list(self._state["jtop_trace"][-120:]),
            }

    def clear_results(self) -> Dict[str, Any]:
        with self._lock:
            if self._state["running"]:
                return {"ok": False, "error": "测试运行中，无法清空结果"}
            self._state["results"] = {}
            self._state["jtop_trace"] = []
            self._state["progress_pct"] = 0
            self._state["progress_text"] = "已清空"
            return {"ok": True}

    def stop(self) -> Dict[str, Any]:
        self._cancel.set()
        abort_active_commands()
        LOG_BUS.log("runner", "收到停止指令，正在中止当前协议压测任务...", "WARN")
        return {"ok": True}

    def start(
        self,
        modules: List[str],
        profile: Dict[str, Any],
        preset: str = "standard",
        params_map: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        valid = [m for m in (modules or []) if m in BENCH_META]
        if not valid:
            return {"ok": False, "error": "未指定有效的协议性能测试模块"}
        with self._lock:
            if self._state["running"]:
                return {"ok": False, "error": "当前已有压测任务在运行，请先停止后再启动"}
            self._cancel.clear()
            self._state["running"] = True
            self._state["model"] = str((profile or {}).get("model") or "未配置")
            self._state["preset"] = preset if preset in PRESET_PARAMS else "standard"
            self._state["queue"] = list(valid)
            self._state["active_module"] = valid[0]
            self._state["progress_pct"] = 1
            self._state["progress_text"] = "准备启动 {} 项协议性能测试...".format(len(valid))
            self._state["started_at"] = ts_now()
            self._state["finished_at"] = ""
            self._state["jtop_trace"] = []

        t = threading.Thread(
            target=self._worker,
            args=(valid, profile or {}, self._state["preset"], params_map or {}),
            daemon=True,
        )
        self._thread = t
        t.start()
        return {"ok": True, "queue": valid, "preset": self._state["preset"]}

    def _worker(
        self,
        modules: List[str],
        profile: Dict[str, Any],
        preset: str,
        params_map: Dict[str, Dict[str, Any]],
    ):
        stop_jtop = threading.Event()
        t_start = time.time()

        def _jtop_sampler():
            while not stop_jtop.is_set() and not self._cancel.is_set():
                try:
                    m = get_jtop_metrics()
                    pt = {
                        "t": round(time.time() - t_start, 1),
                        "cpu": m.get("cpu_avg_pct", 0.0),
                        "gpu": m.get("gpu_pct", 0.0),
                        "temp": m.get("max_temp_c", 0.0),
                        "power": m.get("total_power_w", 0.0),
                    }
                    with self._lock:
                        self._state["jtop_trace"].append(pt)
                except Exception:
                    pass
                stop_jtop.wait(1.0)

        j_th = threading.Thread(target=_jtop_sampler, daemon=True)
        j_th.start()

        try:
            preset_cfg = PRESET_PARAMS.get(preset, PRESET_PARAMS["standard"])
            total = len(modules)
            for idx, mod in enumerate(modules):
                if self._cancel.is_set():
                    break
                meta = BENCH_META[mod]
                with self._lock:
                    self._state["active_module"] = mod
                    self._state["progress_text"] = "[{}/{}] 正在执行 {}...".format(idx + 1, total, meta["label"])
                    self._state["progress_pct"] = int((idx / float(total)) * 100)

                def _cb(msg: str, sub_pct: int, _i=idx):
                    overall = int(((_i + max(0, min(100, sub_pct)) / 100.0) / float(total)) * 100)
                    with self._lock:
                        self._state["progress_pct"] = overall
                        self._state["progress_text"] = "[{}/{}] {}".format(_i + 1, total, msg)

                merged_params = dict(preset_cfg.get(mod) or {})
                merged_params.update(params_map.get(mod) or {})
                try:
                    res = meta["fn"](profile, merged_params, cancel_event=self._cancel, progress_cb=_cb)
                except Exception as e:
                    LOG_BUS.log(mod, "执行异常: {}".format(e), "FAIL")
                    res = {
                        "module": mod,
                        "title": meta["label"],
                        "passed": False,
                        "grade": "FAIL",
                        "summary": "模块执行异常: {}".format(e),
                        "duration_s": 0.0,
                        "started_at": ts_now(),
                        "finished_at": ts_now(),
                        "kpis": [],
                        "errors": {"exception": 1},
                        "latency": {},
                        "series": {"points": []},
                        "matrix": {"columns": [], "rows": []},
                        "diagnostics": [str(e)],
                    }
                with self._lock:
                    self._state["results"][mod] = res
        finally:
            stop_jtop.set()
            with self._lock:
                self._state["running"] = False
                self._state["active_module"] = ""
                self._state["progress_pct"] = 100 if not self._cancel.is_set() else self._state["progress_pct"]
                self._state["progress_text"] = "已中止" if self._cancel.is_set() else "全部协议测试完成"
                self._state["finished_at"] = ts_now()
            LOG_BUS.log("runner", self._state["progress_text"], "WARN" if self._cancel.is_set() else "PASS")


def compile_native_probe() -> Dict[str, Any]:
    """在目标 Jetson 板卡具备 gcc 时就地编译可选微秒级原生 C 探针。"""
    src = os.path.join(NATIVE_SRC_DIR, "gpio_can_probe.c")
    out = os.path.join(NATIVE_BIN_DIR, "gpio_can_probe")
    if not os.path.isfile(src):
        return {"ok": False, "error": "未找到探针源码 native_src/gpio_can_probe.c"}
    if not shutil.which("gcc"):
        return {"ok": False, "error": "当前系统未安装 gcc，将继续使用纯 Python 标准引擎"}
    r = run_cmd(["gcc", "-O2", "-Wall", "-o", out, src], timeout=20)
    if r.returncode == 0 and os.path.isfile(out):
        try:
            os.chmod(out, 0o755)
        except Exception:
            pass
        LOG_BUS.log("system", "高精度原生 C 探针编译成功: {}".format(out), "PASS")
        return {"ok": True, "path": out}
    return {"ok": False, "error": (r.stderr or r.stdout).strip()}


BENCH_RUNNER = BenchRunner()
