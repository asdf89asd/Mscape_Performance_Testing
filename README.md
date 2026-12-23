# Jetson 协议层性能测试台 (`jetson-protocol-bench`)

专为 NVIDIA Jetson 全系主板（Nano / TX2 / Xavier / Orin / AGX Thor，Ubuntu 18.04–24.04，Python 3.6–3.14）打造的**研发 DVT 协议层深度性能测试上位机**。与产线功能版 `jetson-factory-tester`（端口 `8686`）完全独立共存（本服务端口 `8688`），并 **100% 互通同一套型号 `.json` 配置文件**。

## 涵盖的 10 大协议与性能压测模块
1. **GPIO 时序与扫频**：10Hz–5kHz 阶梯扫频可靠上限、DO→DI 微秒级延迟抖动（P50/P95/P99/Jitter）、静态毛刺监测、示波器方波发生器模式。
2. **COM 口（RS485 / RS232）**：波特率阶梯扫频（9600–3M）、PRBS-16 + Modbus CRC16 误码率（BER）、Linux `TIOCGICOUNT` 内核硬件帧错/溢出统计、485 半双工最小安全切换间隔（Turnaround Time）。
3. **CAN / CANFD**：10%–95% 总线负载率阶梯压测、SocketCAN `CAN_RAW_ERR_FILTER` 原生协议错误帧与 TEC/REC/Bus-Off 状态机监控、采样点配置与帧延迟分布。
4. **USB 2.0 / 3.2**：协商速率与 UASP/BOT 协议核查、`O_DIRECT` 绕缓存 1MB 顺序与 4K 随机 IOPS、多口并发、`dmesg` 复位/降速捕获。
5. **Ethernet（1G/2.5G/10G）**：TCP 双向全双工与重传、UDP 大小包（64B PPS / 512B / 1470B）丢包与抖动、`ethtool -S` PHY/MAC CRC 错包差值、双网口 Linux `netns` 隔离自环。
6. **SPI**：1M–40MHz 时钟阶梯扫频找 0 误码上限、MOSI↔MISO 逐比特 BER、大包吞吐 vs 16B 小包事务延迟。
7. **I2C**：设备树频率核验、高频只读事务 TPS、微秒耗时分布与 NACK/超时率统计。
8. **5G 模组（RM500U-CNV 等）**：USB3 防降速核查、AT 射频（5G SA/NSA 制式、Band、RSRP/RSRQ/SINR、模组温度）、绑定 5G 网卡的高频延迟抖动与上下行吞吐、可选射频复位重连耗时。
9. **PCIe / NVMe & WiFi**：PCIe `LnkCap` vs `LnkSta` 降宽监测、AER 纠错/不可纠错差值、NVMe 顺序/4K IOPS、WiFi MCS/RSSI/延迟/打流。
10. **多接口并发交叉干扰**：空载单测基线 vs CPU + 内置 GPU CUBLAS + 多接口并发满载对照，自动计算性能劣化率与新增协议错误。

## 安装与使用
- Windows 一键打离线安装包：`python build_deb_on_windows.py`
- 板卡安装：`sudo dpkg -i jetson-protocol-bench_1.0.0_offline_all.deb`
- 桌面双击「Jetson 协议性能测试台」或浏览器访问 `http://<Jetson-IP>:8688`
