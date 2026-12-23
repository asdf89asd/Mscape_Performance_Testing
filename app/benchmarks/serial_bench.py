#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""(2) RS485 / RS232 串口协议层性能压测模块：
- 波特率阶梯扫频（9600 ~ 3000000 bps）：实测有效吞吐率、总线利用率、PRBS+CRC16 比特误码率(BER)
- 直接调用 Linux 内核 TIOCGICOUNT ioctl 读取底层硬件 Framing Error / Parity Error / FIFO Overrun / Break 增量
- RS485 半双工乒乓切换极限测试（Turnaround Time：20ms -> 10ms -> 5ms -> 2ms -> 1ms -> 0ms），精准抓首尾字节截断
- 帧往返延迟分布（Min / Avg / P50 / P95 / P99 / Max / Jitter）
"""

import os
import struct
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import fcntl
    import termios
except ImportError:
    fcntl = None
    termios = None

from ..stats import count_bit_errors, crc16_modbus, prbs_bytes, summarize_samples
from ..utils import LOG_BUS, ts_now
from .gpio_bench import _open_pin

# Linux 标准 TIOCGICOUNT ioctl 编号 (struct serial_icounter_struct, 11 个 int)
TIOCGICOUNT = 0x545D


def read_uart_icount(fd: int) -> Optional[Dict[str, int]]:
    """通过 Linux 内核 TIOCGICOUNT 读取底层 UART 硬件错误计数器。"""
    if fcntl is None or fd < 0:
        return None
    try:
        buf = bytearray(44)
        fcntl.ioctl(fd, TIOCGICOUNT, buf, True)
        vals = struct.unpack("11i", buf)
        return {
            "cts": vals[0],
            "dsr": vals[1],
            "rng": vals[2],
            "dcd": vals[3],
            "rx": vals[4],
            "tx": vals[5],
            "frame": vals[6],
            "overrun": vals[7],
            "parity": vals[8],
            "brk": vals[9],
            "buf_overrun": vals[10],
        }
    except Exception:
        return None


def diff_uart_icount(before: Optional[Dict[str, int]], after: Optional[Dict[str, int]]) -> Dict[str, int]:
    keys = ("frame", "overrun", "parity", "brk", "buf_overrun")
    if not before or not after:
        return {k: 0 for k in keys}
    return {k: max(0, int(after.get(k, 0)) - int(before.get(k, 0))) for k in keys}


def _switch_com_mode_gpio(gpio_mode: str, pin_name: str, pin_num: Optional[int], level: int, chip: Any = None, line: Any = None):
    if not pin_name and pin_num is None and chip is None:
        return
    pin = None
    try:
        pin, _ = _open_pin(gpio_mode, pin_name or "", pin_num, chip, line, "out")
        pin.write(level)
    except Exception as e:
        LOG_BUS.log("serial", "切换串口控制脚 ({}/{})={} 跳过: {}".format(pin_name, pin_num, level, e), "WARN")
    finally:
        if pin:
            pin.close()


def _open_serial_port(port: str, baudrate: int, timeout_s: float = 0.6):
    """优先使用 pyserial（支持任意非标高波特率），无 pyserial 时自动回退纯标准库 termios。"""
    try:
        import serial  # type: ignore
        ser = serial.Serial(
            port=port,
            baudrate=int(baudrate),
            bytesize=8,
            parity="N",
            stopbits=1,
            timeout=timeout_s,
            write_timeout=timeout_s,
        )
        ser.reset_input_buffer()
        ser.reset_output_buffer()
        return ser, ser.fileno()
    except ImportError:
        pass

    if termios is None:
        raise RuntimeError("当前平台无 pyserial 且不支持 POSIX termios")
    fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    attrs = termios.tcgetattr(fd)
    baud_const = getattr(termios, "B{}".format(int(baudrate)), None)
    if baud_const is None:
        os.close(fd)
        raise ValueError("纯 termios 不支持波特率 {}（请安装 python3-serial）".format(baudrate))
    attrs[0] = 0
    attrs[1] = 0
    attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
    attrs[3] = 0
    attrs[4] = baud_const
    attrs[5] = baud_const
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    termios.tcflush(fd, termios.TCIOFLUSH)

    class _RawSerial:
        def __init__(self, fdesc, tout):
            self._fd = fdesc
            self._tout = tout

        def write(self, data: bytes) -> int:
            return os.write(self._fd, data)

        def flush(self):
            termios.tcdrain(self._fd)

        def read(self, size: int) -> bytes:
            out = bytearray()
            dl = time.perf_counter() + self._tout
            while len(out) < size and time.perf_counter() < dl:
                try:
                    chunk = os.read(self._fd, size - len(out))
                    if chunk:
                        out.extend(chunk)
                        continue
                except BlockingIOError:
                    pass
                time.sleep(0.001)
            return bytes(out)

        def reset_input_buffer(self):
            termios.tcflush(self._fd, termios.TCIFLUSH)

        def close(self):
            try:
                os.close(self._fd)
            except Exception:
                pass

    return _RawSerial(fd, timeout_s), fd


def _build_framed_payload(seq: int, payload_len: int) -> bytes:
    """构造带头标识 + 序号 + PRBS 伪随机负载 + Modbus CRC16 校验尾的协议测试帧。"""
    body_len = max(8, int(payload_len) - 6)
    body = prbs_bytes(body_len, seed=(0xACE1 ^ (seq * 131)) & 0xFFFF)
    hdr = struct.pack(">HH", 0xAA55, seq & 0xFFFF)
    raw = hdr + body
    crc = crc16_modbus(raw)
    return raw + struct.pack("<H", crc)


def _verify_frame(expected: bytes, actual: bytes) -> Tuple[bool, int, bool]:
    """返回 (完全一致, 误码比特数, CRC校验是否通过)。"""
    bit_errs = count_bit_errors(expected, actual)
    crc_ok = False
    if len(actual) >= 6:
        calc = crc16_modbus(actual[:-2])
        recv = struct.unpack("<H", actual[-2:])[0]
        crc_ok = (calc == recv)
    return (bit_errs == 0 and len(actual) == len(expected)), bit_errs, crc_ok


def _bench_pair_at_baud(
    port_a: str,
    port_b: str,
    baudrate: int,
    frame_size: int,
    frame_count: int,
    is_loopback_self: bool,
    cancel_event: Optional[threading.Event],
) -> Dict[str, Any]:
    ser_a = None
    ser_b = None
    try:
        timeout_s = max(0.35, (frame_size * 10.0 / float(baudrate)) * 4.0 + 0.25)
        ser_a, fd_a = _open_serial_port(port_a, baudrate, timeout_s)
        if is_loopback_self:
            ser_b, fd_b = ser_a, fd_a
        else:
            ser_b, fd_b = _open_serial_port(port_b, baudrate, timeout_s)

        ic_a0 = read_uart_icount(fd_a)
        ic_b0 = read_uart_icount(fd_b)

        total_bits = 0
        bit_errors = 0
        crc_errors = 0
        ok_frames = 0
        rtts_ms: List[float] = []

        t_start = time.perf_counter()
        for seq in range(frame_count):
            if cancel_event and cancel_event.is_set():
                break
            pkt = _build_framed_payload(seq, frame_size)
            total_bits += len(pkt) * 8

            t0 = time.perf_counter()
            ser_a.write(pkt)
            ser_a.flush()
            rx = ser_b.read(len(pkt))
            t1 = time.perf_counter()

            ok, berr, crc_ok = _verify_frame(pkt, rx)
            bit_errors += berr
            if not crc_ok:
                crc_errors += 1
            if ok:
                ok_frames += 1
                rtts_ms.append((t1 - t0) * 1000.0)
            else:
                ser_b.reset_input_buffer()

        elapsed = max(1e-6, time.perf_counter() - t_start)
        ic_a1 = read_uart_icount(fd_a)
        ic_b1 = read_uart_icount(fd_b)
        hw_err_a = diff_uart_icount(ic_a0, ic_a1)
        hw_err_b = diff_uart_icount(ic_b0, ic_b1) if not is_loopback_self else {k: 0 for k in hw_err_a}
        hw_err = {k: hw_err_a[k] + hw_err_b[k] for k in hw_err_a}

        # 有效数据速率 (kbps) 及理论 8N1 利用率
        good_bytes = ok_frames * frame_size
        eff_kbps = round((good_bytes * 8.0) / elapsed / 1000.0, 2)
        theory_kbps = (baudrate * 8.0 / 10.0) / 1000.0
        util_pct = round(min(100.0, eff_kbps / max(0.001, theory_kbps) * 100.0), 1)
        ber = float(bit_errors) / float(max(1, total_bits))
        lat_st = summarize_samples(rtts_ms, unit="ms", buckets=10)

        return {
            "ok": True,
            "baudrate": baudrate,
            "frames_sent": frame_count,
            "frames_ok": ok_frames,
            "eff_kbps": eff_kbps,
            "util_pct": util_pct,
            "bit_errors": bit_errors,
            "ber": ber,
            "crc_errors": crc_errors,
            "hw_err": hw_err,
            "latency": lat_st,
            "rtts_ms": rtts_ms,
            "passed": (ok_frames == frame_count and bit_errors == 0 and sum(hw_err.values()) == 0),
        }
    finally:
        if ser_a is not None:
            ser_a.close()
        if ser_b is not None and ser_b is not ser_a:
            ser_b.close()


def _bench_rs485_turnaround(
    port_a: str,
    port_b: str,
    baudrate: int,
    gaps_ms: List[float],
    cancel_event: Optional[threading.Event],
) -> Dict[str, Any]:
    """RS485 半双工乒乓切换极限测试：逐步压缩 A->B 后 B->A 回复间隙，测出不截断首尾字节的最小安全时间。"""
    ser_a = None
    ser_b = None
    results = []
    min_safe_ms: Optional[float] = None
    try:
        ser_a, _ = _open_serial_port(port_a, baudrate, 0.4)
        ser_b, _ = _open_serial_port(port_b, baudrate, 0.4)
        pkt_req = _build_framed_payload(101, 32)
        pkt_rsp = _build_framed_payload(202, 32)

        for gap in gaps_ms:
            if cancel_event and cancel_event.is_set():
                break
            rounds = 10
            ok_cnt = 0
            for _ in range(rounds):
                ser_a.reset_input_buffer()
                ser_b.reset_input_buffer()
                ser_a.write(pkt_req)
                ser_a.flush()
                rx_b = ser_b.read(len(pkt_req))
                if gap > 0:
                    time.sleep(gap / 1000.0)
                ser_b.write(pkt_rsp)
                ser_b.flush()
                rx_a = ser_a.read(len(pkt_rsp))
                if rx_b == pkt_req and rx_a == pkt_rsp:
                    ok_cnt += 1
            ok_flag = (ok_cnt == rounds)
            results.append({"gap_ms": gap, "ok_cnt": ok_cnt, "total": rounds, "passed": ok_flag})
            if ok_flag:
                min_safe_ms = gap
        return {"ok": True, "min_safe_ms": min_safe_ms, "steps": results}
    except Exception as e:
        return {"ok": False, "min_safe_ms": None, "steps": [], "error": str(e)}
    finally:
        if ser_a is not None:
            ser_a.close()
        if ser_b is not None:
            ser_b.close()


def run_serial_bench(
    profile: Dict[str, Any],
    params: Optional[Dict[str, Any]] = None,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[str, int], None]] = None,
) -> Dict[str, Any]:
    """执行 RS485 / RS232 协议层性能压测。"""
    started_at = ts_now()
    t0 = time.time()
    cfg = params or {}
    ser_cfg = profile.get("serial") or {}
    com_mode = str(cfg.get("com_mode") or "rs485").lower()  # rs485 | rs232
    baud_steps = cfg.get("baudrates") or [9600, 115200, 230400, 460800, 921600]
    baud_steps = [int(b) for b in baud_steps if int(b) > 0]
    frame_size = max(16, min(1024, int(cfg.get("frame_size", 128))))
    frame_count = max(5, min(500, int(cfg.get("frame_count", 30))))
    test_turnaround = bool(cfg.get("test_turnaround", True)) and com_mode == "rs485"

    groups = [
        g for g in (ser_cfg.get("rs485_groups" if com_mode == "rs485" else "rs232_groups") or [])
        if g.get("enabled", True) is not False
    ]
    if not groups:
        return {
            "module": "serial",
            "title": "COM 口 ({}) 协议性能测试".format(com_mode.upper()),
            "passed": False,
            "grade": "FAIL",
            "summary": "当前型号未启用任何 {} 串口分组".format(com_mode.upper()),
            "duration_s": round(time.time() - t0, 2),
            "started_at": started_at,
            "finished_at": ts_now(),
            "kpis": [],
            "errors": {"bit_errors": 0, "crc_errors": 0, "framing": 0, "overrun": 0, "parity": 0},
            "latency": summarize_samples([], unit="ms"),
            "series": {"title": "波特率阶梯吞吐", "x_label": "波特率", "y_label": "有效速率(kbps)", "points": []},
            "matrix": {"columns": [], "rows": []},
            "diagnostics": ["请先在配置文件中启用 {} 串口分组，或切换 485/232 模式。".format(com_mode.upper())],
        }

    gpio_mode = ser_cfg.get("gpio_mode", "name")
    target_level = int(ser_cfg.get("rs485_level", 0) if com_mode == "rs485" else ser_cfg.get("rs232_level", 1))
    LOG_BUS.log("serial", "启动 {} 协议性能压测: {} 组, 波特率阶梯={}, 帧长={}B×{}帧".format(
        com_mode.upper(), len(groups), baud_steps, frame_size, frame_count
    ), "INFO")

    rows: List[List[Any]] = []
    all_rtts: List[float] = []
    total_bit_err = 0
    total_crc_err = 0
    total_hw = {"frame": 0, "overrun": 0, "parity": 0, "brk": 0, "buf_overrun": 0}
    max_ok_baud = 0
    peak_kbps = 0.0
    min_turnaround_ms: Optional[float] = None
    open_errors = 0
    diagnostics: List[str] = []
    series_agg: Dict[int, List[float]] = {b: [] for b in baud_steps}
    ber_agg: Dict[int, List[float]] = {b: [] for b in baud_steps}

    total_steps = max(1, len(groups) * len(baud_steps))
    done_steps = 0

    for g in groups:
        if cancel_event and cancel_event.is_set():
            break
        gname = g.get("name") or "串口组"
        if com_mode == "rs485":
            pa, pb = g.get("port_a", ""), g.get("port_b", "")
            _switch_com_mode_gpio(gpio_mode, g.get("gpio_a_name", ""), g.get("gpio_a_num"), target_level, g.get("gpio_a_chip"), g.get("gpio_a_line"))
            _switch_com_mode_gpio(gpio_mode, g.get("gpio_b_name", ""), g.get("gpio_b_num"), target_level, g.get("gpio_b_chip"), g.get("gpio_b_line"))
            is_self = False
        else:
            pa = g.get("port", "")
            pb = pa
            _switch_com_mode_gpio(gpio_mode, g.get("gpio_name", ""), g.get("gpio_num"), target_level, g.get("gpio_chip"), g.get("gpio_line"))
            is_self = True

        time.sleep(0.05)
        for baud in baud_steps:
            if cancel_event and cancel_event.is_set():
                break
            done_steps += 1
            if progress_cb:
                progress_cb("{} @ {} bps".format(gname, baud), int(done_steps / float(total_steps) * 85))
            try:
                res = _bench_pair_at_baud(pa, pb, baud, frame_size, frame_count, is_self, cancel_event)
                total_bit_err += res["bit_errors"]
                total_crc_err += res["crc_errors"]
                for k in total_hw:
                    total_hw[k] += res["hw_err"].get(k, 0)
                all_rtts.extend(res["rtts_ms"])
                series_agg[baud].append(res["eff_kbps"])
                ber_agg[baud].append(res["ber"])
                if res["passed"]:
                    if baud > max_ok_baud:
                        max_ok_baud = baud
                    if res["eff_kbps"] > peak_kbps:
                        peak_kbps = res["eff_kbps"]

                hw_str = "F:{}/O:{}/P:{}".format(res["hw_err"]["frame"], res["hw_err"]["overrun"], res["hw_err"]["parity"])
                rows.append([
                    gname,
                    "{}↔{}".format(os.path.basename(pa), os.path.basename(pb)),
                    str(baud),
                    "{}/{}".format(res["frames_ok"], res["frames_sent"]),
                    "{:.1f} kbps ({:.0f}%)".format(res["eff_kbps"], res["util_pct"]),
                    "{:.2e}".format(res["ber"]),
                    "{:.2f} ms".format(res["latency"]["p99"]),
                    hw_str,
                    "PASS" if res["passed"] else "FAIL",
                ])
                LOG_BUS.log(
                    "serial",
                    "{} @ {}bps: 成功={}/{}, 吞吐={:.1f}kbps, BER={:.2e}, 硬件错({})".format(
                        gname, baud, res["frames_ok"], res["frames_sent"], res["eff_kbps"], res["ber"], hw_str
                    ),
                    "PASS" if res["passed"] else "WARN",
                )
            except Exception as e:
                open_errors += 1
                rows.append([gname, "{}↔{}".format(pa, pb), str(baud), "0/{}".format(frame_count), "-", "-", "-", str(e), "FAIL"])
                diagnostics.append("{} @ {}bps 失败: {}".format(gname, baud, e))
                LOG_BUS.log("serial", "{} @ {}bps 异常: {}".format(gname, baud, e), "FAIL")

        # RS485 半双工方向切换最小间隔测试
        if test_turnaround and not (cancel_event and cancel_event.is_set()):
            ta_baud = max_ok_baud or 115200
            if progress_cb:
                progress_cb("{} 485 半双工切换极限探测...".format(gname), 92)
            ta = _bench_rs485_turnaround(pa, pb, ta_baud, [20, 10, 5, 2, 1, 0], cancel_event)
            if ta["ok"] and ta["min_safe_ms"] is not None:
                if min_turnaround_ms is None or ta["min_safe_ms"] > min_turnaround_ms:
                    min_turnaround_ms = ta["min_safe_ms"]
                LOG_BUS.log("serial", "{} RS485 半双工 0 误码最小切换间隔 = {} ms (@{}bps)".format(gname, ta["min_safe_ms"], ta_baud), "PASS")
                if ta["min_safe_ms"] >= 10:
                    diagnostics.append("{} 的 RS485 半双工安全切换间隔需 ≥{}ms，硬件自动换向或收发器使能延时偏大。".format(gname, ta["min_safe_ms"]))

    lat_summary = summarize_samples(all_rtts, unit="ms", buckets=12)
    points = []
    for b in baud_steps:
        vs = series_agg.get(b) or []
        bs = ber_agg.get(b) or []
        points.append({
            "x": str(b),
            "y": round(sum(vs) / float(len(vs)), 2) if vs else 0.0,
            "y2": round(max(bs) * 100.0, 4) if bs else 0.0,
        })

    if total_hw["frame"] > 0:
        diagnostics.append("检测到 {} 次 UART 硬件帧错误(Framing Error)！常见原因：高波特率时钟分频误差过大、485 差分 A/B 反接或终端匹配不良。".format(total_hw["frame"]))
    if total_hw["overrun"] > 0 or total_hw["buf_overrun"] > 0:
        diagnostics.append("检测到 UART FIFO 溢出(Overrun={})！高速连续收发时系统中断响应不及时，建议检查 DMA/中断亲和性。".format(total_hw["overrun"] + total_hw["buf_overrun"]))
    if not diagnostics and open_errors == 0:
        diagnostics.append("{} 协议扫频全程无硬件帧错与溢出，最高无误码波特率 {} bps。".format(com_mode.upper(), max_ok_baud))

    passed = (open_errors == 0 and max_ok_baud >= 115200 and total_hw["frame"] == 0 and total_hw["overrun"] == 0)
    grade = "A" if (passed and max_ok_baud >= 921600 and total_bit_err == 0) else ("B" if passed else ("C" if max_ok_baud > 0 else "FAIL"))

    kpis = [
        {"key": "serial_max_baud", "label": "0误码最高波特率", "value": float(max_ok_baud), "unit": "bps", "higher_is_better": True},
        {"key": "serial_peak_kbps", "label": "峰值有效吞吐", "value": peak_kbps, "unit": "kbps", "higher_is_better": True},
        {"key": "serial_latency_p99_ms", "label": "P99 帧延迟", "value": lat_summary["p99"], "unit": "ms", "higher_is_better": False},
        {"key": "serial_turnaround_ms", "label": "485最小切换间隔", "value": float(min_turnaround_ms) if min_turnaround_ms is not None else 0.0, "unit": "ms", "higher_is_better": False},
    ]

    return {
        "module": "serial",
        "title": "COM 口 ({}) 协议性能测试".format(com_mode.upper()),
        "passed": passed,
        "grade": grade,
        "summary": "最高无误码 {}bps | 峰值 {:.1f}kbps | P99={:.2f}ms | 485切换={}ms | 硬件错={}".format(
            max_ok_baud, peak_kbps, lat_summary["p99"],
            min_turnaround_ms if min_turnaround_ms is not None else "-",
            sum(total_hw.values()),
        ),
        "duration_s": round(time.time() - t0, 2),
        "started_at": started_at,
        "finished_at": ts_now(),
        "kpis": kpis,
        "errors": {
            "open_errors": open_errors,
            "bit_errors": total_bit_err,
            "crc_errors": total_crc_err,
            "framing": total_hw["frame"],
            "overrun": total_hw["overrun"] + total_hw["buf_overrun"],
            "parity": total_hw["parity"],
        },
        "latency": lat_summary,
        "series": {
            "title": "波特率阶梯 vs 有效吞吐(kbps) & 误码率(%)",
            "x_label": "波特率(bps)",
            "y_label": "有效速率(kbps)",
            "y2_label": "误码率(%)",
            "points": points,
        },
        "matrix": {
            "columns": ["串口组", "端口对", "波特率", "收发帧", "有效吞吐(利用率)", "误码率 BER", "P99延迟", "内核硬件错(F/O/P)", "判定"],
            "rows": rows,
        },
        "diagnostics": diagnostics,
    }
