#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一协议性能统计内核：分位数（P50/P95/P99/Max/Jitter）、直方图分桶、CRC16 与基线偏差计算。"""

import math
from typing import Any, Dict, List, Optional


def percentile(sorted_vals: List[float], p: float) -> float:
    """线性插值百分位计算（0 <= p <= 100）。"""
    if not sorted_vals:
        return 0.0
    n = len(sorted_vals)
    if n == 1:
        return float(sorted_vals[0])
    k = (n - 1) * (float(p) / 100.0)
    f = int(math.floor(k))
    c = int(math.ceil(k))
    if f == c:
        return float(sorted_vals[f])
    return float(sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f))


def summarize_samples(samples: List[float], unit: str = "ms", buckets: int = 12) -> Dict[str, Any]:
    """统计一组延迟/耗时样本的完整分布指标及直方图分桶。"""
    clean = [float(x) for x in samples if x is not None and not math.isnan(float(x))]
    if not clean:
        return {
            "count": 0,
            "unit": unit,
            "min": 0.0,
            "avg": 0.0,
            "p50": 0.0,
            "p95": 0.0,
            "p99": 0.0,
            "max": 0.0,
            "stddev": 0.0,
            "jitter": 0.0,
            "histogram": [],
        }

    s = sorted(clean)
    n = len(s)
    avg = sum(s) / n
    var = sum((x - avg) ** 2 for x in s) / n
    stddev = math.sqrt(var)
    # RFC3550 风格相邻样本抖动均值（|x[i] - x[i-1]|）
    if len(clean) >= 2:
        diffs = [abs(clean[i] - clean[i - 1]) for i in range(1, len(clean))]
        jitter = sum(diffs) / len(diffs)
    else:
        jitter = 0.0

    # 构建直方图分桶（供前端原生 SVG 柱状图渲染）
    lo, hi = s[0], s[-1]
    hist: List[Dict[str, Any]] = []
    if hi <= lo:
        hist.append({"label": "{:.2f}".format(lo), "low": round(lo, 3), "high": round(hi, 3), "count": n})
    else:
        nb = max(4, min(int(buckets), 20))
        step = (hi - lo) / nb
        counts = [0] * nb
        for v in s:
            idx = int((v - lo) / step)
            if idx >= nb:
                idx = nb - 1
            counts[idx] += 1
        for i in range(nb):
            b_lo = lo + i * step
            b_hi = lo + (i + 1) * step
            hist.append({
                "label": "{:.1f}-{:.1f}".format(b_lo, b_hi),
                "low": round(b_lo, 3),
                "high": round(b_hi, 3),
                "count": counts[i],
            })

    return {
        "count": n,
        "unit": unit,
        "min": round(s[0], 3),
        "avg": round(avg, 3),
        "p50": round(percentile(s, 50.0), 3),
        "p95": round(percentile(s, 95.0), 3),
        "p99": round(percentile(s, 99.0), 3),
        "max": round(s[-1], 3),
        "stddev": round(stddev, 3),
        "jitter": round(jitter, 3),
        "histogram": hist,
    }


def downsample_series(points: List[Dict[str, Any]], max_points: int = 120) -> List[Dict[str, Any]]:
    """对时间序列做均匀降采样，确保前端折线图流畅且完整保留首尾点。"""
    if len(points) <= max_points:
        return points
    step = float(len(points) - 1) / float(max_points - 1)
    out = []
    for i in range(max_points):
        idx = int(round(i * step))
        if idx >= len(points):
            idx = len(points) - 1
        out.append(points[idx])
    return out


def crc16_modbus(data: bytes) -> int:
    """标准 Modbus CRC-16 校验（用于串口协议误码率与帧完整性核验）。"""
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            if crc & 0x0001:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc & 0xFFFF


def count_bit_errors(expected: bytes, actual: bytes) -> int:
    """逐字节逐比特统计误码位数（Bit Errors），长度不一致时多余字节按全错计。"""
    min_len = min(len(expected), len(actual))
    errs = 0
    for i in range(min_len):
        x = expected[i] ^ actual[i]
        if x:
            # 兼容 Python 3.6~3.14（不用 int.bit_count() Py3.10+）
            errs += bin(x).count("1")
    if len(expected) != len(actual):
        errs += abs(len(expected) - len(actual)) * 8
    return errs


def prbs_bytes(length: int, seed: int = 0xACE1) -> bytes:
    """生成确定性 PRBS-16 伪随机测试码型（模拟真实总线最严苛跳变翻转）。"""
    lfsr = seed & 0xFFFF
    if lfsr == 0:
        lfsr = 0xACE1
    out = bytearray(length)
    for i in range(length):
        val = 0
        for _ in range(8):
            bit = ((lfsr >> 0) ^ (lfsr >> 2) ^ (lfsr >> 3) ^ (lfsr >> 5)) & 1
            lfsr = (lfsr >> 1) | (bit << 15)
            val = (val << 1) | bit
        out[i] = val
    return bytes(out)


def compare_metric_delta(
    base_val: Optional[float],
    curr_val: Optional[float],
    higher_is_better: bool = True,
) -> Dict[str, Any]:
    """计算当前指标相对于基线的变化量与好坏评级。"""
    if base_val is None or curr_val is None:
        return {"delta": None, "pct": None, "status": "na"}
    b = float(base_val)
    c = float(curr_val)
    delta = round(c - b, 4)
    if abs(b) < 1e-9:
        pct = 0.0 if abs(c) < 1e-9 else (100.0 if c > 0 else -100.0)
    else:
        pct = round((c - b) / abs(b) * 100.0, 2)

    if abs(pct) < 3.0 and abs(delta) < 1e-6:
        status = "same"
    elif abs(pct) < 3.0:
        status = "same"
    else:
        improved = (c > b) if higher_is_better else (c < b)
        if improved:
            status = "improved"
        elif abs(pct) >= 15.0:
            status = "degraded_severe"
        else:
            status = "degraded"

    return {"delta": delta, "pct": pct, "status": status}
