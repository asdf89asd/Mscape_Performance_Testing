#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""(10) 多接口并发交叉干扰测试模块（研发 DVT 杀手锏）：
- 阶段 1（空载静默基线）：依次单独运行所选接口的轻量化协议性能测试，记录各接口空载吞吐、P99 延迟与协议错误数；
- 阶段 2（全负载并发干扰）：后台拉起 CPU 满载 + 内置 GPU CUBLAS 满载（自动识别 Thor/Orin），同时并发运行全部所选接口压测，同步监控 jtop 峰值温度与峰值功耗；
- 阶段 3（自动劣化分析）：逐项对比「空载 vs 全负载并发」的性能降幅(%)与新增协议错误数，精准揪出 EMI 串扰、电源纹波跌落、中断抢占与散热降频问题。
"""

import os
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from ..compat import detect_jetson_platform
from ..diag_monitor import get_jtop_metrics
from ..stats import compare_metric_delta, summarize_samples
from ..utils import ASSETS_DIR, LOG_BUS, ts_now
from .can_bench import run_can_bench
from .eth_bench import run_eth_bench
from .gpio_bench import run_gpio_bench
from .i2c_bench import run_i2c_bench
from .modem5g_bench import run_5g_bench
from .serial_bench import run_serial_bench
from .spi_bench import run_spi_bench
from .usb_bench import run_usb_bench

INTERFERENCE_DISPATCH = {
    "gpio": ("GPIO 时序", run_gpio_bench, {"samples": 80, "freqs_hz": [50, 250, 1000], "pulses_per_step": 15, "glitch_hold_s": 0.4}),
    "serial": ("COM 485/232", run_serial_bench, {"baudrates": [115200, 460800], "frame_count": 20, "test_turnaround": False}),
    "can": ("CAN/CANFD", run_can_bench, {"load_steps": [30, 70], "step_duration_s": 1.0}),
    "ethernet": ("Ethernet", run_eth_bench, {"duration_s": 4, "udp_matrix": False}),
    "usb": ("USB 3.2", run_usb_bench, {"seq_mb": 64, "rand_ios": 150}),
    "spi": ("SPI 总线", run_spi_bench, {"freqs_mhz": [5, 10, 20], "rounds": 15}),
    "i2c": ("I2C 总线", run_i2c_bench, {"transactions": 200}),
    "modem5g": ("5G 模组", run_5g_bench, {"ping_count": 20, "duration_s": 4}),
}


class _BackgroundStressLoad:
    """并发干扰阶段在后台运行 CPU + 内置 GPU CUBLAS 满载噪声源，测试结束时无条件清理。"""

    def __init__(self, enable_cpu: bool = True, enable_gpu: bool = True):
        self.enable_cpu = enable_cpu
        self.enable_gpu = enable_gpu
        self._procs: List[subprocess.Popen] = []
        self._stop = threading.Event()
        self._cpu_threads: List[threading.Thread] = []
        self.peak_temp_c = 0.0
        self.peak_power_w = 0.0
        self._mon_thread: Optional[threading.Thread] = None

    def start(self):
        if self.enable_cpu:
            ncpu = max(2, (os.cpu_count() or 4) - 1)
            if shutil.which("stress"):
                try:
                    self._procs.append(subprocess.Popen(
                        ["stress", "--cpu", str(ncpu), "--timeout", "180"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    ))
                except Exception:
                    pass
            else:
                def _burn():
                    x = 1.0001
                    while not self._stop.is_set():
                        x = (x * 1.000001) % 1000.0
                for _ in range(min(4, ncpu)):
                    th = threading.Thread(target=_burn, daemon=True)
                    th.start()
                    self._cpu_threads.append(th)

        if self.enable_gpu:
            plat = detect_jetson_platform()
            bin_name = "matrixMulCUBLAS-thor" if plat.get("is_thor") else "matrixMulCUBLAS"
            bin_path = os.path.join(ASSETS_DIR, "stress_bins", bin_name)
            if os.path.isfile(bin_path) and os.name != "nt":
                try:
                    os.chmod(bin_path, 0o755)
                    self._procs.append(subprocess.Popen(
                        [bin_path, "-sizemult=8"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    ))
                except Exception:
                    pass

        def _mon():
            while not self._stop.is_set():
                try:
                    m = get_jtop_metrics()
                    if m.get("max_temp_c") and float(m["max_temp_c"]) > self.peak_temp_c:
                        self.peak_temp_c = float(m["max_temp_c"])
                    if m.get("total_power_w") and float(m["total_power_w"]) > self.peak_power_w:
                        self.peak_power_w = float(m["total_power_w"])
                except Exception:
                    pass
                self._stop.wait(0.8)

        self._mon_thread = threading.Thread(target=_mon, daemon=True)
        self._mon_thread.start()

    def stop(self):
        self._stop.set()
        for p in self._procs:
            if p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=1.5)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
        self._procs.clear()


def run_interference_bench(
    profile: Dict[str, Any],
    params: Optional[Dict[str, Any]] = None,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[str, int], None]] = None,
) -> Dict[str, Any]:
    """执行「空载单测 vs 全负载并发干扰」对照实验并输出性能劣化评估报告。"""
    started_at = ts_now()
    t0 = time.time()
    cfg = params or {}
    items = [k for k in (cfg.get("items") or ["gpio", "serial", "can", "ethernet"]) if k in INTERFERENCE_DISPATCH]
    if not items:
        items = ["gpio", "serial", "can", "ethernet"]
    enable_cpu = bool(cfg.get("enable_cpu_stress", True))
    enable_gpu = bool(cfg.get("enable_gpu_stress", True))

    LOG_BUS.log("interference", "启动多接口并发交叉干扰测试: 对比项={}, 叠加CPU={}, 叠加GPU={}".format(
        items, enable_cpu, enable_gpu
    ), "INFO")

    baseline_map: Dict[str, Dict[str, Any]] = {}
    for idx, key in enumerate(items):
        if cancel_event and cancel_event.is_set():
            break
        label, fn, sub_params = INTERFERENCE_DISPATCH[key]
        if progress_cb:
            progress_cb("阶段1/2 空载基线测试: {}...".format(label), int((idx / float(len(items))) * 45))
        merged_p = dict(sub_params)
        merged_p.update((cfg.get("module_params") or {}).get(key) or {})
        baseline_map[key] = fn(profile, merged_p, cancel_event=cancel_event)

    loaded_map: Dict[str, Dict[str, Any]] = {}
    stress = _BackgroundStressLoad(enable_cpu=enable_cpu, enable_gpu=enable_gpu)
    if not (cancel_event and cancel_event.is_set()):
        if progress_cb:
            progress_cb("阶段2/2 启动 CPU/GPU + 全接口并发交叉干扰...", 55)
        stress.start()
        time.sleep(0.6)
        try:
            threads: List[threading.Thread] = []

            def _run_one(k: str):
                _, fn, sub_params = INTERFERENCE_DISPATCH[k]
                merged_p = dict(sub_params)
                merged_p.update((cfg.get("module_params") or {}).get(k) or {})
                loaded_map[k] = fn(profile, merged_p, cancel_event=cancel_event)

            for key in items:
                th = threading.Thread(target=_run_one, args=(key,), daemon=True)
                th.start()
                threads.append(th)
            for th in threads:
                th.join()
        finally:
            stress.stop()

    rows: List[List[Any]] = []
    points: List[Dict[str, Any]] = []
    diagnostics: List[str] = []
    worst_degrade_pct = 0.0
    new_errors_total = 0

    for key in items:
        label = INTERFERENCE_DISPATCH[key][0]
        b = baseline_map.get(key) or {}
        c = loaded_map.get(key) or {}
        b_kpi = (b.get("kpis") or [{}])[0]
        c_kpi = (c.get("kpis") or [{}])[0]
        b_val = b_kpi.get("value")
        c_val = c_kpi.get("value")
        cmp_res = compare_metric_delta(b_val, c_val, higher_is_better=bool(b_kpi.get("higher_is_better", True)))

        b_err = sum(v for v in (b.get("errors") or {}).values() if isinstance(v, (int, float)))
        c_err = sum(v for v in (c.get("errors") or {}).values() if isinstance(v, (int, float)))
        err_inc = max(0, int(round(c_err - b_err)))
        new_errors_total += err_inc

        pct = cmp_res.get("pct") or 0.0
        if cmp_res["status"] in ("degraded", "degraded_severe") and abs(pct) > worst_degrade_pct:
            worst_degrade_pct = abs(pct)

        if err_inc > 0:
            diagnostics.append("干扰敏感告警：[{}] 在并发满载下新增 {} 个协议层错误（空载={} -> 并发={}），存在 EMI/供电/中断抢占风险！".format(
                label, err_inc, int(b_err), int(c_err)
            ))
        elif cmp_res["status"] == "degraded_severe":
            diagnostics.append("性能劣化告警：[{}] 核心指标 ({}) 在并发满载下劣化 {:+.1f}%！".format(label, b_kpi.get("label", ""), pct))

        unit = b_kpi.get("unit", "")
        rows.append([
            label,
            b_kpi.get("label", "主指标"),
            "{} {}".format(b_val if b_val is not None else "-", unit),
            "{} {}".format(c_val if c_val is not None else "-", unit),
            "{:+.1f}%".format(pct) if cmp_res.get("pct") is not None else "-",
            "{} -> {} (+{})".format(int(b_err), int(c_err), err_inc),
            "FAIL" if (err_inc > 0 or cmp_res["status"] == "degraded_severe") else ("WARN" if cmp_res["status"] == "degraded" else "PASS"),
        ])
        points.append({"x": label, "y": round(pct, 1), "y2": float(err_inc)})

    if not diagnostics:
        diagnostics.append("并发交叉干扰测试全部平稳通过，CPU/GPU 与多接口满载并行未引发明显协议误码或严重劣化。")

    passed = (new_errors_total == 0 and worst_degrade_pct < 20.0)
    grade = "A" if (passed and worst_degrade_pct < 8.0) else ("B" if passed else "FAIL")

    return {
        "module": "interference",
        "title": "多接口并发交叉干扰对照测试",
        "passed": passed,
        "grade": grade,
        "summary": "对比 {} 项接口 | 最大劣化 {:.1f}% | 并发新增错误 {} | 峰值温度 {:.1f}°C / 功耗 {:.1f}W".format(
            len(items), worst_degrade_pct, new_errors_total, stress.peak_temp_c, stress.peak_power_w
        ),
        "duration_s": round(time.time() - t0, 2),
        "started_at": started_at,
        "finished_at": ts_now(),
        "kpis": [
            {"key": "intf_worst_degrade_pct", "label": "最大性能劣化", "value": round(worst_degrade_pct, 1), "unit": "%", "higher_is_better": False},
            {"key": "intf_new_errors", "label": "并发新增协议错误", "value": float(new_errors_total), "unit": "次", "higher_is_better": False},
            {"key": "intf_peak_temp_c", "label": "并发峰值温度", "value": round(stress.peak_temp_c, 1), "unit": "°C", "higher_is_better": False},
            {"key": "intf_peak_power_w", "label": "并发峰值功耗", "value": round(stress.peak_power_w, 1), "unit": "W", "higher_is_better": False},
        ],
        "errors": {
            "new_errors_under_load": new_errors_total,
            "worst_degrade_pct": round(worst_degrade_pct, 1),
        },
        "latency": summarize_samples([], unit="ms"),
        "series": {
            "title": "全负载并发相对空载基线性能变化(%) & 新增错误数",
            "x_label": "接口模块",
            "y_label": "性能变化(%)",
            "y2_label": "新增错误",
            "points": points,
        },
        "matrix": {
            "columns": ["接口模块", "对比指标", "空载单测基线", "并发满载实测", "变化幅度", "协议错误(空->并)", "判定"],
            "rows": rows,
        },
        "diagnostics": diagnostics,
    }
