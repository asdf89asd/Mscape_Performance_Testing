#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""(5) Ethernet (1G / 2.5G / 10G) 协议层深度性能压测模块：
- TCP 双向全双工压测（iperf3 --bidir）+ TCP 重传计数监控 + 秒级吞吐曲线
- UDP 大小包阶梯压测（简化 RFC2544：64B 小包测 PPS / 512B / 1470B 大包测线速、丢包率与抖动 Jitter）
- 高频 Ping 延迟分布（Min / Avg / P50 / P95 / P99 / Max / Jitter）
- 网卡底层 PHY/MAC 硬件错包前后差值（ethtool -S + sysfs：CRC 错、Missed、FIFO 错、Drop）
- 支持双网口 Linux netns 隔离自环（一根网线短接板卡两个网口，无需外接测试机即可真物理线缆打流）
"""

import json
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..compat import is_virtual_net_iface
from ..stats import summarize_samples
from ..utils import LOG_BUS, read_text, run_cmd, ts_now


def list_physical_eth_ifaces() -> List[Dict[str, Any]]:
    net_dir = "/sys/class/net"
    out: List[Dict[str, Any]] = []
    if not os.path.isdir(net_dir):
        return out
    for name in sorted(os.listdir(net_dir)):
        if is_virtual_net_iface(name) or name.startswith(("wl", "wwan")):
            continue
        if os.path.isdir(os.path.join(net_dir, name, "wireless")):
            continue
        oper = read_text(os.path.join(net_dir, name, "operstate"), "unknown")
        spd = read_text(os.path.join(net_dir, name, "speed"), "")
        carrier = read_text(os.path.join(net_dir, name, "carrier"), "0")
        ip_r = run_cmd("ip -4 -o addr show dev {} 2>/dev/null".format(name), timeout=3)
        m_ip = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", ip_r.stdout or "")
        out.append({
            "name": name,
            "operstate": oper,
            "carrier": carrier == "1",
            "speed_mbps": int(spd) if spd.isdigit() else 0,
            "ip": m_ip.group(1) if m_ip else "",
        })
    return out


def read_nic_hw_errors(iface: str) -> Dict[str, int]:
    """合并读取 sysfs 与 ethtool -S 的网卡底层错包计数器（抓 CRC/FCS/Missed/FIFO/Drop 暗病）。"""
    errs = {
        "rx_crc_errors": 0,
        "rx_errors": 0,
        "rx_dropped": 0,
        "rx_missed": 0,
        "tx_errors": 0,
        "tx_dropped": 0,
    }
    stat_dir = "/sys/class/net/{}/statistics".format(iface)
    for k, fn in (
        ("rx_crc_errors", "rx_crc_errors"),
        ("rx_errors", "rx_errors"),
        ("rx_dropped", "rx_dropped"),
        ("rx_missed", "rx_missed_errors"),
        ("tx_errors", "tx_errors"),
        ("tx_dropped", "tx_dropped"),
    ):
        v = read_text(os.path.join(stat_dir, fn), "0")
        if v.isdigit():
            errs[k] = int(v)

    if shutil.which("ethtool"):
        r = run_cmd("ethtool -S {} 2>/dev/null".format(iface), timeout=4)
        for ln in (r.stdout or "").splitlines():
            m = re.match(r"^\s*([A-Za-z0-9_.\-]+)\s*:\s*(\d+)\s*$", ln)
            if not m:
                continue
            key_low = m.group(1).lower()
            val = int(m.group(2))
            if "crc" in key_low or "fcs" in key_low:
                errs["rx_crc_errors"] = max(errs["rx_crc_errors"], val)
            elif "rx_missed" in key_low or "fifo" in key_low and "rx" in key_low:
                errs["rx_missed"] = max(errs["rx_missed"], val)
    return errs


def diff_nic_errors(before: Dict[str, int], after: Dict[str, int]) -> Dict[str, int]:
    return {k: max(0, int(after.get(k, 0)) - int(before.get(k, 0))) for k in before}


def _ping_rtt_distribution(target_ip: str, iface: str = "", count: int = 40, cancel_event: Optional[threading.Event] = None) -> Dict[str, Any]:
    cmd = ["ping", "-c", str(count), "-i", "0.05", "-W", "1"]
    if iface:
        cmd.extend(["-I", iface])
    cmd.append(target_ip)
    r = run_cmd(cmd, timeout=max(10.0, count * 0.12 + 5.0), cancel_event=cancel_event)
    rtts = [float(x) for x in re.findall(r"time=([0-9.]+)\s*ms", r.stdout or "")]
    m_loss = re.search(r"(\d+(?:\.\d+)?)%\s*packet loss", r.stdout or "")
    loss_pct = float(m_loss.group(1)) if m_loss else (100.0 if not rtts else 0.0)
    return {
        "rtts_ms": rtts,
        "loss_pct": loss_pct,
        "stats": summarize_samples(rtts, unit="ms", buckets=12),
    }


def _run_iperf3_json(args: List[str], timeout_s: float, cancel_event: Optional[threading.Event]) -> Tuple[bool, Dict[str, Any], str]:
    r = run_cmd(["iperf3", "-J"] + args, timeout=timeout_s, cancel_event=cancel_event)
    raw = (r.stdout or "").strip()
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
            if data.get("error"):
                return False, data, str(data["error"])
            return (r.returncode == 0), data, ""
        except Exception as e:
            return False, {}, "iperf3 JSON 解析失败: {}".format(e)
    return False, {}, (r.stderr or r.stdout or "iperf3 执行失败").strip()


def run_eth_bench(
    profile: Dict[str, Any],
    params: Optional[Dict[str, Any]] = None,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[str, int], None]] = None,
) -> Dict[str, Any]:
    """执行以太网协议层深度压测（TCP 双向/重传 + UDP 大小包丢包抖动 + ethtool CRC 差值 + 延迟分布）。"""
    started_at = ts_now()
    t0 = time.time()
    cfg = params or {}
    eth_cfg = profile.get("ethernet") or {}

    ifaces = list_physical_eth_ifaces()
    primary_if = cfg.get("iface") or (next((x["name"] for x in ifaces if x["carrier"]), ifaces[0]["name"]) if ifaces else "")
    server_ip = str(cfg.get("server_ip") if cfg.get("server_ip") is not None else (eth_cfg.get("iperf_server_ip") or "")).strip()
    port = int(cfg.get("port") or eth_cfg.get("iperf_port") or 5201)
    duration_s = max(3, min(60, int(cfg.get("duration_s") or eth_cfg.get("iperf_duration_s") or 8)))
    parallel = max(1, min(16, int(cfg.get("parallel") or eth_cfg.get("iperf_parallel") or 4)))
    run_udp_matrix = bool(cfg.get("udp_matrix", True))
    udp_bw_mbps = max(10, min(10000, int(cfg.get("udp_bw_mbps", 500))))
    dual_netns = bool(cfg.get("dual_netns", False))
    peer_iface = str(cfg.get("peer_iface") or "").strip()

    if not shutil.which("iperf3"):
        return {
            "module": "ethernet",
            "title": "Ethernet (1G/2.5G/10G) 协议性能测试",
            "passed": False,
            "grade": "FAIL",
            "summary": "系统未安装 iperf3，无法执行协议层打流测试",
            "duration_s": round(time.time() - t0, 2),
            "started_at": started_at,
            "finished_at": ts_now(),
            "kpis": [],
            "errors": {"rx_crc_errors": 0, "tcp_retransmits": 0, "udp_loss_pct": 0.0},
            "latency": summarize_samples([], unit="ms"),
            "series": {"title": "TCP 秒级吞吐曲线", "x_label": "时间(s)", "y_label": "带宽(Mbps)", "points": []},
            "matrix": {"columns": [], "rows": []},
            "diagnostics": ["请安装 iperf3（安装包内置 offline_packages 中已包含 iperf3 离线包）。"],
        }

    # 若未指定对端 IP 且未选双口 netns，则使用本机环回 127.0.0.1（演示协议栈性能并明确提示）
    local_srv_proc = None
    ns_name = ""
    bind_ip = ""
    link_speed_mbps = 0
    for item in ifaces:
        if item["name"] == primary_if:
            link_speed_mbps = item["speed_mbps"]
            bind_ip = item["ip"]
            break

    diagnostics: List[str] = []
    rows: List[List[Any]] = []
    tcp_tx_mbps = 0.0
    tcp_rx_mbps = 0.0
    tcp_retrans = 0
    udp_max_pps = 0.0
    udp_worst_loss = 0.0
    udp_worst_jitter = 0.0
    series_points: List[Dict[str, Any]] = []
    lat_summary = summarize_samples([], unit="ms")
    nic_err_before = read_nic_hw_errors(primary_if) if primary_if else {}
    nic_err_delta: Dict[str, int] = {k: 0 for k in nic_err_before}

    try:
        # 双网口 Linux netns 隔离自环（真物理线缆全双工测试）
        if dual_netns and primary_if and peer_iface and primary_if != peer_iface:
            ns_name = "bench_eth_ns"
            LOG_BUS.log("ethernet", "初始化双网口 netns 隔离自环: {} <-> {}({})".format(primary_if, peer_iface, ns_name), "INFO")
            run_cmd("ip netns del {} 2>/dev/null || true".format(ns_name), timeout=4)
            run_cmd("ip netns add {}".format(ns_name), timeout=4)
            run_cmd("ip link set {} netns {}".format(peer_iface, ns_name), timeout=4)
            run_cmd("ip addr flush dev {} && ip addr add 192.168.250.1/24 dev {} && ip link set {} up".format(primary_if, primary_if, primary_if), timeout=5)
            run_cmd("ip netns exec {} ip addr add 192.168.250.2/24 dev {} && ip netns exec {} ip link set {} up".format(ns_name, peer_iface, ns_name, peer_iface), timeout=5)
            time.sleep(1.5)
            server_ip = "192.168.250.2"
            bind_ip = "192.168.250.1"
            local_srv_proc = subprocess.Popen(
                ["ip", "netns", "exec", ns_name, "iperf3", "-s", "-p", str(port)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            time.sleep(0.6)
        elif not server_ip:
            server_ip = "127.0.0.1"
            bind_ip = ""
            diagnostics.append("未填写远端 iperf3 服务器 IP，本次运行为本机协议栈环回测试；若要测真实物理网口 PHY/网线，请填写对端 IP 或勾选「双网口自环」。")
            local_srv_proc = subprocess.Popen(
                ["iperf3", "-s", "-p", str(port)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            time.sleep(0.5)

        LOG_BUS.log("ethernet", "启动以太网协议压测: 网口={}({}Mbps) -> {}:{}, 时长={}s, 并行={}流".format(
            primary_if or "lo", link_speed_mbps, server_ip, port, duration_s, parallel
        ), "INFO")

        # 1. 高频 RTT 延迟分布测试
        if progress_cb:
            progress_cb("采集网络 RTT 延迟分布...", 15)
        ping_res = _ping_rtt_distribution(server_ip, "" if server_ip == "127.0.0.1" else primary_if, count=40, cancel_event=cancel_event)
        lat_summary = ping_res["stats"]
        rows.append([
            "ICMP 延迟分布",
            "40 包 @ 20pps",
            "-",
            "P50={:.2f} / P99={:.2f} ms".format(lat_summary["p50"], lat_summary["p99"]),
            "{:.2f} ms".format(lat_summary["jitter"]),
            "{:.1f}%".format(ping_res["loss_pct"]),
            "PASS" if ping_res["loss_pct"] == 0 else "WARN",
        ])

        # 2. TCP 双向全双工压测（兼容不支持 --bidir 的旧版 iperf3）
        if not (cancel_event and cancel_event.is_set()):
            if progress_cb:
                progress_cb("执行 TCP 双向全双工压测 ({}s)...".format(duration_s), 35)
            tcp_args = ["-c", server_ip, "-p", str(port), "-t", str(duration_s), "-P", str(parallel), "--bidir"]
            if bind_ip:
                tcp_args.extend(["-B", bind_ip])
            ok_tcp, tcp_data, tcp_err = _run_iperf3_json(tcp_args, duration_s + 15, cancel_event)
            if not ok_tcp and ("bidir" in tcp_err.lower() or "unrecognized" in tcp_err.lower()):
                tcp_args.remove("--bidir")
                ok_tcp, tcp_data, tcp_err = _run_iperf3_json(tcp_args, duration_s + 15, cancel_event)

            if ok_tcp:
                end = tcp_data.get("end") or {}
                s_tx = end.get("sum_sent") or {}
                s_rx = end.get("sum_received") or {}
                s_tx_bidir = end.get("sum_sent_bidir_reverse") or {}
                s_rx_bidir = end.get("sum_received_bidir_reverse") or {}
                tcp_tx_mbps = round(float(s_tx.get("bits_per_second", 0.0)) / 1e6, 2)
                tcp_rx_mbps = round(float((s_rx_bidir or s_rx).get("bits_per_second", 0.0)) / 1e6, 2)
                tcp_retrans = int(s_tx.get("retransmits", 0)) + int(s_tx_bidir.get("retransmits", 0))

                # 提取秒级时间序列
                for idx_iv, iv in enumerate(tcp_data.get("intervals") or []):
                    sm = iv.get("sum") or {}
                    sm_rev = iv.get("sum_bidir_reverse") or {}
                    series_points.append({
                        "x": "{}s".format(idx_iv + 1),
                        "y": round(float(sm.get("bits_per_second", 0.0)) / 1e6, 1),
                        "y2": round(float(sm_rev.get("bits_per_second", 0.0)) / 1e6, 1) if sm_rev else None,
                    })

                rows.append([
                    "TCP 双向全双工",
                    "{} 流 × {}s".format(parallel, duration_s),
                    "TX {:.1f} / RX {:.1f} Mbps".format(tcp_tx_mbps, tcp_rx_mbps),
                    "重传 {} 次".format(tcp_retrans),
                    "-",
                    "0%",
                    "PASS" if tcp_retrans < 50 else "WARN",
                ])
                LOG_BUS.log("ethernet", "TCP 压测完成: TX={:.1f}Mbps, RX={:.1f}Mbps, 重传={}".format(tcp_tx_mbps, tcp_rx_mbps, tcp_retrans), "PASS")
            else:
                rows.append(["TCP 双向全双工", "-", "-", tcp_err, "-", "-", "FAIL"])
                diagnostics.append("TCP 压测失败: {}".format(tcp_err))

        # 3. UDP 大小包阶梯压测（RFC2544 风格：64B 小包测 PPS，512B、1470B 测大包线速与抖动）
        if run_udp_matrix and not (cancel_event and cancel_event.is_set()):
            pkt_sizes = [64, 512, 1470]
            udp_dur = max(2, min(5, duration_s // 2))
            for idx_u, psize in enumerate(pkt_sizes):
                if cancel_event and cancel_event.is_set():
                    break
                if progress_cb:
                    progress_cb("执行 UDP {}B 大小包协议压测...".format(psize), 65 + idx_u * 10)
                # 小包限制适当目标带宽避免 CPU 软中断完全打死导致超时
                target_bw = min(udp_bw_mbps, 80 if psize == 64 else (300 if psize == 512 else udp_bw_mbps))
                u_args = ["-c", server_ip, "-p", str(port), "-u", "-l", str(psize), "-b", "{}M".format(target_bw), "-t", str(udp_dur)]
                if bind_ip:
                    u_args.extend(["-B", bind_ip])
                ok_u, u_data, u_err = _run_iperf3_json(u_args, udp_dur + 12, cancel_event)
                if ok_u:
                    usum = (u_data.get("end") or {}).get("sum") or {}
                    u_mbps = round(float(usum.get("bits_per_second", 0.0)) / 1e6, 2)
                    u_jitter = round(float(usum.get("jitter_ms", 0.0)), 3)
                    u_loss = round(float(usum.get("lost_percent", 0.0)), 3)
                    u_pkts = int(usum.get("packets", 0))
                    u_pps = round(u_pkts / float(max(0.1, float(usum.get("seconds", udp_dur)))), 0)
                    if u_pps > udp_max_pps:
                        udp_max_pps = u_pps
                    if u_loss > udp_worst_loss:
                        udp_worst_loss = u_loss
                    if u_jitter > udp_worst_jitter:
                        udp_worst_jitter = u_jitter
                    rows.append([
                        "UDP {}B 包".format(psize),
                        "目标 {}M × {}s".format(target_bw, udp_dur),
                        "{:.1f} Mbps ({:.0f} pps)".format(u_mbps, u_pps),
                        "-",
                        "{:.3f} ms".format(u_jitter),
                        "{:.2f}%".format(u_loss),
                        "PASS" if u_loss <= 1.0 else "WARN",
                    ])
                    LOG_BUS.log("ethernet", "UDP {}B: {:.1f}Mbps ({:.0f}pps), 抖动={:.3f}ms, 丢包={:.2f}%".format(
                        psize, u_mbps, u_pps, u_jitter, u_loss
                    ), "PASS" if u_loss <= 1.0 else "WARN")
                else:
                    rows.append(["UDP {}B 包".format(psize), "-", "-", u_err, "-", "-", "FAIL"])

        if primary_if:
            nic_err_after = read_nic_hw_errors(primary_if)
            nic_err_delta = diff_nic_errors(nic_err_before, nic_err_after)
    finally:
        if local_srv_proc is not None:
            try:
                local_srv_proc.terminate()
                local_srv_proc.wait(timeout=2)
            except Exception:
                try:
                    local_srv_proc.kill()
                except Exception:
                    pass
        if ns_name:
            run_cmd("ip netns exec {} ip link set {} netns 1 2>/dev/null || true".format(ns_name, peer_iface), timeout=4)
            run_cmd("ip netns del {} 2>/dev/null || true".format(ns_name), timeout=4)

    crc_inc = nic_err_delta.get("rx_crc_errors", 0)
    missed_inc = nic_err_delta.get("rx_missed", 0) + nic_err_delta.get("rx_dropped", 0)
    if crc_inc > 0:
        diagnostics.append("严重告警：压测期间网卡底层新增 {} 个 RX CRC/FCS 错包！说明网口变压器、PHY、PCB 差分走线或网线存在物理信号完整性隐患。".format(crc_inc))
    if missed_inc > 0:
        diagnostics.append("网卡新增 {} 个 RX Missed/Dropped 丢包，建议用 ethtool -G 增大 RX Ring Buffer 或绑定多核中断。".format(missed_inc))
    if tcp_retrans > 20:
        diagnostics.append("TCP 压测期间发生 {} 次重传，请检查对端交换机流控或链路误码。".format(tcp_retrans))
    if not diagnostics:
        diagnostics.append("以太网压测全程 0 CRC 错包、0 硬件丢包，链路协议层健康。".format())

    passed = (tcp_tx_mbps > 0 and crc_inc == 0 and udp_worst_loss <= 5.0)
    grade = "A" if (passed and tcp_retrans < 10 and udp_worst_loss <= 0.5) else ("B" if passed else "FAIL")

    return {
        "module": "ethernet",
        "title": "Ethernet (1G/2.5G/10G) 协议性能测试",
        "passed": passed,
        "grade": grade,
        "summary": "TCP TX {:.1f} / RX {:.1f} Mbps (重传 {}) | UDP峰值 {:.0f}pps (丢包{:.2f}%) | CRC增={}".format(
            tcp_tx_mbps, tcp_rx_mbps, tcp_retrans, udp_max_pps, udp_worst_loss, crc_inc
        ),
        "duration_s": round(time.time() - t0, 2),
        "started_at": started_at,
        "finished_at": ts_now(),
        "kpis": [
            {"key": "eth_tcp_tx_mbps", "label": "TCP 发送吞吐", "value": tcp_tx_mbps, "unit": "Mbps", "higher_is_better": True},
            {"key": "eth_tcp_rx_mbps", "label": "TCP 接收吞吐", "value": tcp_rx_mbps, "unit": "Mbps", "higher_is_better": True},
            {"key": "eth_udp_max_pps", "label": "UDP 峰值转发", "value": udp_max_pps, "unit": "pps", "higher_is_better": True},
            {"key": "eth_rtt_p99_ms", "label": "P99 网络延迟", "value": lat_summary["p99"], "unit": "ms", "higher_is_better": False},
        ],
        "errors": {
            "rx_crc_errors": crc_inc,
            "rx_missed_drop": missed_inc,
            "tx_errors": nic_err_delta.get("tx_errors", 0),
            "tcp_retransmits": tcp_retrans,
            "udp_loss_pct": udp_worst_loss,
        },
        "latency": lat_summary,
        "series": {
            "title": "Ethernet TCP 秒级吞吐曲线 (TX / RX)",
            "x_label": "秒(s)",
            "y_label": "TX Mbps",
            "y2_label": "RX Mbps",
            "points": series_points,
        },
        "matrix": {
            "columns": ["测试项", "参数配置", "实测吞吐/PPS", "延迟/重传", "抖动 Jitter", "丢包率", "判定"],
            "rows": rows,
        },
        "diagnostics": diagnostics,
    }
