#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""(3) CAN / CANFD 协议层性能压测模块：
- 总线负载率阶梯压测（10% -> 30% -> 50% -> 70% -> 85% -> 95%）：实测帧率(fps)、丢帧率(%)、乱序数
- 原生 Linux SocketCAN + CAN_RAW_ERR_FILTER 实时捕获协议错误帧（仲裁丢失/总线错误/CRC错/控制器溢出）
- 解析 ip -d -s link show 获取精确硬件 TEC/REC 错误计数、状态机（ERROR-ACTIVE/PASSIVE/BUS-OFF）、RX Dropped
- 帧级微秒端到端传输延迟与抖动（P50/P95/P99/Max/Jitter）
- 支持 CANFD (BRS 5Mbps/8Mbps) 与采样点（sample-point / dsample-point）配置
"""

import os
import re
import select
import socket
import struct
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..stats import summarize_samples
from ..utils import LOG_BUS, NATIVE_BIN_DIR, run_cmd, ts_now

# Linux SocketCAN 常量
AF_CAN = getattr(socket, "AF_CAN", 29)
PF_CAN = getattr(socket, "PF_CAN", 29)
CAN_RAW = getattr(socket, "CAN_RAW", 1)
SOL_CAN_RAW = 101
CAN_RAW_ERR_FILTER = 2
CAN_RAW_FD_FRAMES = 5
CAN_ERR_FLAG = 0x20000000
CANFD_BRS = 0x01
CAN_FMT = "=IB3x8s"
CANFD_FMT = "=IBBBB64s"


def parse_can_link_stats(iface: str) -> Dict[str, Any]:
    """解析 `ip -d -s link show <iface>` 提取状态机、TEC/REC、Bus-Off、丢包计数。"""
    r = run_cmd("ip -d -s link show {}".format(iface), timeout=4)
    out = r.stdout or ""
    info: Dict[str, Any] = {
        "exists": r.returncode == 0 and bool(out),
        "state": "UNKNOWN",
        "tx_err": 0,
        "rx_err": 0,
        "bus_off": 0,
        "restarts": 0,
        "rx_packets": 0,
        "tx_packets": 0,
        "rx_errors": 0,
        "rx_dropped": 0,
        "tx_errors": 0,
        "tx_dropped": 0,
    }
    if not info["exists"]:
        return info

    m_st = re.search(r"can\s+state\s+([A-Z\-]+)", out)
    if m_st:
        info["state"] = m_st.group(1)
    m_berr = re.search(r"\(berr-counter\s+tx\s+(\d+)\s+rx\s+(\d+)\)", out)
    if m_berr:
        info["tx_err"] = int(m_berr.group(1))
        info["rx_err"] = int(m_berr.group(2))
    m_bo = re.search(r"re-started\s+bus-errors\s+arbit-lost\s+error-warn\s+error-pass\s+bus-off\s*\n\s*(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)", out)
    if m_bo:
        info["restarts"] = int(m_bo.group(1))
        info["bus_off"] = int(m_bo.group(6))

    lines = [ln.strip() for ln in out.splitlines()]
    for i, ln in enumerate(lines):
        if ln.startswith("RX:") and i + 1 < len(lines):
            nums = [int(x) for x in re.findall(r"\d+", lines[i + 1])]
            if len(nums) >= 4:
                info["rx_packets"] = nums[1]
                info["rx_errors"] = nums[2]
                info["rx_dropped"] = nums[3]
        elif ln.startswith("TX:") and i + 1 < len(lines):
            nums = [int(x) for x in re.findall(r"\d+", lines[i + 1])]
            if len(nums) >= 4:
                info["tx_packets"] = nums[1]
                info["tx_errors"] = nums[2]
                info["tx_dropped"] = nums[3]
    return info


def _bring_up_can(iface: str, bitrate: int, fd: bool, dbitrate: int, sample_point: Optional[float] = None) -> Tuple[bool, str]:
    run_cmd("ip link set {} down".format(iface), timeout=4)
    cmd = "ip link set {} type can bitrate {} restart-ms 100 berr-reporting on".format(iface, int(bitrate))
    if sample_point and 0.5 <= float(sample_point) <= 0.95:
        cmd += " sample-point {:.3f}".format(float(sample_point))
    if fd and dbitrate > 0:
        cmd += " fd on dbitrate {}".format(int(dbitrate))
    r = run_cmd(cmd, timeout=5)
    if r.returncode != 0:
        # 某些 CAN 控制器不支持 berr-reporting，回退基础配置
        cmd2 = "ip link set {} type can bitrate {} restart-ms 100".format(iface, int(bitrate))
        if fd and dbitrate > 0:
            cmd2 += " fd on dbitrate {}".format(int(dbitrate))
        r = run_cmd(cmd2, timeout=5)
        if r.returncode != 0:
            return False, (r.stderr or r.stdout).strip()
    run_cmd("ip link set {} txqueuelen 1000".format(iface), timeout=3)
    r2 = run_cmd("ip link set {} up".format(iface), timeout=4)
    if r2.returncode != 0:
        return False, (r2.stderr or r2.stdout).strip()
    return True, "OK"


def _estimate_frame_time_s(bitrate: int, fd: bool, dbitrate: int, dlc: int) -> float:
    """估算单帧在 CAN 总线上的物理占空时间（秒），用于精确计算目标总线负载率。"""
    if not fd:
        # 经典标准帧 11-bit ID + 8B 负载含位填充约 115 bits
        bits = 47 + min(8, dlc) * 8 + 12
        return float(bits) / float(max(10000, bitrate))
    # CANFD BRS：仲裁段约 32 bits @ bitrate，数据段+CRC 约 (dlc*8 + 30) bits @ dbitrate
    arb_t = 32.0 / float(max(10000, bitrate))
    data_t = float(dlc * 8 + 32) / float(max(bitrate, dbitrate))
    return arb_t + data_t


def _run_load_step(
    tx_iface: str,
    rx_iface: str,
    bitrate: int,
    fd: bool,
    dbitrate: int,
    dlc: int,
    load_pct: int,
    duration_s: float,
    cancel_event: Optional[threading.Event],
) -> Dict[str, Any]:
    """在指定总线负载率下执行 SocketCAN 实测，同步捕获错误帧与延迟分布。"""
    frame_t = _estimate_frame_time_s(bitrate, fd, dbitrate, dlc)
    target_fps = max(10.0, (float(load_pct) / 100.0) / max(1e-6, frame_t))
    max_frames = min(4000, max(50, int(target_fps * duration_s)))
    interval_s = 1.0 / target_fps

    s_tx = socket.socket(AF_CAN, socket.SOCK_RAW, CAN_RAW)
    s_rx = socket.socket(AF_CAN, socket.SOCK_RAW, CAN_RAW)
    try:
        if fd:
            s_tx.setsockopt(SOL_CAN_RAW, CAN_RAW_FD_FRAMES, 1)
            s_rx.setsockopt(SOL_CAN_RAW, CAN_RAW_FD_FRAMES, 1)
        # 订阅全部 CAN 协议错误帧
        s_rx.setsockopt(SOL_CAN_RAW, CAN_RAW_ERR_FILTER, struct.pack("=I", 0x1FFFFFFF))
        s_rx.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024)
        s_tx.bind((tx_iface,))
        s_rx.bind((rx_iface,))
        s_rx.setblocking(False)

        # 清空残余缓冲
        while True:
            rlist, _, _ = select.select([s_rx], [], [], 0.0)
            if not rlist:
                break
            try:
                s_rx.recv(72)
            except BlockingIOError:
                break

        send_ts: Dict[int, float] = {}
        rtts_ms: List[float] = []
        rx_seqs: List[int] = []
        err_frames = 0
        rx_done = threading.Event()
        frame_bytes = 72 if fd else 16

        def _rx_worker():
            nonlocal err_frames
            quiet_deadline = None
            while not rx_done.is_set() or (quiet_deadline and time.perf_counter() < quiet_deadline):
                rlist, _, _ = select.select([s_rx], [], [], 0.02)
                if not rlist:
                    if rx_done.is_set() and quiet_deadline is None:
                        quiet_deadline = time.perf_counter() + 0.12
                    continue
                while True:
                    try:
                        pkt = s_rx.recv(frame_bytes)
                    except BlockingIOError:
                        break
                    t_recv = time.perf_counter()
                    if len(pkt) < 16:
                        continue
                    can_id = struct.unpack("=I", pkt[:4])[0]
                    if can_id & CAN_ERR_FLAG:
                        err_frames += 1
                        continue
                    if (can_id & 0x7FF) != 0x321:
                        continue
                    payload = pkt[8:16] if len(pkt) >= 16 else b""
                    if len(payload) >= 4:
                        seq = struct.unpack("<I", payload[:4])[0]
                        rx_seqs.append(seq)
                        t_s = send_ts.get(seq)
                        if t_s is not None:
                            rtts_ms.append((t_recv - t_s) * 1000.0)

        t_rx = threading.Thread(target=_rx_worker, daemon=True)
        t_rx.start()

        sent = 0
        tx_fail = 0
        pad = bytes((i * 17) & 0xFF for i in range(64))
        t_start = time.perf_counter()
        next_t = t_start
        for seq in range(max_frames):
            if cancel_event and cancel_event.is_set():
                break
            now = time.perf_counter()
            if now < next_t:
                wait = next_t - now
                if wait > 0.0015:
                    time.sleep(wait - 0.0005)
                while time.perf_counter() < next_t:
                    pass
            next_t += interval_s

            send_ts[seq] = time.perf_counter()
            seq_bytes = struct.pack("<I", seq)
            if fd:
                data64 = (seq_bytes + pad)[:64]
                raw = struct.pack(CANFD_FMT, 0x321, min(64, dlc), CANFD_BRS, 0, 0, data64)
            else:
                data8 = (seq_bytes + pad)[:8]
                raw = struct.pack(CAN_FMT, 0x321, min(8, dlc), data8)
            try:
                s_tx.send(raw)
                sent += 1
            except OSError:
                tx_fail += 1
                time.sleep(0.001)

        elapsed = max(1e-6, time.perf_counter() - t_start)
        rx_done.set()
        t_rx.join(timeout=1.5)

        received = len(rx_seqs)
        lost = max(0, sent - received)
        loss_pct = round(lost / float(max(1, sent)) * 100.0, 2)
        out_of_order = 0
        for i in range(1, len(rx_seqs)):
            if rx_seqs[i] < rx_seqs[i - 1]:
                out_of_order += 1
        actual_fps = round(received / elapsed, 1)
        actual_load_pct = round(min(100.0, actual_fps * frame_t * 100.0), 1)
        lat_st = summarize_samples(rtts_ms, unit="ms", buckets=10)

        return {
            "target_load_pct": load_pct,
            "actual_load_pct": actual_load_pct,
            "sent": sent,
            "received": received,
            "lost": lost,
            "tx_fail": tx_fail,
            "loss_pct": loss_pct,
            "out_of_order": out_of_order,
            "err_frames": err_frames,
            "actual_fps": actual_fps,
            "latency": lat_st,
            "rtts_ms": rtts_ms,
            "passed": (lost == 0 and out_of_order == 0 and err_frames == 0 and tx_fail == 0 and sent > 0),
        }
    finally:
        s_tx.close()
        s_rx.close()


def run_can_bench(
    profile: Dict[str, Any],
    params: Optional[Dict[str, Any]] = None,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[str, int], None]] = None,
) -> Dict[str, Any]:
    """执行 CAN / CANFD 协议层性能压测。"""
    started_at = ts_now()
    t0 = time.time()
    cfg = params or {}
    can_cfg = profile.get("can") or {}
    groups = [g for g in (can_cfg.get("groups") or []) if g.get("enabled", True) is not False]
    rate_profiles = [p for p in (can_cfg.get("profiles") or []) if p.get("enabled", True) is not False]
    if not rate_profiles:
        rate_profiles = [{"label": "经典CAN 500K", "fd": False, "bitrate": 500000, "dbitrate": 0}]

    load_steps = cfg.get("load_steps") or [10, 30, 50, 70, 85, 95]
    load_steps = [max(5, min(98, int(x))) for x in load_steps]
    step_duration_s = max(0.5, min(15.0, float(cfg.get("step_duration_s", 1.5))))
    sample_point = cfg.get("sample_point")
    dlc_fd = max(8, min(64, int(cfg.get("fd_dlc", 64))))

    if not groups:
        return {
            "module": "can",
            "title": "CAN / CANFD 协议性能测试",
            "passed": False,
            "grade": "FAIL",
            "summary": "当前型号未启用任何 CAN 分组",
            "duration_s": round(time.time() - t0, 2),
            "started_at": started_at,
            "finished_at": ts_now(),
            "kpis": [],
            "errors": {"tec": 0, "rec": 0, "bus_off": 0, "err_frames": 0, "lost_frames": 0, "rx_dropped": 0},
            "latency": summarize_samples([], unit="ms"),
            "series": {"title": "总线负载 vs 帧率/丢帧", "x_label": "目标负载", "y_label": "实测帧率(fps)", "points": []},
            "matrix": {"columns": [], "rows": []},
            "diagnostics": ["请在配置文件中启用至少 1 组 CAN 通道（如 can0 <-> can1）并确认 120Ω 终端电阻已接入。"],
        }

    LOG_BUS.log("can", "启动 CAN/CANFD 协议性能压测: {}组 × {}种速率, 负载阶梯={}%".format(
        len(groups), len(rate_profiles), load_steps
    ), "INFO")

    rows: List[List[Any]] = []
    all_rtts: List[float] = []
    max_zero_loss_load = 0
    peak_fps = 0.0
    max_tec = 0
    max_rec = 0
    total_bus_off = 0
    total_err_frames = 0
    total_lost = 0
    total_rx_dropped = 0
    setup_errors = 0
    diagnostics: List[str] = []
    fps_by_load: Dict[int, List[float]] = {ld: [] for ld in load_steps}
    loss_by_load: Dict[int, List[float]] = {ld: [] for ld in load_steps}

    total_runs = max(1, len(groups) * len(rate_profiles) * len(load_steps))
    done_runs = 0

    for g in groups:
        if cancel_event and cancel_event.is_set():
            break
        tx_if = g.get("tx", "can0")
        rx_if = g.get("rx", "can1")
        gname = g.get("name") or "{}↔{}".format(tx_if, rx_if)

        for rp in rate_profiles:
            if cancel_event and cancel_event.is_set():
                break
            fd = bool(rp.get("fd", False))
            bitrate = int(rp.get("bitrate", 500000))
            dbitrate = int(rp.get("dbitrate", 0))
            label = rp.get("label") or ("CANFD {}/{}".format(bitrate, dbitrate) if fd else "CAN {}".format(bitrate))
            dlc = dlc_fd if fd else 8

            ok_tx, msg_tx = _bring_up_can(tx_if, bitrate, fd, dbitrate, sample_point)
            ok_rx, msg_rx = _bring_up_can(rx_if, bitrate, fd, dbitrate, sample_point)
            if not (ok_tx and ok_rx):
                setup_errors += 1
                err_txt = "{} / {}".format(msg_tx, msg_rx)
                rows.append([gname, label, "-", "-", "-", "-", "-", "-", err_txt, "FAIL"])
                diagnostics.append("{} ({}) 端口初始化失败: {}".format(gname, label, err_txt))
                LOG_BUS.log("can", "{} ({}) 初始化失败: {}".format(gname, label, err_txt), "FAIL")
                continue

            st_before = parse_can_link_stats(rx_if)
            for ld in load_steps:
                if cancel_event and cancel_event.is_set():
                    break
                done_runs += 1
                if progress_cb:
                    progress_cb("{} {} 负载 {}%".format(gname, label, ld), int(done_runs / float(total_runs) * 95))
                try:
                    res = _run_load_step(tx_if, rx_if, bitrate, fd, dbitrate, dlc, ld, step_duration_s, cancel_event)
                    st_after = parse_can_link_stats(rx_if)
                    st_tx_after = parse_can_link_stats(tx_if)

                    tec = max(st_tx_after["tx_err"], st_after["tx_err"])
                    rec = max(st_tx_after["rx_err"], st_after["rx_err"])
                    bo_inc = max(0, st_after["bus_off"] - st_before["bus_off"]) + st_tx_after["bus_off"]
                    drop_inc = max(0, st_after["rx_dropped"] - st_before["rx_dropped"])
                    st_before = st_after

                    max_tec = max(max_tec, tec)
                    max_rec = max(max_rec, rec)
                    total_bus_off += bo_inc
                    total_err_frames += res["err_frames"]
                    total_lost += res["lost"]
                    total_rx_dropped += drop_inc
                    all_rtts.extend(res["rtts_ms"])
                    fps_by_load[ld].append(res["actual_fps"])
                    loss_by_load[ld].append(res["loss_pct"])

                    if res["passed"]:
                        if ld > max_zero_loss_load:
                            max_zero_loss_load = ld
                        if res["actual_fps"] > peak_fps:
                            peak_fps = res["actual_fps"]

                    rows.append([
                        gname,
                        label,
                        "{}% (实测{}%)".format(ld, res["actual_load_pct"]),
                        "{}/{}".format(res["received"], res["sent"]),
                        "{:.1f} fps".format(res["actual_fps"]),
                        "{:.2f}%".format(res["loss_pct"]),
                        "{:.2f} ms".format(res["latency"]["p99"]),
                        "TEC:{}/REC:{}".format(tec, rec),
                        "错帧:{}/乱序:{}".format(res["err_frames"], res["out_of_order"]),
                        "PASS" if res["passed"] else "WARN",
                    ])
                    LOG_BUS.log(
                        "can",
                        "{} {} 负载{}%: 实测={:.1f}fps, 丢帧={}({:.2f}%), P99={:.2f}ms, TEC/REC={}/{}, 错帧={}".format(
                            gname, label, ld, res["actual_fps"], res["lost"], res["loss_pct"], res["latency"]["p99"], tec, rec, res["err_frames"]
                        ),
                        "PASS" if res["passed"] else "WARN",
                    )
                except Exception as e:
                    setup_errors += 1
                    rows.append([gname, label, "{}%".format(ld), "-", "-", "-", "-", "-", str(e), "FAIL"])
                    diagnostics.append("{} {} 负载{}% 异常: {}".format(gname, label, ld, e))

    lat_summary = summarize_samples(all_rtts, unit="ms", buckets=12)
    points = []
    for ld in load_steps:
        fs = fps_by_load.get(ld) or []
        ls = loss_by_load.get(ld) or []
        points.append({
            "x": "{}%".format(ld),
            "y": round(sum(fs) / float(len(fs)), 1) if fs else 0.0,
            "y2": round(max(ls), 2) if ls else 0.0,
        })

    if total_bus_off > 0:
        diagnostics.append("发生 {} 次 CAN Bus-Off！请重点核查 120Ω 终端电阻、CANH/CANL 走线长度及 CANFD 数据段采样点。".format(total_bus_off))
    if max_tec > 0 or max_rec > 0 or total_err_frames > 0:
        diagnostics.append("捕获到总线协议错误（TEC={}, REC={}, 错误帧={}），高数据段速率下建议微调采样点（如 0.75 / 0.80）。".format(max_tec, max_rec, total_err_frames))
    if total_rx_dropped > 0:
        diagnostics.append("内核 SocketCAN 接收丢包 {} 帧，建议调大 net.core.rmem_max 或优化 CAN IRQ 绑核。".format(total_rx_dropped))
    if not diagnostics and setup_errors == 0:
        diagnostics.append("CAN/CANFD 协议压测无错误帧与 Bus-Off，0 丢帧最高稳定负载达到 {}%。".format(max_zero_loss_load))

    passed = (setup_errors == 0 and total_bus_off == 0 and total_err_frames == 0 and max_zero_loss_load >= 50)
    grade = "A" if (passed and max_zero_loss_load >= 85 and total_lost == 0) else ("B" if passed else ("C" if max_zero_loss_load >= 10 else "FAIL"))

    native_probe = os.path.join(NATIVE_BIN_DIR, "gpio_can_probe")
    return {
        "module": "can",
        "title": "CAN / CANFD 协议性能测试",
        "passed": passed,
        "grade": grade,
        "summary": "0丢帧最高负载 {}% | 峰值 {:.1f}fps | P99={:.2f}ms | TEC/REC={}/{} | 错帧={}".format(
            max_zero_loss_load, peak_fps, lat_summary["p99"], max_tec, max_rec, total_err_frames
        ),
        "duration_s": round(time.time() - t0, 2),
        "started_at": started_at,
        "finished_at": ts_now(),
        "kpis": [
            {"key": "can_max_load_pct", "label": "0丢帧最高负载", "value": float(max_zero_loss_load), "unit": "%", "higher_is_better": True},
            {"key": "can_peak_fps", "label": "峰值实测帧率", "value": peak_fps, "unit": "fps", "higher_is_better": True},
            {"key": "can_latency_p99_ms", "label": "P99 传输延迟", "value": lat_summary["p99"], "unit": "ms", "higher_is_better": False},
            {"key": "can_err_frames", "label": "协议错误帧", "value": float(total_err_frames), "unit": "帧", "higher_is_better": False},
        ],
        "errors": {
            "setup_errors": setup_errors,
            "tec": max_tec,
            "rec": max_rec,
            "bus_off": total_bus_off,
            "err_frames": total_err_frames,
            "lost_frames": total_lost,
            "rx_dropped": total_rx_dropped,
        },
        "latency": lat_summary,
        "series": {
            "title": "CAN 目标总线负载率 vs 实测帧率(fps) & 丢帧率(%)",
            "x_label": "目标负载",
            "y_label": "实测帧率(fps)",
            "y2_label": "丢帧率(%)",
            "points": points,
        },
        "matrix": {
            "columns": ["通道", "速率方案", "负载率", "收/发帧", "实测帧率", "丢帧率", "P99延迟", "TEC/REC", "错帧/乱序", "判定"],
            "rows": rows,
        },
        "diagnostics": diagnostics,
        "meta": {"native_probe_available": os.path.isfile(native_probe)},
    }
