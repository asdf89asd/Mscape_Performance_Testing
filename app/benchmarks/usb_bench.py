#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""(4) USB (USB2.0 / USB3.2 Gen1/Gen2) 协议层性能压测模块：
- 扫描外接 USB 拓扑与协议协商：真实速度(480M/5G/10G)、传输驱动(高速 UASP vs 低速 BOT)
- 绕过 Linux 内存缓存（O_DIRECT 或 fio --direct=1）实测 1MB 顺序读写带宽 (MB/s) 与 4K 随机 IOPS + P99 延迟
- 支持多 USB 存储口全并发打满带宽，检验多口供电与总带宽共享能力
- 测试前后监控 dmesg 捕获 xhci reset / USB 掉线重连 / URB 错误，并复核是否发生 5G/10G -> 480M 降速
"""

import glob
import os
import random
import shutil
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from ..stats import summarize_samples
from ..utils import LOG_BUS, parse_dmesg_since, read_text, run_cmd, ts_now

O_DIRECT = getattr(os, "O_DIRECT", 0)


def discover_usb_storage_targets() -> List[Dict[str, Any]]:
    """扫描已接入并挂载的 USB 存储设备及其底层 USB 协议速率与 UASP/BOT 驱动类型。"""
    mounts: Dict[str, str] = {}
    if os.path.isfile("/proc/mounts"):
        try:
            with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as f:
                for ln in f:
                    parts = ln.split()
                    if len(parts) >= 2 and parts[0].startswith("/dev/"):
                        mounts[parts[0]] = parts[1].replace("\\040", " ")
        except Exception:
            pass

    targets: List[Dict[str, Any]] = []
    for blk_dir in sorted(glob.glob("/sys/block/sd*")):
        blk = os.path.basename(blk_dir)
        real = os.path.realpath(os.path.join(blk_dir, "device"))
        if "/usb" not in real:
            continue
        # 向上回溯找到 usb 设备节点获取 speed、product、driver(uas vs usb-storage)
        speed_mbps = 0
        product = ""
        proto_drv = "usb-storage"
        usb_path = ""
        cur = real
        for _ in range(10):
            if os.path.isfile(os.path.join(cur, "speed")):
                spd_txt = read_text(os.path.join(cur, "speed"), "0")
                if spd_txt.isdigit():
                    speed_mbps = int(spd_txt)
                product = read_text(os.path.join(cur, "product"), "") or read_text(os.path.join(cur, "manufacturer"), "")
                usb_path = os.path.basename(cur)
                break
            drv_link = os.path.join(cur, "driver")
            if os.path.islink(drv_link):
                dname = os.path.basename(os.path.realpath(drv_link))
                if dname in ("uas", "usb-storage"):
                    proto_drv = dname
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent

        # 匹配该块设备或其分区挂载点
        mp = ""
        for dev_k, m_val in mounts.items():
            if dev_k == "/dev/{}".format(blk) or dev_k.startswith("/dev/{}".format(blk)):
                if os.access(m_val, os.W_OK):
                    mp = m_val
                    break

        targets.append({
            "block": blk,
            "usb_port": usb_path or blk,
            "product": product or "USB Storage ({})".format(blk),
            "speed_mbps": speed_mbps,
            "protocol": "UASP" if proto_drv == "uas" else "BOT(usb-storage)",
            "mountpoint": mp,
        })
    return targets


def _aligned_buf(size: int) -> bytearray:
    return bytearray(os.urandom(size))


def _run_direct_io_bench(mountpoint: str, seq_mb: int, rand_ios: int, cancel_event: Optional[threading.Event]) -> Dict[str, Any]:
    """绕过 Page Cache（优先 O_DIRECT，不支持时用 O_SYNC + posix_fadvise 兜底）测真实顺序带宽与 4K 随机 IOPS。"""
    test_file = os.path.join(mountpoint, ".jetson_protocol_bench_tmp.bin")
    block_1m = 1024 * 1024
    block_4k = 4096
    total_bytes = max(16, int(seq_mb)) * block_1m
    seq_w_mbps = 0.0
    seq_r_mbps = 0.0
    rand4k_iops = 0.0
    lat4k_ms: List[float] = []
    used_direct = False
    sec_series: List[Dict[str, Any]] = []

    try:
        # 1. 顺序写（1MB 块）
        flags_w = os.O_CREAT | os.O_WRONLY | os.O_TRUNC | getattr(os, "O_SYNC", 0)
        try:
            fd = os.open(test_file, flags_w | O_DIRECT, 0o644) if O_DIRECT else os.open(test_file, flags_w, 0o644)
            used_direct = bool(O_DIRECT)
        except OSError:
            fd = os.open(test_file, flags_w, 0o644)
            used_direct = False

        chunk = bytes(_aligned_buf(block_1m))
        written = 0
        t0 = time.perf_counter()
        last_t = t0
        last_b = 0
        try:
            for i in range(seq_mb):
                if cancel_event and cancel_event.is_set():
                    break
                os.write(fd, chunk)
                written += block_1m
                now = time.perf_counter()
                if now - last_t >= 0.5:
                    inst_mbps = round(((written - last_b) / (1024.0 * 1024.0)) / max(1e-6, now - last_t), 1)
                    sec_series.append({"x": "W{:.1f}s".format(now - t0), "y": inst_mbps})
                    last_t = now
                    last_b = written
            os.fsync(fd)
        finally:
            os.close(fd)
        w_elapsed = max(1e-6, time.perf_counter() - t0)
        seq_w_mbps = round((written / (1024.0 * 1024.0)) / w_elapsed, 2)

        if cancel_event and cancel_event.is_set():
            return {"seq_w_mbps": seq_w_mbps, "seq_r_mbps": 0.0, "rand4k_iops": 0.0, "lat4k_ms": [], "direct": used_direct, "series": sec_series}

        # 清理 Page Cache 提示（若非 O_DIRECT）
        if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
            try:
                tfd = os.open(test_file, os.O_RDONLY)
                os.posix_fadvise(tfd, 0, written, os.POSIX_FADV_DONTNEED)
                os.close(tfd)
            except Exception:
                pass

        # 2. 顺序读（1MB 块）
        flags_r = os.O_RDONLY
        try:
            fd_r = os.open(test_file, flags_r | O_DIRECT) if used_direct else os.open(test_file, flags_r)
        except OSError:
            fd_r = os.open(test_file, flags_r)
        read_b = 0
        tr0 = time.perf_counter()
        last_t = tr0
        last_b = 0
        try:
            while read_b < written:
                if cancel_event and cancel_event.is_set():
                    break
                data = os.read(fd_r, block_1m)
                if not data:
                    break
                read_b += len(data)
                now = time.perf_counter()
                if now - last_t >= 0.5:
                    inst_mbps = round(((read_b - last_b) / (1024.0 * 1024.0)) / max(1e-6, now - last_t), 1)
                    sec_series.append({"x": "R{:.1f}s".format(now - tr0), "y": inst_mbps})
                    last_t = now
                    last_b = read_b
        finally:
            os.close(fd_r)
        r_elapsed = max(1e-6, time.perf_counter() - tr0)
        seq_r_mbps = round((read_b / (1024.0 * 1024.0)) / r_elapsed, 2)

        # 3. 4K 随机读 IOPS 与 P99 延迟
        max_blocks = max(1, (written // block_4k) - 1)
        try:
            fd_4k = os.open(test_file, os.O_RDONLY | O_DIRECT) if used_direct else os.open(test_file, os.O_RDONLY)
        except OSError:
            fd_4k = os.open(test_file, os.O_RDONLY)
        t4_start = time.perf_counter()
        done_4k = 0
        try:
            for _ in range(rand_ios):
                if cancel_event and cancel_event.is_set():
                    break
                off = random.randint(0, max_blocks) * block_4k
                ts0 = time.perf_counter()
                os.lseek(fd_4k, off, os.SEEK_SET)
                os.read(fd_4k, block_4k)
                ts1 = time.perf_counter()
                lat4k_ms.append((ts1 - ts0) * 1000.0)
                done_4k += 1
        finally:
            os.close(fd_4k)
        e4 = max(1e-6, time.perf_counter() - t4_start)
        rand4k_iops = round(done_4k / e4, 1)

        return {
            "seq_w_mbps": seq_w_mbps,
            "seq_r_mbps": seq_r_mbps,
            "rand4k_iops": rand4k_iops,
            "lat4k_ms": lat4k_ms,
            "direct": used_direct,
            "series": sec_series,
        }
    finally:
        if os.path.exists(test_file):
            try:
                os.remove(test_file)
            except Exception:
                pass


def run_usb_bench(
    profile: Dict[str, Any],
    params: Optional[Dict[str, Any]] = None,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[str, int], None]] = None,
) -> Dict[str, Any]:
    """执行 USB 协议协商校验、O_DIRECT 顺序/4K 随机吞吐与多口并发掉速监测。"""
    started_at = ts_now()
    t0 = time.time()
    cfg = params or {}
    seq_mb = max(16, min(1024, int(cfg.get("seq_mb", 128))))
    rand_ios = max(50, min(2000, int(cfg.get("rand_ios", 400))))
    concurrent_ports = bool(cfg.get("concurrent_ports", True))

    targets = discover_usb_storage_targets()
    custom_dir = str(cfg.get("mountpoint") or "").strip()
    if custom_dir and os.path.isdir(custom_dir):
        targets = [{
            "block": "custom",
            "usb_port": "手动路径",
            "product": custom_dir,
            "speed_mbps": 0,
            "protocol": "Direct-IO",
            "mountpoint": custom_dir,
        }]

    mounted = [t for t in targets if t.get("mountpoint")]
    if not mounted:
        return {
            "module": "usb",
            "title": "USB (2.0/3.2) 协议吞吐与链路稳态测试",
            "passed": False,
            "grade": "FAIL",
            "summary": "发现 {} 个 USB 存储设备，但均未挂载可写路径（请插入 USB3 U盘/移动SSD 并挂载）".format(len(targets)),
            "duration_s": round(time.time() - t0, 2),
            "started_at": started_at,
            "finished_at": ts_now(),
            "kpis": [],
            "errors": {"usb_resets": 0, "speed_drops": 0, "io_errors": 1},
            "latency": summarize_samples([], unit="ms"),
            "series": {"title": "USB 实时读写吞吐曲线", "x_label": "阶段", "y_label": "速率(MB/s)", "points": []},
            "matrix": {"columns": [], "rows": []},
            "diagnostics": ["请插入已格式化的 USB3.2 移动硬盘或高速 U 盘，系统自动挂载后即可执行绕过缓存的真实协议带宽与多口并发压测。"],
        }

    dmesg_before = set(parse_dmesg_since(r"xhci|usb\s+\d|reset SuperSpeed|disconnect|URB"))
    LOG_BUS.log("usb", "启动 USB 协议性能压测: {} 个挂载盘 ({}), 顺序={}MB, 4K随机={}次".format(
        len(mounted), "多口并发" if concurrent_ports and len(mounted) > 1 else "单盘测试", seq_mb, rand_ios
    ), "INFO")

    results_map: Dict[str, Dict[str, Any]] = {}
    io_errors = 0

    def _worker(t_item: Dict[str, Any]):
        nonlocal io_errors
        try:
            res = _run_direct_io_bench(t_item["mountpoint"], seq_mb, rand_ios, cancel_event)
            results_map[t_item["block"]] = {"ok": True, "res": res, "item": t_item}
        except Exception as e:
            io_errors += 1
            results_map[t_item["block"]] = {"ok": False, "err": str(e), "item": t_item}

    if progress_cb:
        progress_cb("执行 USB Direct-IO 顺序与 4K 随机读写...", 30)

    if concurrent_ports and len(mounted) > 1:
        threads = [threading.Thread(target=_worker, args=(it,), daemon=True) for it in mounted]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
    else:
        for it in mounted:
            _worker(it)

    # 复核测试后 USB 链路速度与 dmesg 复位/掉线日志
    after_targets = {x["block"]: x for x in discover_usb_storage_targets()}
    dmesg_after = set(parse_dmesg_since(r"xhci|usb\s+\d|reset SuperSpeed|disconnect|URB"))
    new_usb_events = sorted(dmesg_after - dmesg_before)
    usb_resets = len(new_usb_events)

    rows: List[List[Any]] = []
    all_4k_lat: List[float] = []
    total_r_mbps = 0.0
    total_w_mbps = 0.0
    total_iops = 0.0
    speed_drops = 0
    first_series: List[Dict[str, Any]] = []
    diagnostics: List[str] = []

    for it in mounted:
        rec = results_map.get(it["block"]) or {}
        spd_before = it.get("speed_mbps", 0)
        spd_after = after_targets.get(it["block"], {}).get("speed_mbps", spd_before)
        if spd_before >= 5000 and 0 < spd_after < spd_before:
            speed_drops += 1
            diagnostics.append("严重隐患：USB 口 {} ({}) 在高负载读写期间发生链路降速 ({}M -> {}M)！请查差分走线与供电。".format(
                it["usb_port"], it["product"], spd_before, spd_after
            ))
        if it.get("protocol", "").startswith("BOT") and spd_before >= 5000:
            diagnostics.append("{} 使用了较慢的 BOT(usb-storage) 协议而非 UASP，可能影响 4K 随机 IOPS。".format(it["product"]))

        if rec.get("ok"):
            r = rec["res"]
            total_r_mbps += r["seq_r_mbps"]
            total_w_mbps += r["seq_w_mbps"]
            total_iops += r["rand4k_iops"]
            all_4k_lat.extend(r["lat4k_ms"])
            if not first_series and r["series"]:
                first_series = r["series"]
            l4 = summarize_samples(r["lat4k_ms"], unit="ms")
            rows.append([
                "{} ({})".format(it["usb_port"], it["block"]),
                "{}M / {}".format(spd_before or "-", it["protocol"]),
                "{:.1f} MB/s".format(r["seq_r_mbps"]),
                "{:.1f} MB/s".format(r["seq_w_mbps"]),
                "{:.0f} IOPS".format(r["rand4k_iops"]),
                "{:.2f} ms".format(l4["p99"]),
                "O_DIRECT" if r["direct"] else "O_SYNC",
                "PASS" if speed_drops == 0 else "WARN",
            ])
            LOG_BUS.log("usb", "{} ({}M {}): 顺序读={:.1f}MB/s, 写={:.1f}MB/s, 4K={:.0f}IOPS, P99={:.2f}ms".format(
                it["product"], spd_before, it["protocol"], r["seq_r_mbps"], r["seq_w_mbps"], r["rand4k_iops"], l4["p99"]
            ), "PASS")
        else:
            rows.append([it["usb_port"], "{}M".format(spd_before), "-", "-", "-", "-", rec.get("err", "错误"), "FAIL"])
            diagnostics.append("{} 压测异常: {}".format(it["product"], rec.get("err", "")))

    if usb_resets > 0:
        diagnostics.append("压测期间内核捕获 {} 条 USB 复位/掉链事件，例如: {}".format(usb_resets, new_usb_events[-1][:120]))
    if not diagnostics and io_errors == 0:
        diagnostics.append("USB 协议压测全程 0 掉链、0 降速，聚合顺序读 {:.1f} MB/s / 写 {:.1f} MB/s。".format(total_r_mbps, total_w_mbps))

    lat_summary = summarize_samples(all_4k_lat, unit="ms", buckets=12)
    passed = (io_errors == 0 and speed_drops == 0 and usb_resets == 0 and total_r_mbps > 0)
    grade = "A" if (passed and total_r_mbps >= 250.0) else ("B" if passed else ("C" if total_r_mbps > 0 else "FAIL"))

    return {
        "module": "usb",
        "title": "USB (2.0/3.2) 协议吞吐与链路稳态测试",
        "passed": passed,
        "grade": grade,
        "summary": "{} 口汇聚 读 {:.1f} / 写 {:.1f} MB/s | 4K {:.0f} IOPS | 降速={} | Reset={}".format(
            len(mounted), total_r_mbps, total_w_mbps, total_iops, speed_drops, usb_resets
        ),
        "duration_s": round(time.time() - t0, 2),
        "started_at": started_at,
        "finished_at": ts_now(),
        "kpis": [
            {"key": "usb_seq_read_mbps", "label": "汇聚顺序读速率", "value": round(total_r_mbps, 2), "unit": "MB/s", "higher_is_better": True},
            {"key": "usb_seq_write_mbps", "label": "汇聚顺序写速率", "value": round(total_w_mbps, 2), "unit": "MB/s", "higher_is_better": True},
            {"key": "usb_rand4k_iops", "label": "4K 随机读 IOPS", "value": round(total_iops, 1), "unit": "IOPS", "higher_is_better": True},
            {"key": "usb_4k_p99_ms", "label": "4K 延迟 P99", "value": lat_summary["p99"], "unit": "ms", "higher_is_better": False},
        ],
        "errors": {
            "usb_resets": usb_resets,
            "speed_drops": speed_drops,
            "io_errors": io_errors,
        },
        "latency": lat_summary,
        "series": {
            "title": "USB Direct-IO 实时吞吐过程曲线 (MB/s)",
            "x_label": "阶段时间",
            "y_label": "速率(MB/s)",
            "points": first_series,
        },
        "matrix": {
            "columns": ["USB口/块设备", "链路速率/协议", "1M顺序读", "1M顺序写", "4K随机IOPS", "4K P99延迟", "IO模式", "判定"],
            "rows": rows,
        },
        "diagnostics": diagnostics,
    }
