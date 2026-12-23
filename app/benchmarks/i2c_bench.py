#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""(7) I2C 协议层性能压测模块：
- 读取设备树核验每条 I2C 总线的实际配置频率（100kHz 标准 / 400kHz 快速 / 1MHz 超快速）
- 通过 Linux 原生 /dev/i2c-X ioctl (I2C_SLAVE_FORCE) 进行数千次连续高频只读事务压测（绝不破坏器件寄存器）
- 统计 TPS（每秒事务数）、单次事务耗时分布 (us P50/P95/P99/Max/Jitter)、NACK / EIO / Timeout 错误率
- 排查上拉电阻偏大导致的高频 NACK、时钟拉伸异常与 SDA 死锁风险
"""

import glob
import os
import struct
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import fcntl
except ImportError:
    fcntl = None

from ..stats import summarize_samples
from ..utils import LOG_BUS, run_cmd, ts_now

I2C_SLAVE = 0x0703
I2C_SLAVE_FORCE = 0x0706


def _read_i2c_bus_clock_khz(bus_num: int) -> Optional[int]:
    """从 sysfs / device-tree 读取指定 I2C 总线的内核时钟频率（kHz）。"""
    of_node = "/sys/bus/i2c/devices/i2c-{}/of_node/clock-frequency".format(bus_num)
    if os.path.isfile(of_node):
        try:
            with open(of_node, "rb") as f:
                raw = f.read(4)
            if len(raw) == 4:
                hz = struct.unpack(">I", raw)[0]
                return int(round(hz / 1000.0))
        except Exception:
            pass
    return None


def _probe_bus_first_device(bus_num: int, preferred_addrs: List[int]) -> Optional[int]:
    """探测 I2C 总线上有应答的只读测试目标地址（优先配置里的 OLED/GMSL 地址）。"""
    if fcntl is None:
        return None
    dev_path = "/dev/i2c-{}".format(bus_num)
    if not os.path.exists(dev_path):
        return None
    fd = None
    try:
        fd = os.open(dev_path, os.O_RDWR)
        cands = list(preferred_addrs)
        # 若未指定优先地址，尝试 i2cdetect 找出已有从机
        if not cands:
            r = run_cmd("i2cdetect -y -r {} 2>/dev/null".format(bus_num), timeout=4)
            for tok in (r.stdout or "").split():
                if len(tok) == 2 and all(c in "0123456789abcdefABCDEF" for c in tok):
                    addr = int(tok, 16)
                    if 0x08 <= addr <= 0x77 and addr not in cands:
                        cands.append(addr)
        for addr in cands:
            try:
                fcntl.ioctl(fd, I2C_SLAVE_FORCE, addr)
                os.read(fd, 1)
                return addr
            except OSError:
                continue
        return None
    except Exception:
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass


def _bench_single_i2c_target(
    bus_num: int,
    addr: int,
    transactions: int,
    cancel_event: Optional[threading.Event],
) -> Dict[str, Any]:
    dev_path = "/dev/i2c-{}".format(bus_num)
    fd = os.open(dev_path, os.O_RDWR)
    lat_us: List[float] = []
    ok_cnt = 0
    nack_cnt = 0
    timeout_cnt = 0
    other_err = 0
    try:
        fcntl.ioctl(fd, I2C_SLAVE_FORCE, addr)
        t_start = time.perf_counter()
        for _ in range(transactions):
            if cancel_event and cancel_event.is_set():
                break
            ts0 = time.perf_counter()
            try:
                os.read(fd, 1)
                ts1 = time.perf_counter()
                ok_cnt += 1
                lat_us.append((ts1 - ts0) * 1e6)
            except OSError as e:
                # Linux EREMOTEIO(121) / ENXIO(6) 通常对应 I2C NACK；ETIMEDOUT(110) 对应总线超时/时钟拉伸超时
                if e.errno in (6, 121):
                    nack_cnt += 1
                elif e.errno == 110:
                    timeout_cnt += 1
                else:
                    other_err += 1
        elapsed = max(1e-6, time.perf_counter() - t_start)
        tps = round(ok_cnt / elapsed, 1)
        total_tried = ok_cnt + nack_cnt + timeout_cnt + other_err
        err_pct = round((total_tried - ok_cnt) / float(max(1, total_tried)) * 100.0, 3)
        return {
            "bus": bus_num,
            "addr": "0x{:02X}".format(addr),
            "clock_khz": _read_i2c_bus_clock_khz(bus_num),
            "tried": total_tried,
            "ok_cnt": ok_cnt,
            "nack": nack_cnt,
            "timeout": timeout_cnt,
            "other_err": other_err,
            "err_pct": err_pct,
            "tps": tps,
            "latency": summarize_samples(lat_us, unit="us", buckets=10),
            "lat_us": lat_us,
        }
    finally:
        try:
            os.close(fd)
        except Exception:
            pass


def run_i2c_bench(
    profile: Dict[str, Any],
    params: Optional[Dict[str, Any]] = None,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[str, int], None]] = None,
) -> Dict[str, Any]:
    """执行 I2C 协议高频只读事务吞吐、延迟分布与 NACK/超时率测试。"""
    started_at = ts_now()
    t0 = time.time()
    cfg = params or {}
    i2c_cfg = profile.get("i2c") or {}
    transactions = max(50, min(5000, int(cfg.get("transactions", 500))))

    # 收集待测 (bus, preferred_addrs) 目标清单
    targets: List[Tuple[int, List[int]]] = []
    if cfg.get("bus") is not None and str(cfg.get("bus")).strip() != "":
        b = int(cfg["bus"])
        a_list = [int(str(cfg["addr"]), 0)] if cfg.get("addr") else []
        targets.append((b, a_list))
    else:
        oled_addr = int(str(i2c_cfg.get("oled_addr") or "0x3C"), 0)
        gmsl_addr = int(str(i2c_cfg.get("gmsl_addr") or "0x6B"), 0)
        for b in (i2c_cfg.get("oled_buses") or []):
            targets.append((int(b), [oled_addr]))
        if i2c_cfg.get("check_gmsl"):
            for b in (i2c_cfg.get("gmsl_buses") or []):
                targets.append((int(b), [gmsl_addr]))
        if not targets:
            for p in sorted(glob.glob("/dev/i2c-*"))[:6]:
                try:
                    b = int(os.path.basename(p).split("-")[1])
                    targets.append((b, [oled_addr, gmsl_addr]))
                except Exception:
                    pass

    if fcntl is None or not targets:
        return {
            "module": "i2c",
            "title": "I2C 协议事务吞吐与 NACK 压测",
            "passed": False,
            "grade": "FAIL",
            "summary": "当前系统无可用 /dev/i2c-* 总线或不支持 Linux ioctl",
            "duration_s": round(time.time() - t0, 2),
            "started_at": started_at,
            "finished_at": ts_now(),
            "kpis": [],
            "errors": {"nack": 0, "timeout": 0, "other_err": 1},
            "latency": summarize_samples([], unit="us"),
            "series": {"title": "各 I2C 总线实测事务速率(TPS)", "x_label": "总线/地址", "y_label": "TPS(次/秒)", "points": []},
            "matrix": {"columns": [], "rows": []},
            "diagnostics": ["请在 Linux Jetson 设备上运行，并确认 I2C 总线已挂载从机（OLED / GMSL / 传感器）。"],
        }

    LOG_BUS.log("i2c", "启动 I2C 协议高频压测: 候选总线数={}, 每总线事务={}".format(len(targets), transactions), "INFO")

    rows: List[List[Any]] = []
    all_lat_us: List[float] = []
    points: List[Dict[str, Any]] = []
    total_nack = 0
    total_timeout = 0
    total_other = 0
    tested_cnt = 0
    peak_tps = 0.0
    diagnostics: List[str] = []

    for idx, (bus_num, pref_addrs) in enumerate(targets):
        if cancel_event and cancel_event.is_set():
            break
        if progress_cb:
            progress_cb("探测并压测 i2c-{}...".format(bus_num), int((idx / float(max(1, len(targets)))) * 90))
        addr = _probe_bus_first_device(bus_num, pref_addrs)
        if addr is None:
            addr = _probe_bus_first_device(bus_num, [])
        if addr is None:
            clk = _read_i2c_bus_clock_khz(bus_num)
            rows.append(["i2c-{}".format(bus_num), "-", "{}kHz".format(clk) if clk else "-", "0", "0", "-", "无应答从机", "SKIP"])
            continue

        try:
            res = _bench_single_i2c_target(bus_num, addr, transactions, cancel_event)
            tested_cnt += 1
            total_nack += res["nack"]
            total_timeout += res["timeout"]
            total_other += res["other_err"]
            all_lat_us.extend(res["lat_us"])
            if res["tps"] > peak_tps:
                peak_tps = res["tps"]

            clk_txt = "{}kHz".format(res["clock_khz"]) if res["clock_khz"] else "默认"
            ok_flag = (res["nack"] == 0 and res["timeout"] == 0 and res["other_err"] == 0 and res["ok_cnt"] > 0)
            rows.append([
                "i2c-{}".format(bus_num),
                res["addr"],
                clk_txt,
                "{}/{}".format(res["ok_cnt"], res["tried"]),
                "{:.1f} TPS".format(res["tps"]),
                "{:.1f} / {:.1f} us".format(res["latency"]["p50"], res["latency"]["p99"]),
                "NACK:{} / TO:{}".format(res["nack"], res["timeout"]),
                "PASS" if ok_flag else "WARN",
            ])
            points.append({"x": "i2c-{}:{}".format(bus_num, res["addr"]), "y": res["tps"], "y2": res["err_pct"]})
            LOG_BUS.log(
                "i2c",
                "i2c-{} ({}, {}): TPS={:.1f}, P99={:.1f}us, NACK={}, Timeout={}".format(
                    bus_num, res["addr"], clk_txt, res["tps"], res["latency"]["p99"], res["nack"], res["timeout"]
                ),
                "PASS" if ok_flag else "WARN",
            )
        except Exception as e:
            total_other += 1
            rows.append(["i2c-{}".format(bus_num), "0x{:02X}".format(addr), "-", "-", "-", "-", str(e), "FAIL"])
            diagnostics.append("i2c-{} 压测异常: {}".format(bus_num, e))

    lat_summary = summarize_samples(all_lat_us, unit="us", buckets=12)
    if tested_cnt == 0:
        diagnostics.append("所选 I2C 总线上未扫描到可应答的从机设备，请检查 OLED / GMSL / 外接传感器是否接入并供电。")
    if total_nack > 0:
        diagnostics.append("高频只读压测捕获 {} 次 I2C NACK！若在 400kHz/1MHz 下发生，请重点检查上拉电阻阻值及总线电容。".format(total_nack))
    if total_timeout > 0:
        diagnostics.append("发生 {} 次 I2C 总线超时(ETIMEDOUT)！存在从机拉死 SCL/SDA 或时钟拉伸超时风险。".format(total_timeout))
    if not diagnostics and tested_cnt > 0:
        diagnostics.append("I2C 总线高频事务全程 0 NACK、0 超时，峰值吞吐 {:.1f} TPS，P99 耗时 {:.1f}us。".format(peak_tps, lat_summary["p99"]))

    passed = (tested_cnt > 0 and total_nack == 0 and total_timeout == 0 and total_other == 0)
    grade = "A" if (passed and peak_tps >= 800) else ("B" if passed else ("C" if tested_cnt > 0 else "FAIL"))

    return {
        "module": "i2c",
        "title": "I2C 协议事务吞吐与 NACK 压测",
        "passed": passed,
        "grade": grade,
        "summary": "已测 {} 条总线 | 峰值 {:.1f} TPS | P99={:.1f}us | NACK={} | 超时={}".format(
            tested_cnt, peak_tps, lat_summary["p99"], total_nack, total_timeout
        ),
        "duration_s": round(time.time() - t0, 2),
        "started_at": started_at,
        "finished_at": ts_now(),
        "kpis": [
            {"key": "i2c_peak_tps", "label": "峰值事务速率", "value": peak_tps, "unit": "TPS", "higher_is_better": True},
            {"key": "i2c_latency_p99_us", "label": "P99 单事务耗时", "value": lat_summary["p99"], "unit": "us", "higher_is_better": False},
            {"key": "i2c_nack_cnt", "label": "NACK 错误计数", "value": float(total_nack), "unit": "次", "higher_is_better": False},
            {"key": "i2c_timeout_cnt", "label": "总线超时计数", "value": float(total_timeout), "unit": "次", "higher_is_better": False},
        ],
        "errors": {
            "nack": total_nack,
            "timeout": total_timeout,
            "other_err": total_other,
        },
        "latency": lat_summary,
        "series": {
            "title": "各 I2C 总线实测事务速率(TPS) & 错误率(%)",
            "x_label": "总线:地址",
            "y_label": "TPS(次/秒)",
            "y2_label": "错误率(%)",
            "points": points,
        },
        "matrix": {
            "columns": ["总线", "从机地址", "内核频率", "成功/总事务", "事务速率", "P50 / P99耗时", "错误计数", "判定"],
            "rows": rows,
        },
        "diagnostics": diagnostics,
    }
