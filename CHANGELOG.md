# 性能测试上位机 (`jetson-protocol-bench`) 变更记录

> 本文件随 `02_性能测试_deb` 独立项目保存，切换至 `02_性能测试_deb` 专属会话或独立 Git 仓库时可直接承接全部改动记录。

## v1.0.2 (2026-12-23)
- **太阳（浅色有光圈）↔ 月亮（暗灰无光圈）小图标主题切换钮**：改为 `32×32` 圆形矢量动效切换图标，浅色为带光圈太阳，点击后光圈消失并切换为暗灰模式与弯月；暗色系同步调优为柔和暗灰色阶（`#131720`/`#1d2330`）。
- 产物：`dist/jetson-protocol-bench_1.0.2_offline_all.deb`。

## v1.0.1 (2026-12-23)

> 注：本版本属于 MSCAPE 全套上位机统一浅/暗双主题同步升级，后续协议压测业务迭代请在 `02_性能测试_deb` 独立会话/仓库中推进。

### 变更明细
1. **默认浅色主题 + 一键浅/暗切换**
   - `web/index.html`：`<head>` 内置防闪烁主题脚本（默认 `light`，持久化至 `localStorage["mscape_theme"]`）；顶栏右侧新增「暗色 / 浅色」切换按钮；清理内联硬编码深色背景。
   - `web/styles.css`：重写为完整浅色默认 + `[data-theme="dark"]` 双主题设计 Token，优化卡片阴影、按钮边框、徽章/等级胶囊与浅色 Logo 自动着色。
   - `web/app.js`：新增 `toggleTheme()`；原生 SVG 折线图与延迟直方图网格、坐标轴、标签全面改为 `var(--chart-grid)` / `var(--chart-axis)` / `var(--chart-label)`，浅暗切换实时生效。
2. **接入 MSCAPE 标准插件清单**
   - `build_deb_on_windows.py`：打包时自动写入 `/etc/mscape-tools.d/jetson-protocol-bench.json`（`web_port: 8688`、`service_name: jetson-protocol-bench.service`）。
   - `VERSION` 升级至 `1.0.1`，产物：`dist/jetson-protocol-bench_1.0.1_offline_all.deb`（旧版 `1.0.0` 已清理）。
