# 性能测试上位机 (jetson-protocol-bench) — 成品发布分支 (`release`)

> 本分支由版本发布工具自动维护，**仅包含最新版可直接使用的安装成品与变更记录（不含开发源码）**，专为测试与使用同事提供极速更新。

## 当前最新版本
- **版本号**：`v1.0.2`
- **更新时间**：2026-12-23 19:21
- **包含成品**：
- `jetson-protocol-bench_1.0.2_offline_all.deb`

## 使用与安装方式
- sudo dpkg -i jetson-protocol-bench_*_offline_all.deb（或在 Windows 统一总控台拖入安装，板端 Web 端口 8688）

## 同事如何只拉取更新的成品（TortoiseGit 操作）
1. **首次获取**：右键空白处 → `Git Clone...` → 填入本仓库地址 → 勾选 **Branch** 填写 `release`（可勾选 Depth=1 浅克隆）→ 确定。
2. **日常更新**：在文件夹上右键 → `TortoiseGit` → `Pull...` → 确定，文件夹内会自动更新为最新版安装包。
3. **未来研发交接**：如需获取全部源码与构建工程，右键 `TortoiseGit` → `Switch/Checkout...` 切换至 `main` 分支即可。
