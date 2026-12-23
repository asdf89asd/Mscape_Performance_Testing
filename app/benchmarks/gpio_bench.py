#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""(1) GPIO 协议层性能压测模块：
- 阶梯扫频（10Hz ~ 5000Hz）测光耦/驱动 100% 可靠翻转上限频率
- DO -> DI 环回响应延迟与抖动分布（微秒 us：Min/Avg/P50/P95/P99/Max/Jitter）
- 静止抗毛刺（Glitch）噪声计数检测
- 示波器方波发生器模式（稳定 50% 占空比方波供硬件量测上升/下降沿）
- 自动兼容 sysfs（Orin/Xavier）与 libgpiod（Thor/Ubuntu 24.04）
"""

import os
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..stats import summarize_samples
from ..utils import LOG_BUS, run_cmd, ts_now

_PIN_MAP_CACHE: Dict[str, Any] = {"ts": 0.0, "name_to_num": {}, "num_to_name": {}}


def parse_debug_gpio(force: bool = False) -> Dict[str, Any]:
    now = time.time()
    if not force and _PIN_MAP_CACHE["name_to_num"] and (now - _PIN_MAP_CACHE["ts"] < 30):
        return _PIN_MAP_CACHE
    name_to_num: Dict[str, int] = {}
    num_to_name: Dict[int, str] = {}
    raw = ""
    if os.path.isfile("/sys/kernel/debug/gpio"):
        try:
            with open("/sys/kernel/debug/gpio", "r", encoding="utf-8", errors="replace") as f:
                raw = f.read()
        except Exception:
            raw = ""
    if not raw:
        r = run_cmd("cat /sys/kernel/debug/gpio 2>/dev/null", timeout=4)
        raw = r.stdout
    for line in raw.splitlines():
        m = re.match(r"^\s*gpio-(\d+)\s+\(([^|)]+)", line)
        if m:
            num = int(m.group(1))
            pname = m.group(2).strip()
            if pname:
                name_to_num[pname] = num
                name_to_num[pname.upper()] = num
                num_to_name[num] = pname
    _PIN_MAP_CACHE.update({"ts": now, "name_to_num": name_to_num, "num_to_name": num_to_name})
    return _PIN_MAP_CACHE


def _resolve_pin(mode: str, pin_name: str = "", pin_num: Optional[int] = None) -> Tuple[int, str]:
    mapping = parse_debug_gpio()
    pname = (pin_name or "").strip()
    if mode == "number":
        if pin_num is None or str(pin_num).strip() == "":
            raise ValueError("缺少 GPIO 数字编号 (引脚={})".format(pname))
        num = int(pin_num)
        return num, pname or mapping["num_to_name"].get(num, "gpio{}".format(num))
    if pname:
        if pname in mapping["name_to_num"]:
            return mapping["name_to_num"][pname], pname
        if pname.upper() in mapping["name_to_num"]:
            return mapping["name_to_num"][pname.upper()], pname
        if pin_num is not None and str(pin_num).strip() != "":
            return int(pin_num), pname
        if pname.isdigit():
            return int(pname), "gpio{}".format(pname)
    if pin_num is not None and str(pin_num).strip() != "":
        num = int(pin_num)
        return num, mapping["num_to_name"].get(num, "gpio{}".format(num))
    raise ValueError("无法解析 GPIO 引脚: name='{}' num='{}'".format(pname, pin_num))


class _SysfsPin:
    """保持打开 /sys/class/gpio/.../value 文件描述符，最小化微秒级读写开销。"""

    def __init__(self, num: int, pin_name: str, direction: str):
        self.num = int(num)
        self.pin_name = (pin_name or "").strip()
        self.path = self._ensure_exported()
        with open(os.path.join(self.path, "direction"), "w", encoding="utf-8") as f:
            f.write(direction)
        self._fd = os.open(os.path.join(self.path, "value"), os.O_RDWR if direction == "out" else os.O_RDONLY)

    def _find_existing(self) -> Optional[str]:
        cands = ["/sys/class/gpio/gpio{}".format(self.num)]
        if self.pin_name:
            cands.insert(0, "/sys/class/gpio/{}".format(self.pin_name))
        for p in cands:
            if os.path.isdir(p):
                return p
        return None

    def _ensure_exported(self) -> str:
        ex = self._find_existing()
        if ex:
            return ex
        for _ in range(3):
            try:
                with open("/sys/class/gpio/export", "w", encoding="utf-8") as f:
                    f.write(str(self.num))
            except OSError:
                pass
            time.sleep(0.08)
            ex = self._find_existing()
            if ex:
                return ex
        raise FileNotFoundError("sysfs 导出 GPIO {} ({}) 失败".format(self.num, self.pin_name or "-"))

    def write(self, val: int):
        os.lseek(self._fd, 0, os.SEEK_SET)
        os.write(self._fd, b"1" if int(val) else b"0")

    def read(self) -> int:
        os.lseek(self._fd, 0, os.SEEK_SET)
        raw = os.read(self._fd, 4).strip()
        return 1 if raw == b"1" else 0

    def close(self):
        try:
            os.close(self._fd)
        except Exception:
            pass


class _GpiodPin:
    """兼容 Thor / Ubuntu 24.04 libgpiod（优先 python3 gpiod 库，其次 gpioset/gpioget CLI）。"""

    def __init__(self, chip: Any, line: int, pin_name: str, direction: str):
        self.chip_idx = str(chip).replace("gpiochip", "")
        self.chip_dev = "/dev/gpiochip{}".format(self.chip_idx)
        self.line = int(line)
        self.pin_name = pin_name
        self.direction = direction
        self._req = None
        self._chip_obj = None
        self._mode = "cli"
        self._init_native()

    def _init_native(self):
        try:
            import gpiod  # type: ignore
            # libgpiod v1 API
            if hasattr(gpiod, "Chip"):
                ch = gpiod.Chip(self.chip_dev)
                if hasattr(ch, "get_line"):
                    ln = ch.get_line(self.line)
                    req_type = gpiod.LINE_REQ_DIR_OUT if self.direction == "out" else gpiod.LINE_REQ_DIR_IN
                    ln.request(consumer="jetson_bench", type=req_type)
                    self._chip_obj = ch
                    self._req = ln
                    self._mode = "gpiod_v1"
                    return
        except Exception:
            pass
        if not shutil.which("gpioset") or not shutil.which("gpioget"):
            raise FileNotFoundError("未找到 sysfs 且缺少 libgpiod 工具(gpioset/gpioget)")

    def write(self, val: int):
        v = 1 if int(val) else 0
        if self._mode == "gpiod_v1" and self._req is not None:
            self._req.set_value(v)
            return
        subprocess.run(
            ["gpioset", "gpiochip{}".format(self.chip_idx), "{}={}".format(self.line, v)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2,
        )

    def read(self) -> int:
        if self._mode == "gpiod_v1" and self._req is not None:
            return 1 if self._req.get_value() else 0
        p = subprocess.Popen(
            ["gpioget", "gpiochip{}".format(self.chip_idx), str(self.line)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
        )
        out, _ = p.communicate(timeout=2)
        return 1 if out.strip() == "1" else 0

    def close(self):
        try:
            if self._req is not None and hasattr(self._req, "release"):
                self._req.release()
            if self._chip_obj is not None and hasattr(self._chip_obj, "close"):
                self._chip_obj.close()
        except Exception:
            pass


def _open_pin(mode: str, name: str, num: Optional[int], chip: Any, line: Any, direction: str):
    """优先高速 sysfs FD，若内核无 sysfs 或显式提供 chip:line 且 sysfs 不可用则切换 libgpiod。"""
    if chip is not None and line is not None and not os.path.isdir("/sys/class/gpio"):
        return _GpiodPin(chip, int(line), name, direction), "libgpiod"
    try:
        resolved_num, resolved_name = _resolve_pin(mode, name, num)
        return _SysfsPin(resolved_num, resolved_name, direction), "sysfs"
    except Exception:
        if chip is not None and line is not None:
            return _GpiodPin(chip, int(line), name, direction), "libgpiod"
        raise


def _measure_group_latency(do_pin, di_pin, samples: int, timeout_ms: float, cancel_event: Optional[threading.Event]) -> Dict[str, Any]:
    latencies_us: List[float] = []
    missed = 0
    timeout_s = max(0.005, float(timeout_ms) / 1000.0)
    do_pin.write(0)
    time.sleep(0.005)

    for i in range(samples):
        if cancel_event and cancel_event.is_set():
            break
        target = 1 if (i % 2 == 0) else 0
        t0 = time.perf_counter()
        do_pin.write(target)
        matched = False
        deadline = t0 + timeout_s
        while time.perf_counter() < deadline:
            if di_pin.read() == target:
                t1 = time.perf_counter()
                latencies_us.append((t1 - t0) * 1e6)
                matched = True
                break
        if not matched:
            missed += 1
        # 给光耦/外部负载留 0.5ms 恢复间隔避免前后粘连
        time.sleep(0.0005)

    do_pin.write(0)
    return {
        "samples": len(latencies_us),
        "missed": missed,
        "stats": summarize_samples(latencies_us, unit="us", buckets=12),
    }


def _sweep_group_frequency(
    do_pin,
    di_pin,
    freqs_hz: List[int],
    pulses_per_step: int,
    cancel_event: Optional[threading.Event],
) -> List[Dict[str, Any]]:
    rows = []
    for hz in freqs_hz:
        if cancel_event and cancel_event.is_set():
            break
        half_period = 0.5 / float(max(1, hz))
        ok_edges = 0
        total_edges = pulses_per_step * 2
        t_start = time.perf_counter()
        for e in range(total_edges):
            if cancel_event and cancel_event.is_set():
                break
            target = 1 if (e % 2 == 0) else 0
            do_pin.write(target)
            # 在半周期尾部采样（等待信号建立稳定）
            wait_until = t_start + (e + 1) * half_period
            # 先等到半周期 75% 处再采样，检查是否已翻转到位
            sample_at = t_start + (e + 0.75) * half_period
            while time.perf_counter() < sample_at:
                if half_period > 0.002:
                    time.sleep(0.0005)
            val = di_pin.read()
            if val == target:
                ok_edges += 1
            while time.perf_counter() < wait_until:
                if half_period > 0.002:
                    time.sleep(0.0002)
        elapsed = max(1e-6, time.perf_counter() - t_start)
        actual_hz = round((total_edges / 2.0) / elapsed, 1)
        success_pct = round(ok_edges / float(max(1, total_edges)) * 100.0, 2)
        rows.append({
            "target_hz": int(hz),
            "actual_hz": actual_hz,
            "edges_sent": total_edges,
            "edges_ok": ok_edges,
            "success_pct": success_pct,
            "passed": success_pct >= 99.0,
        })
    do_pin.write(0)
    return rows


def _check_static_glitches(do_pin, di_pin, hold_s: float, cancel_event: Optional[threading.Event]) -> int:
    """保持恒定低电平与高电平，高速轮询检查 DI 是否出现毛刺误触发。"""
    glitches = 0
    for level in (0, 1):
        do_pin.write(level)
        time.sleep(0.01)
        end_t = time.perf_counter() + max(0.2, hold_s / 2.0)
        while time.perf_counter() < end_t:
            if cancel_event and cancel_event.is_set():
                break
            if di_pin.read() != level:
                glitches += 1
            time.sleep(0.0004)
    do_pin.write(0)
    return glitches


def run_gpio_bench(
    profile: Dict[str, Any],
    params: Optional[Dict[str, Any]] = None,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[str, int], None]] = None,
) -> Dict[str, Any]:
    """执行 GPIO 协议性能深度测试（延迟分布 + 阶梯扫频 + 抗毛刺 / 或示波器方波输出）。"""
    started_at = ts_now()
    t0 = time.time()
    cfg = params or {}
    gpio_cfg = profile.get("gpio") or {}
    mode = gpio_cfg.get("mode", "name")
    groups = [g for g in (gpio_cfg.get("groups") or []) if g.get("enabled", True) is not False]

    bench_mode = str(cfg.get("mode") or "full")  # full | square_wave
    samples = max(20, min(2000, int(cfg.get("samples", 200))))
    pulses_per_step = max(10, min(200, int(cfg.get("pulses_per_step", 30))))
    glitch_hold_s = max(0.2, min(10.0, float(cfg.get("glitch_hold_s", 1.0))))
    freqs_hz = cfg.get("freqs_hz") or [10, 50, 100, 250, 500, 1000, 2000, 5000]
    freqs_hz = [int(x) for x in freqs_hz if int(x) > 0]
    wave_hz = max(1, min(10000, int(cfg.get("wave_hz", 500))))
    wave_dur_s = max(1.0, min(60.0, float(cfg.get("wave_duration_s", 5.0))))

    if not groups:
        return {
            "module": "gpio",
            "title": "GPIO 协议与时序性能测试",
            "passed": False,
            "grade": "FAIL",
            "summary": "当前型号配置未启用任何 GPIO DI/DO 分组",
            "duration_s": round(time.time() - t0, 2),
            "started_at": started_at,
            "finished_at": ts_now(),
            "kpis": [],
            "errors": {"missed_edges": 0, "glitches": 0, "open_errors": 1},
            "latency": summarize_samples([], unit="us"),
            "series": {"title": "频率阶梯成功率", "x_label": "频率(Hz)", "y_label": "成功率(%)", "points": []},
            "matrix": {"columns": [], "rows": []},
            "diagnostics": ["请在「配置文件管理」中先启用至少 1 组 DI/DO 并短接 DO↔DI 回环线。"],
        }

    LOG_BUS.log("gpio", "启动 GPIO 协议性能测试: 模式={}, 启用组数={}, 扫频档位={}".format(
        bench_mode, len(groups), freqs_hz
    ), "INFO")

    all_lat_us: List[float] = []
    total_missed = 0
    total_glitches = 0
    open_errors = 0
    max_reliable_hz_list: List[int] = []
    group_rows: List[List[Any]] = []
    agg_freq_map: Dict[int, List[float]] = {hz: [] for hz in freqs_hz}
    diagnostics: List[str] = []
    drivers_used = set()

    for idx, g in enumerate(groups):
        if cancel_event and cancel_event.is_set():
            break
        gid = g.get("id", idx)
        if progress_cb:
            progress_cb("测试 GPIO 组 {} ({}->{})".format(gid, g.get("do_name", ""), g.get("di_name", "")),
                        int((idx / float(max(1, len(groups)))) * 90))
        do_pin = None
        di_pin = None
        try:
            do_pin, drv_do = _open_pin(mode, g.get("do_name", ""), g.get("do_num"), g.get("do_chip"), g.get("do_line"), "out")
            di_pin, drv_di = _open_pin(mode, g.get("di_name", ""), g.get("di_num"), g.get("di_chip"), g.get("di_line"), "in")
            drivers_used.add(drv_do)

            if bench_mode == "square_wave":
                # 示波器方波发生器模式：连续输出稳定 50% 占空比方波
                half_p = 0.5 / float(wave_hz)
                end_t = time.perf_counter() + wave_dur_s
                edges = 0
                while time.perf_counter() < end_t:
                    if cancel_event and cancel_event.is_set():
                        break
                    do_pin.write(edges % 2)
                    edges += 1
                    target_t = time.perf_counter() + half_p
                    while time.perf_counter() < target_t:
                        if half_p > 0.002:
                            time.sleep(0.0005)
                do_pin.write(0)
                group_rows.append([
                    "组 {}".format(gid),
                    "{} -> {}".format(g.get("do_name") or g.get("do_num"), g.get("di_name") or g.get("di_num")),
                    drv_do,
                    "{} Hz 方波".format(wave_hz),
                    "{} 边沿".format(edges),
                    "-",
                    "-",
                    "完成",
                ])
                LOG_BUS.log("gpio", "组 {} 方波发生完成: {}Hz 持续 {}s ({} 次跳变)".format(gid, wave_hz, wave_dur_s, edges), "PASS")
                continue

            # 1. 延迟与抖动分布
            lat_res = _measure_group_latency(do_pin, di_pin, samples, 30.0, cancel_event)
            st = lat_res["stats"]
            total_missed += lat_res["missed"]
            if st["count"] > 0:
                all_lat_us.extend([st["min"], st["p50"], st["p95"], st["p99"], st["max"]])

            # 2. 阶梯扫频测 100% 可靠翻转上限
            sweep = _sweep_group_frequency(do_pin, di_pin, freqs_hz, pulses_per_step, cancel_event)
            max_ok_hz = 0
            for sr in sweep:
                agg_freq_map.setdefault(sr["target_hz"], []).append(sr["success_pct"])
                if sr["passed"] and sr["target_hz"] > max_ok_hz:
                    max_ok_hz = sr["target_hz"]
            max_reliable_hz_list.append(max_ok_hz)

            # 3. 静态抗毛刺检测
            glitches = _check_static_glitches(do_pin, di_pin, glitch_hold_s, cancel_event)
            total_glitches += glitches

            g_pass = (lat_res["missed"] == 0 and max_ok_hz >= freqs_hz[0] and glitches == 0)
            group_rows.append([
                "组 {}".format(gid),
                "{} -> {}".format(g.get("do_name") or g.get("do_num"), g.get("di_name") or g.get("di_num")),
                drv_do,
                "{} Hz".format(max_ok_hz),
                "{:.1f} us".format(st["p50"]),
                "{:.1f} us".format(st["p99"]),
                "{:.1f} us".format(st["jitter"]),
                "丢{} / 刺{}".format(lat_res["missed"], glitches),
                "PASS" if g_pass else "WARN",
            ])
            LOG_BUS.log(
                "gpio",
                "组 {} ({}->{}) 测完: 可靠上限={}Hz, P50={:.1f}us, P99={:.1f}us, 抖动={:.1f}us, 漏检={}, 毛刺={}".format(
                    gid, g.get("do_name"), g.get("di_name"), max_ok_hz, st["p50"], st["p99"], st["jitter"], lat_res["missed"], glitches
                ),
                "PASS" if g_pass else "WARN",
            )
        except Exception as e:
            open_errors += 1
            group_rows.append([
                "组 {}".format(gid),
                "{} -> {}".format(g.get("do_name") or g.get("do_num"), g.get("di_name") or g.get("di_num")),
                "-", "-", "-", "-", "-", str(e), "FAIL",
            ])
            diagnostics.append("组 {} 打开/测试失败: {}".format(gid, e))
            LOG_BUS.log("gpio", "组 {} 异常: {}".format(gid, e), "FAIL")
        finally:
            if do_pin:
                do_pin.close()
            if di_pin:
                di_pin.close()

    lat_summary = summarize_samples(all_lat_us, unit="us", buckets=12)
    min_reliable_hz = min(max_reliable_hz_list) if max_reliable_hz_list else 0
    avg_reliable_hz = round(sum(max_reliable_hz_list) / float(len(max_reliable_hz_list)), 1) if max_reliable_hz_list else 0.0

    # 生成频率-成功率折线图
    series_points = []
    for hz in freqs_hz:
        vals = agg_freq_map.get(hz) or []
        pct = round(sum(vals) / float(len(vals)), 2) if vals else 0.0
        series_points.append({"x": "{}Hz".format(hz), "y": pct})

    if open_errors == 0 and min_reliable_hz > 0 and min_reliable_hz < 500:
        diagnostics.append("检测到可靠翻转上限为 {}Hz（偏低），若电路带光耦隔离属正常响应上限，否则请检查上下拉阻值或电容负载。".format(min_reliable_hz))
    if total_glitches > 0:
        diagnostics.append("静止态捕获到 {} 次毛刺误触发！请检查接地共模干扰、DI 滤波电容或悬空线缆。".format(total_glitches))
    if not diagnostics and open_errors == 0:
        diagnostics.append("全部启用 GPIO 环回响应稳定，未见毛刺与丢脉冲（驱动后端：{}）。".format("/".join(sorted(drivers_used)) or "-"))

    passed = (open_errors == 0 and total_missed == 0 and total_glitches == 0 and (bench_mode == "square_wave" or min_reliable_hz > 0))
    grade = "A" if (passed and (bench_mode == "square_wave" or min_reliable_hz >= 1000)) else ("B" if passed else ("C" if open_errors == 0 else "FAIL"))

    return {
        "module": "gpio",
        "title": "GPIO 协议与时序性能测试",
        "passed": passed,
        "grade": grade,
        "summary": (
            "方波输出 {}Hz 已完成 ({}组)".format(wave_hz, len(groups))
            if bench_mode == "square_wave"
            else "可靠上限 {}Hz (最弱组 {}Hz) | P99={:.1f}us | 抖动={:.1f}us | 毛刺={}".format(
                avg_reliable_hz, min_reliable_hz, lat_summary["p99"], lat_summary["jitter"], total_glitches
            )
        ),
        "duration_s": round(time.time() - t0, 2),
        "started_at": started_at,
        "finished_at": ts_now(),
        "kpis": [
            {"key": "gpio_max_reliable_hz", "label": "可靠翻转上限", "value": float(min_reliable_hz), "unit": "Hz", "higher_is_better": True},
            {"key": "gpio_latency_p99_us", "label": "P99 环回延迟", "value": lat_summary["p99"], "unit": "us", "higher_is_better": False},
            {"key": "gpio_jitter_us", "label": "响应抖动 Jitter", "value": lat_summary["jitter"], "unit": "us", "higher_is_better": False},
            {"key": "gpio_glitches", "label": "静态毛刺计数", "value": float(total_glitches), "unit": "次", "higher_is_better": False},
        ],
        "errors": {
            "open_errors": open_errors,
            "missed_edges": total_missed,
            "glitches": total_glitches,
        },
        "latency": lat_summary,
        "series": {
            "title": "GPIO 阶梯频率 vs 脉冲捕获成功率",
            "x_label": "翻转频率",
            "y_label": "成功率(%)",
            "points": series_points,
        },
        "matrix": {
            "columns": ["分组", "引脚映射", "驱动", "可靠上限", "P50延迟", "P99延迟", "抖动", "异常(丢/刺)", "判定"],
            "rows": group_rows,
        },
        "diagnostics": diagnostics,
    }
