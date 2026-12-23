#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""(6) SPI 协议层性能压测模块：
- 时钟频率阶梯扫频（1M -> 5M -> 10M -> 20M -> 30M -> 40MHz）找 0 误码最高可靠频率
- MOSI <-> MISO 回环逐比特 PRBS 校验（BER 误码率）或传感器连续稳定读数
- 大包（4KB）DMA 有效吞吐 (MB/s) vs 小包（16B）事务/CS 切换延迟 (us) 对比
- 兼容 python3-spidev 与纯标准库 Linux spidev ioctl
"""

import glob
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from ..stats import count_bit_errors, prbs_bytes, summarize_samples
from ..utils import LOG_BUS, ts_now


def _discover_spi_devices(profile: Dict[str, Any]) -> List[str]:
    spi_cfg = profile.get("spi") or {}
    devs = [d for d in (spi_cfg.get("devices") or []) if d]
    if spi_cfg.get("auto_scan", True) or not devs:
        scanned = sorted(glob.glob("/dev/spidev*"))
        for d in scanned:
            if d not in devs:
                devs.append(d)
    return [d for d in devs if os.path.exists(d)]


def _open_spidev(dev_path: str, speed_hz: int, mode: int):
    try:
        import spidev  # type: ignore
    except ImportError:
        raise RuntimeError("缺少 python3-spidev 依赖（可通过 offline_packages 一键离线安装）")
    m = os.path.basename(dev_path).replace("spidev", "").split(".")
    if len(m) != 2:
        raise ValueError("无效的 SPI 设备路径: {}".format(dev_path))
    bus, cs = int(m[0]), int(m[1])
    spi = spidev.SpiDev()
    spi.open(bus, cs)
    spi.max_speed_hz = int(speed_hz)
    spi.mode = int(mode) & 0x03
    spi.bits_per_word = 8
    return spi


def run_spi_bench(
    profile: Dict[str, Any],
    params: Optional[Dict[str, Any]] = None,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[str, int], None]] = None,
) -> Dict[str, Any]:
    """执行 SPI 频率阶梯扫频、比特误码率与吞吐/延迟性能压测。"""
    started_at = ts_now()
    t0 = time.time()
    cfg = params or {}
    spi_cfg = profile.get("spi") or {}

    spi_mode = int(cfg.get("spi_mode", spi_cfg.get("mode", 0))) & 0x03
    test_type = str(cfg.get("test_type") or "loopback")  # loopback | sensor
    freqs_mhz = cfg.get("freqs_mhz") or [1, 5, 10, 20, 30, 40]
    freqs_hz = [int(float(f) * 1000000) for f in freqs_mhz if float(f) > 0]
    block_size = max(64, min(4096, int(cfg.get("block_size", 2048))))
    rounds = max(5, min(200, int(cfg.get("rounds", 25))))

    devs = _discover_spi_devices(profile)
    if cfg.get("device") and os.path.exists(cfg["device"]):
        devs = [cfg["device"]]

    if not devs:
        return {
            "module": "spi",
            "title": "SPI 协议频率与吞吐性能测试",
            "passed": False,
            "grade": "FAIL",
            "summary": "未检测到可用的 /dev/spidev* 节点",
            "duration_s": round(time.time() - t0, 2),
            "started_at": started_at,
            "finished_at": ts_now(),
            "kpis": [],
            "errors": {"open_errors": 1, "bit_errors": 0, "mismatches": 0},
            "latency": summarize_samples([], unit="us"),
            "series": {"title": "SPI 频率阶梯 vs 有效吞吐(MB/s)", "x_label": "时钟频率", "y_label": "吞吐(MB/s)", "points": []},
            "matrix": {"columns": [], "rows": []},
            "diagnostics": ["系统未暴露 /dev/spidev*，请检查设备树是否启用 SPI 控制器或加载 spidev 驱动。"],
        }

    LOG_BUS.log("spi", "启动 SPI 协议性能压测: 设备={}, 模式={}, 类型={}, 频率阶梯={}MHz".format(
        devs, spi_mode, test_type, freqs_mhz
    ), "INFO")

    rows: List[List[Any]] = []
    all_small_lat_us: List[float] = []
    max_zero_err_mhz = 0.0
    peak_mbps = 0.0
    total_bit_errors = 0
    total_mismatches = 0
    open_errors = 0
    diagnostics: List[str] = []
    mbps_by_freq: Dict[int, List[float]] = {f: [] for f in freqs_hz}
    ber_by_freq: Dict[int, List[float]] = {f: [] for f in freqs_hz}

    total_steps = max(1, len(devs) * len(freqs_hz))
    done_steps = 0

    for dev in devs:
        if cancel_event and cancel_event.is_set():
            break
        for f_hz in freqs_hz:
            if cancel_event and cancel_event.is_set():
                break
            done_steps += 1
            f_mhz = round(f_hz / 1e6, 2)
            if progress_cb:
                progress_cb("{} @ {} MHz".format(dev, f_mhz), int(done_steps / float(total_steps) * 95))
            spi = None
            try:
                spi = _open_spidev(dev, f_hz, spi_mode)
                # 1. 小包 (16B) 事务延迟测试（衡量驱动 + CS 切换开销）
                small_tx = list(prbs_bytes(16, seed=0x1357))
                step_small_us: List[float] = []
                for _ in range(30):
                    ts0 = time.perf_counter()
                    spi.xfer2(small_tx)
                    ts1 = time.perf_counter()
                    step_small_us.append((ts1 - ts0) * 1e6)
                all_small_lat_us.extend(step_small_us)
                small_st = summarize_samples(step_small_us, unit="us")

                # 2. 大包吞吐 + 比特完整性测试
                step_bits = 0
                step_berr = 0
                step_mis = 0
                total_bytes = 0
                tb0 = time.perf_counter()
                if test_type == "sensor":
                    # BME280/通用寄存器只读模式：校验芯片 ID 非 0x00/0xFF 且多次读一致
                    ref_id = None
                    for _ in range(rounds):
                        if cancel_event and cancel_event.is_set():
                            break
                        rx = spi.xfer2([0xD0 | 0x80, 0x00])
                        cid = rx[1] if len(rx) >= 2 else 0xFF
                        total_bytes += 2
                        step_bits += 8
                        if ref_id is None:
                            ref_id = cid
                        if cid in (0x00, 0xFF) or cid != ref_id:
                            step_mis += 1
                            step_berr += 8
                else:
                    # MOSI <-> MISO 硬件回环逐比特 PRBS 校验
                    for r_idx in range(rounds):
                        if cancel_event and cancel_event.is_set():
                            break
                        tx_b = prbs_bytes(block_size, seed=(0x5A3C ^ (r_idx * 97)) & 0xFFFF)
                        rx_l = spi.xfer2(list(tx_b))
                        rx_b = bytes(rx_l)
                        total_bytes += len(tx_b)
                        step_bits += len(tx_b) * 8
                        berr = count_bit_errors(tx_b, rx_b)
                        step_berr += berr
                        if berr > 0:
                            step_mis += 1

                elapsed = max(1e-6, time.perf_counter() - tb0)
                mbps = round((total_bytes / (1024.0 * 1024.0)) / elapsed, 3)
                ber = float(step_berr) / float(max(1, step_bits))
                total_bit_errors += step_berr
                total_mismatches += step_mis
                mbps_by_freq[f_hz].append(mbps)
                ber_by_freq[f_hz].append(ber)

                step_ok = (step_berr == 0 and step_mis == 0)
                if step_ok:
                    if f_mhz > max_zero_err_mhz:
                        max_zero_err_mhz = f_mhz
                    if mbps > peak_mbps:
                        peak_mbps = mbps

                rows.append([
                    dev,
                    "Mode {}".format(spi_mode),
                    "{} MHz".format(f_mhz),
                    "{:.3f} MB/s".format(mbps),
                    "{:.1f} us".format(small_st["p99"]),
                    "{:.2e}".format(ber),
                    "{}/{}".format(rounds - step_mis, rounds),
                    "PASS" if step_ok else "FAIL",
                ])
                LOG_BUS.log(
                    "spi",
                    "{} @ {}MHz: 吞吐={:.3f}MB/s, 16B P99={:.1f}us, BER={:.2e}, 误块={}/{}".format(
                        dev, f_mhz, mbps, small_st["p99"], ber, step_mis, rounds
                    ),
                    "PASS" if step_ok else "WARN",
                )
            except Exception as e:
                open_errors += 1
                rows.append([dev, "Mode {}".format(spi_mode), "{} MHz".format(f_mhz), "-", "-", "-", str(e), "FAIL"])
                diagnostics.append("{} @ {}MHz 失败: {}".format(dev, f_mhz, e))
                LOG_BUS.log("spi", "{} @ {}MHz 异常: {}".format(dev, f_mhz, e), "FAIL")
            finally:
                if spi is not None:
                    try:
                        spi.close()
                    except Exception:
                        pass

    lat_summary = summarize_samples(all_small_lat_us, unit="us", buckets=12)
    points = []
    for f_hz in freqs_hz:
        f_mhz = round(f_hz / 1e6, 2)
        vs = mbps_by_freq.get(f_hz) or []
        bs = ber_by_freq.get(f_hz) or []
        points.append({
            "x": "{}M".format(f_mhz),
            "y": round(sum(vs) / float(len(vs)), 3) if vs else 0.0,
            "y2": round(max(bs) * 100.0, 4) if bs else 0.0,
        })

    if total_bit_errors > 0 and max_zero_err_mhz == 0:
        diagnostics.append("全部频率均未通过回环校验：请确认已插好 MOSI↔MISO 短接帽（若挂真实传感器请切换为「传感器读数模式」）。")
    elif total_bit_errors > 0:
        diagnostics.append("SPI 在超过 {}MHz 后出现位误码！这是高速 PCB 走线反射/串扰或采样边沿相位边缘的典型信号。".format(max_zero_err_mhz))
    elif open_errors == 0:
        diagnostics.append("SPI 全频率阶梯 0 误码通过，最高实测无误码频率 {}MHz，峰值吞吐 {:.3f} MB/s。".format(max_zero_err_mhz, peak_mbps))

    passed = (open_errors == 0 and max_zero_err_mhz >= 1.0)
    grade = "A" if (passed and max_zero_err_mhz >= 20.0) else ("B" if passed else "FAIL")

    return {
        "module": "spi",
        "title": "SPI 协议频率与吞吐性能测试",
        "passed": passed,
        "grade": grade,
        "summary": "0误码上限 {}MHz | 峰值 {:.3f}MB/s | 小包P99={:.1f}us | 错比特={}".format(
            max_zero_err_mhz, peak_mbps, lat_summary["p99"], total_bit_errors
        ),
        "duration_s": round(time.time() - t0, 2),
        "started_at": started_at,
        "finished_at": ts_now(),
        "kpis": [
            {"key": "spi_max_mhz", "label": "0误码最高频率", "value": max_zero_err_mhz, "unit": "MHz", "higher_is_better": True},
            {"key": "spi_peak_mbps", "label": "峰值大包吞吐", "value": peak_mbps, "unit": "MB/s", "higher_is_better": True},
            {"key": "spi_small_p99_us", "label": "16B 事务 P99", "value": lat_summary["p99"], "unit": "us", "higher_is_better": False},
            {"key": "spi_bit_errors", "label": "累计比特误码", "value": float(total_bit_errors), "unit": "bit", "higher_is_better": False},
        ],
        "errors": {
            "open_errors": open_errors,
            "bit_errors": total_bit_errors,
            "mismatches": total_mismatches,
        },
        "latency": lat_summary,
        "series": {
            "title": "SPI 时钟频率阶梯 vs 实测吞吐(MB/s) & 误码率(%)",
            "x_label": "时钟频率",
            "y_label": "吞吐(MB/s)",
            "y2_label": "误码率(%)",
            "points": points,
        },
        "matrix": {
            "columns": ["SPI设备", "Mode", "目标频率", "有效吞吐", "16B P99延迟", "BER", "通过轮次", "判定"],
            "rows": rows,
        },
        "diagnostics": diagnostics,
    }
