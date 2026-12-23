#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块 (7) 版本信息自动获取 + (8) 已加载的主要设备。"""

import ctypes
import glob
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from .compat import detect_jetson_platform, is_pmic_dummy_thermal, is_valid_thermal, is_virtual_net_iface
from .utils import LOG_BUS, read_text, run_cmd


def _query_cuda_via_libcuda() -> Dict[str, Any]:
    """通过 libcuda.so 直接查询 GPU 名称、SM 数量、计算能力及精确 CUDA 核心数。"""
    result: Dict[str, Any] = {
        "gpu_name": "",
        "sm_count": None,
        "compute_capability": "",
        "cuda_cores": None,
        "driver_version": "",
    }
    cores_per_sm = {
        (5, 3): 128,  # Jetson Nano (Maxwell)
        (6, 2): 128,  # Jetson TX2 (Pascal)
        (7, 2): 64,   # Jetson Xavier (Volta)
        (7, 5): 64,   # Turing
        (8, 0): 64,
        (8, 6): 128,
        (8, 7): 128,  # Jetson Orin (Ampere)
        (8, 9): 128,  # Ada
        (9, 0): 128,  # Hopper
        (10, 0): 128, # Blackwell
        (10, 1): 128, # Jetson Thor (Blackwell)
        (11, 0): 128, # Jetson Thor (Blackwell rev)
        (12, 0): 128,
    }
    lib_candidates = [
        "libcuda.so.1",
        "libcuda.so",
        "/usr/lib/aarch64-linux-gnu/libcuda.so.1",
        "/usr/lib/aarch64-linux-gnu/nvidia/libcuda.so.1",
        "/usr/lib/aarch64-linux-gnu/tegra/libcuda.so.1",
    ]
    lib = None
    for path in lib_candidates:
        try:
            lib = ctypes.CDLL(path)
            break
        except OSError:
            continue
    if lib is None:
        return result

    try:
        if lib.cuInit(0) != 0:
            return result
        count = ctypes.c_int(0)
        if lib.cuDeviceGetCount(ctypes.byref(count)) != 0 or count.value <= 0:
            return result
        dev = ctypes.c_int(0)
        if lib.cuDeviceGet(ctypes.byref(dev), 0) != 0:
            return result

        name_buf = ctypes.create_string_buffer(256)
        if lib.cuDeviceGetName(name_buf, 256, dev) == 0:
            result["gpu_name"] = name_buf.value.decode("utf-8", errors="replace").strip()

        # CU_DEVICE_ATTRIBUTE_MULTIPROCESSOR_COUNT = 16
        # CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MAJOR = 75
        # CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MINOR = 76
        sm = ctypes.c_int(0)
        major = ctypes.c_int(0)
        minor = ctypes.c_int(0)
        if lib.cuDeviceGetAttribute(ctypes.byref(sm), 16, dev) == 0:
            result["sm_count"] = sm.value
        if lib.cuDeviceGetAttribute(ctypes.byref(major), 75, dev) == 0 and \
           lib.cuDeviceGetAttribute(ctypes.byref(minor), 76, dev) == 0:
            result["compute_capability"] = f"{major.value}.{minor.value}"
            if sm.value > 0:
                cpsm = cores_per_sm.get((major.value, minor.value), 128)
                result["cuda_cores"] = sm.value * cpsm
    except Exception:
        pass
    return result


def _query_gpu_freq() -> Dict[str, Any]:
    """兼容 Jetson Orin/Xavier/Nano 与 AGX Thor 的 GPU 频率/温度查询。"""
    cur_mhz = None
    max_mhz = None
    min_mhz = None
    source = ""

    patterns = [
        "/sys/class/devfreq/*gpu*",
        "/sys/devices/platform/gpu.0/devfreq/*",
        "/sys/devices/gpu.0/devfreq/*",
        "/sys/devices/platform/17000000.gpu/devfreq/*",
        "/sys/devices/platform/17000000.ga10b/devfreq/*",
    ]
    dirs: List[str] = []
    for p in patterns:
        dirs.extend(sorted(glob.glob(p)))

    for d in dirs:
        cur_p = os.path.join(d, "cur_freq")
        max_p = os.path.join(d, "max_freq")
        min_p = os.path.join(d, "min_freq")
        if os.path.isfile(cur_p):
            try:
                cur_hz = int(read_text(cur_p, "0"))
                max_hz = int(read_text(max_p, "0")) if os.path.isfile(max_p) else 0
                min_hz = int(read_text(min_p, "0")) if os.path.isfile(min_p) else 0
                if max_hz > 0 or cur_hz > 0:
                    cur_mhz = round(cur_hz / 1_000_000, 1)
                    max_mhz = round(max_hz / 1_000_000, 1) if max_hz else None
                    min_mhz = round(min_hz / 1_000_000, 1) if min_hz else None
                    source = os.path.basename(d)
                    if cur_hz > 0:
                        break
            except ValueError:
                continue

    # 补充 nvidia-smi 查询温度/利用率/驱动版本
    smi_info: Dict[str, Any] = {}
    smi = run_cmd(
        "nvidia-smi --query-gpu=name,driver_version,temperature.gpu,utilization.gpu,clocks.gr,clocks.max.gr,power.draw "
        "--format=csv,noheader,nounits",
        timeout=5,
    )
    if smi.returncode == 0 and smi.stdout.strip():
        parts = [p.strip() for p in smi.stdout.strip().splitlines()[0].split(",")]
        if len(parts) >= 4:
            smi_info["name"] = parts[0]
            smi_info["driver_version"] = parts[1]
            smi_info["temp_c"] = parts[2]
            smi_info["util_pct"] = parts[3]
        if len(parts) >= 6:
            if parts[4].replace(".", "", 1).isdigit():
                cur_mhz = float(parts[4])
            if parts[5].replace(".", "", 1).isdigit():
                max_mhz = float(parts[5])
        if len(parts) >= 7:
            smi_info["power_w"] = parts[6]

    # 温度兜底（thermal_zone，过滤 -256°C/0°C 等无效占位值）
    if not smi_info.get("temp_c") or smi_info.get("temp_c") in ("N/A", "[N/A]"):
        for tz in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
            t_type = read_text(os.path.join(tz, "type")).lower()
            if "gpu" in t_type:
                raw = read_text(os.path.join(tz, "temp"))
                if raw.lstrip("-").isdigit():
                    val = int(raw) / 1000.0
                    if is_valid_thermal(t_type, val):
                        smi_info["temp_c"] = "{:.1f}".format(val)
                        break

    return {
        "cur_mhz": cur_mhz,
        "max_mhz": max_mhz,
        "min_mhz": min_mhz,
        "source": source,
        **smi_info,
    }


def _parse_jetpack_version(l4t_str: str) -> str:
    """从 L4T 版本或 dpkg nvidia-jetpack 推断 JetPack 版本。"""
    dp = run_cmd("dpkg-query -W -f='${Version}' nvidia-jetpack 2>/dev/null", timeout=5)
    if dp.returncode == 0 and dp.stdout.strip():
        return dp.stdout.strip()
    m = re.search(r"R(\d+).*REVISION:\s*([0-9.]+)", l4t_str)
    if m:
        r_maj, rev = int(m.group(1)), m.group(2)
        mapping = {
            32: "JetPack 4.x",
            35: "JetPack 5.x",
            36: "JetPack 6.x",
            38: "JetPack 7.x",
            39: "JetPack 7.x (Thor)",
        }
        return f"{mapping.get(r_maj, f'L4T R{r_maj}')} (L4T R{r_maj}.{rev})"
    return "未知"


def get_system_version_info() -> Dict[str, Any]:
    """(7) 自动获取 Jetson 版本、Ubuntu 版本、CPU 核心、CUDA 核心、GPU 频率等（兼容 Nano/TX2/Xavier/Orin/Thor）。"""
    plat = detect_jetson_platform()
    model = plat["board_model"]
    if not model or model == "Linux Host":
        model = run_cmd("uname -m", timeout=3).stdout.strip() or "Linux Host"

    l4t_raw = read_text("/etc/nv_tegra_release")
    l4t_line = plat["l4t_raw"] or (l4t_raw.splitlines()[0].lstrip("#").strip() if l4t_raw else "非 L4T / 未检测到")
    jetpack = _parse_jetpack_version(l4t_raw)
    if jetpack == "未知" and plat["jetpack_gen"]:
        jetpack = "{} ({})".format(plat["jetpack_gen"], plat["l4t_version"]) if plat["l4t_version"] else plat["jetpack_gen"]

    os_release = read_text("/etc/os-release")
    ubuntu_ver = ""
    for ln in os_release.splitlines():
        if ln.startswith("PRETTY_NAME="):
            ubuntu_ver = ln.split("=", 1)[1].strip().strip('"')
            break
    kernel = run_cmd("uname -r", timeout=3).stdout.strip()
    arch = run_cmd("uname -m", timeout=3).stdout.strip()

    # CPU 信息（兼容 scaling_cur_freq 与 cpuinfo_cur_freq 双路径）
    cpu_cores = os.cpu_count() or 0
    cpu_model = ""
    cpu_freqs_mhz: List[float] = []
    lscpu = run_cmd("lscpu", timeout=5).stdout
    for ln in lscpu.splitlines():
        if "Model name:" in ln:
            cpu_model = ln.split(":", 1)[1].strip()
            break
    for cpu_dir in sorted(glob.glob("/sys/devices/system/cpu/cpu[0-9]*")):
        v = read_text(os.path.join(cpu_dir, "cpufreq", "scaling_cur_freq"))
        if not v.isdigit():
            v = read_text(os.path.join(cpu_dir, "cpufreq", "cpuinfo_cur_freq"))
        if v.isdigit():
            cpu_freqs_mhz.append(round(int(v) / 1000.0, 1))

    # 内存信息
    mem_total_gb = None
    mem_used_gb = None
    meminfo = read_text("/proc/meminfo")
    mt = re.search(r"MemTotal:\s+(\d+)\s+kB", meminfo)
    ma = re.search(r"MemAvailable:\s+(\d+)\s+kB", meminfo)
    if mt:
        total_kb = int(mt.group(1))
        avail_kb = int(ma.group(1)) if ma else 0
        mem_total_gb = round(total_kb / 1024 / 1024, 2)
        mem_used_gb = round((total_kb - avail_kb) / 1024 / 1024, 2)

    # CUDA & GPU
    nvcc_out = run_cmd("/usr/local/cuda/bin/nvcc --version 2>/dev/null || nvcc --version 2>/dev/null", timeout=5).stdout
    cuda_ver = ""
    m_cuda = re.search(r"release\s+([0-9.]+)", nvcc_out)
    if m_cuda:
        cuda_ver = m_cuda.group(1)
    else:
        cuda_dirs = sorted(glob.glob("/usr/local/cuda-*"))
        if cuda_dirs:
            cuda_ver = os.path.basename(cuda_dirs[-1]).replace("cuda-", "")

    cuda_hw = _query_cuda_via_libcuda()
    gpu_freq = _query_gpu_freq()

    # 温度汇总（过滤 -256°C/0°C 并标记 PMIC-Die 固定门限值）
    thermals: List[Dict[str, Any]] = []
    for tz in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
        t_type = read_text(os.path.join(tz, "type"))
        t_raw = read_text(os.path.join(tz, "temp"))
        if t_type and t_raw.lstrip("-").isdigit():
            val = round(int(t_raw) / 1000.0, 1)
            if is_valid_thermal(t_type, val):
                thermals.append({
                    "zone": t_type,
                    "temp_c": val,
                    "pmic_dummy": is_pmic_dummy_thermal(t_type, val),
                })

    # nvpmodel 功耗模式
    nvp = run_cmd("nvpmodel -q 2>/dev/null", timeout=5).stdout.strip()
    power_mode = ""
    for ln in nvp.splitlines():
        if "NV Power Mode:" in ln:
            power_mode = ln.split(":", 1)[1].strip()
            break

    return {
        "jetson_model": model,
        "soc_name": plat["soc_name"],
        "module_hint": plat["module_hint"] or plat["family_hint"],
        "carrier": plat["carrier"],
        "tnspec": plat["tnspec"],
        "is_jetson": plat["is_jetson"],
        "is_thor": plat["is_thor"],
        "is_orin": plat["is_orin"],
        "jetpack_version": jetpack,
        "l4t_release": l4t_line,
        "ubuntu_version": ubuntu_ver,
        "kernel_version": kernel,
        "arch": arch,
        "power_mode": power_mode or "默认",
        "cpu": {
            "model": cpu_model or arch,
            "cores": cpu_cores,
            "cur_freqs_mhz": cpu_freqs_mhz,
            "avg_freq_mhz": round(sum(cpu_freqs_mhz) / len(cpu_freqs_mhz), 1) if cpu_freqs_mhz else None,
        },
        "memory": {
            "total_gb": mem_total_gb,
            "used_gb": mem_used_gb,
        },
        "cuda": {
            "version": cuda_ver or "未检测到",
            "gpu_name": cuda_hw.get("gpu_name") or gpu_freq.get("name") or "Jetson Integrated GPU",
            "sm_count": cuda_hw.get("sm_count"),
            "compute_capability": cuda_hw.get("compute_capability"),
            "cuda_cores": cuda_hw.get("cuda_cores"),
            "driver_version": gpu_freq.get("driver_version", ""),
        },
        "gpu_freq": gpu_freq,
        "thermals": thermals[:10],
    }


def _parse_lspci() -> List[Dict[str, str]]:
    """解析 lspci -nnk，提取 PCIe 设备型号与绑定的内核驱动。"""
    out = run_cmd("lspci -nnk", timeout=8).stdout
    devices: List[Dict[str, str]] = []
    cur: Optional[Dict[str, str]] = None
    for line in out.splitlines():
        if not line.startswith(("\t", " ")):
            if cur:
                devices.append(cur)
            m = re.match(r"^([0-9a-fA-F:.]+)\s+([^:]+):\s+(.*)$", line)
            if m:
                cur = {
                    "slot": m.group(1),
                    "class": m.group(2).strip(),
                    "name": m.group(3).strip(),
                    "driver": "",
                }
            else:
                cur = None
        elif cur:
            if "Kernel driver in use:" in line:
                cur["driver"] = line.split(":", 1)[1].strip()
    if cur:
        devices.append(cur)
    return devices


def get_loaded_devices(profile: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """(8) 已加载的主要设备：以太网卡、WiFi、蓝牙、挂载磁盘/NVMe、5G 模块、PCIe 驱动硬件。"""
    pci_devs = _parse_lspci()
    pci_by_slot = {d["slot"]: d for d in pci_devs}

    # 1. 以太网卡与 WiFi 网卡
    ethernets: List[Dict[str, Any]] = []
    wifis: List[Dict[str, Any]] = []
    net_dir = "/sys/class/net"
    if os.path.isdir(net_dir):
        for iface in sorted(os.listdir(net_dir)):
            if is_virtual_net_iface(iface):
                continue
            dev_link = os.path.join(net_dir, iface, "device")
            is_wifi = os.path.isdir(os.path.join(net_dir, iface, "wireless")) or iface.startswith(("wlan", "wlp"))
            if not is_wifi and not os.path.exists(dev_link):
                continue

            # 排除 USB 5G 虚拟网卡在有线列表里重复标注，单独标出
            driver = ""
            bus_info = ""
            et_i = run_cmd(f"ethtool -i {iface} 2>/dev/null", timeout=3).stdout
            for ln in et_i.splitlines():
                if ln.startswith("driver:"):
                    driver = ln.split(":", 1)[1].strip()
                elif ln.startswith("bus-info:"):
                    bus_info = ln.split(":", 1)[1].strip()

            mac = read_text(os.path.join(net_dir, iface, "address"))
            operstate = read_text(os.path.join(net_dir, iface, "operstate"))
            carrier = read_text(os.path.join(net_dir, iface, "carrier"), "0")
            speed = read_text(os.path.join(net_dir, iface, "speed"))
            if not speed or speed == "-1":
                et = run_cmd(f"ethtool {iface} 2>/dev/null", timeout=3).stdout
                sm = re.search(r"Speed:\s*(\S+)", et)
                speed = sm.group(1) if sm else "未知"
            elif speed.isdigit():
                speed = f"{speed}Mb/s"

            ip_out = run_cmd(f"ip -4 -br addr show {iface}", timeout=3).stdout
            m_ip = re.search(r"(\d+\.\d+\.\d+\.\d+/\d+)", ip_out)
            ip_addr = m_ip.group(1) if m_ip else ""

            hw_model = ""
            if bus_info and bus_info in pci_by_slot:
                hw_model = pci_by_slot[bus_info]["name"]
            elif not hw_model and driver:
                hw_model = f"驱动: {driver}"

            item = {
                "iface": iface,
                "model": hw_model or "板载/网络设备",
                "driver": driver or "未知",
                "bus_info": bus_info,
                "mac": mac,
                "link": carrier == "1" or operstate == "up",
                "operstate": operstate,
                "speed": speed,
                "ip": ip_addr,
            }
            if is_wifi:
                wifis.append(item)
            elif iface.startswith(("eth", "mgbe", "enp", "eno", "ens")):
                ethernets.append(item)

    # 2. 蓝牙模块
    bluetooth: List[Dict[str, Any]] = []
    bt_dir = "/sys/class/bluetooth"
    if os.path.isdir(bt_dir):
        for hci in sorted(os.listdir(bt_dir)):
            if not hci.startswith("hci"):
                continue
            addr = ""
            hc_out = run_cmd(f"hciconfig {hci} 2>/dev/null", timeout=3).stdout
            m_addr = re.search(r"BD Address:\s*([0-9A-Fa-f:]+)", hc_out)
            if m_addr:
                addr = m_addr.group(1)
            bluetooth.append({
                "device": hci,
                "address": addr or "已加载",
                "state": "UP" if "UP RUNNING" in hc_out else "LOADED",
            })
    lsusb_t = run_cmd("lsusb -t", timeout=5).stdout
    if not bluetooth and "Driver=btusb" in lsusb_t:
        bluetooth.append({"device": "btusb", "address": "USB 蓝牙驱动已加载", "state": "LOADED"})

    # 3. 磁盘与 NVMe
    disks: List[Dict[str, Any]] = []
    lsblk = run_cmd("lsblk -P -b -o NAME,TYPE,SIZE,TRAN,MODEL,MOUNTPOINT,FSTYPE", timeout=5).stdout
    # 收集挂载点
    mounts_by_disk: Dict[str, List[str]] = {}
    parsed_blk = []
    for ln in lsblk.splitlines():
        kv = dict(re.findall(r'(\w+)="([^"]*)"', ln))
        if kv:
            parsed_blk.append(kv)
    for kv in parsed_blk:
        if kv.get("TYPE") == "part" and kv.get("MOUNTPOINT"):
            # 找到所属磁盘前缀
            pname = kv["NAME"]
            for dkv in parsed_blk:
                if dkv.get("TYPE") == "disk" and pname.startswith(dkv["NAME"]):
                    mounts_by_disk.setdefault(dkv["NAME"], []).append(kv["MOUNTPOINT"])
                    break
    for kv in parsed_blk:
        if kv.get("TYPE") != "disk":
            continue
        name = kv.get("NAME", "")
        if name.startswith(("loop", "ram", "zram")):
            continue
        size_b = int(kv.get("SIZE") or 0)
        size_gb = round(size_b / (1024 ** 3), 1)
        mps = mounts_by_disk.get(name, [])
        if kv.get("MOUNTPOINT"):
            mps.insert(0, kv["MOUNTPOINT"])
        disks.append({
            "name": f"/dev/{name}",
            "tran": kv.get("TRAN") or ("nvme" if "nvme" in name else "block"),
            "model": kv.get("MODEL") or "未知型号",
            "size_gb": size_gb,
            "mountpoints": mps,
            "is_nvme": "nvme" in name or kv.get("TRAN") == "nvme",
        })

    # 4. 5G 模块检测
    modems_5g: List[Dict[str, Any]] = []
    keyword = (profile or {}).get("peripherals", {}).get("modem_5g_keyword", "RM500U-CNV")
    lsusb_out = run_cmd("lsusb", timeout=5).stdout
    modem_keywords = [k for k in [keyword, "Quectel", "RM500", "FM650", "SIMCom", "Fibocom", "Huawei"] if k]
    for ln in lsusb_out.splitlines():
        if any(k.lower() in ln.lower() for k in modem_keywords):
            # 排除纯蓝牙接口（如 2c7c:0130 若无型号说明且已作为蓝牙，保留标明）
            if "RM500" in ln or "FM650" in ln or "5G" in ln or (keyword and keyword.lower() in ln.lower()) or "Modem" in ln:
                # 查找关联串口
                by_id = sorted(glob.glob("/dev/serial/by-id/*"))
                ports = [os.path.realpath(p) for p in by_id if any(k.lower() in p.lower() for k in [keyword, "quectel", "rm500", "fibocom"] if k)]
                modems_5g.append({
                    "usb_desc": ln.strip(),
                    "ports": ports,
                    "driver": "cdc_ether / option / qmi_wwan",
                })

    return {
        "ethernets": ethernets,
        "wifis": wifis,
        "bluetooth": bluetooth,
        "disks": disks,
        "modems_5g": modems_5g,
        "pci_devices": pci_devs,
    }


def run_sysinfo_check(profile: Dict[str, Any]) -> Dict[str, Any]:
    LOG_BUS.log("sysinfo", "获取系统版本与硬件规格信息...")
    info = get_system_version_info()
    detail = (
        f"{info['jetson_model']} | {info['ubuntu_version']} | "
        f"CPU {info['cpu']['cores']}核 | CUDA {info['cuda']['version']} "
        f"({info['cuda']['cuda_cores'] or 'N/A'}核) | GPU {info['gpu_freq'].get('cur_mhz') or 'N/A'}MHz"
    )
    LOG_BUS.log("sysinfo", detail, "PASS")
    return {"name": "版本信息检测", "passed": True, "detail": detail, "data": info}


def run_devices_check(profile: Dict[str, Any]) -> Dict[str, Any]:
    LOG_BUS.log("devices", "扫描已加载的主要硬件设备...")
    devs = get_loaded_devices(profile)
    pconf = profile.get("peripherals", {})
    missing = []
    if pconf.get("expect_wifi", True) and not devs["wifis"]:
        missing.append("WiFi 模块")
    if pconf.get("expect_nvme", True) and not any(d["is_nvme"] for d in devs["disks"]):
        missing.append("NVMe 硬盘")
    if pconf.get("expect_5g", False) and not devs["modems_5g"]:
        missing.append(f"5G 模块({pconf.get('modem_5g_keyword', '')})")

    summary = (
        f"网卡:{len(devs['ethernets'])} | WiFi:{len(devs['wifis'])} | "
        f"蓝牙:{len(devs['bluetooth'])} | 磁盘:{len(devs['disks'])} | 5G:{len(devs['modems_5g'])}"
    )
    if missing:
        detail = f"缺失: {', '.join(missing)} ({summary})"
        LOG_BUS.log("devices", detail, "FAIL")
        return {"name": "主要设备检测", "passed": False, "detail": detail, "data": devs}
    LOG_BUS.log("devices", f"主要设备检测通过 ({summary})", "PASS")
    return {"name": "主要设备检测", "passed": True, "detail": summary, "data": devs}
