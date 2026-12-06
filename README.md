# NXMCP —— Siemens NX 实时直接接管 & 高精度 CAD MCP

面向 **Siemens NX（已适配 NX 2312）** 的独立跨 AI 工具 MCP 引擎。一次部署，可供 **Antigravity、Codex、Claude Code、Cursor** 等支持 stdio MCP 的客户端共用。

## 为什么做专用 NXMCP（而不是泛化开源底座）
- **实时接管当前打开的 NX 窗口**：通过本机编译的 `.NET Bridge + WinForms Timer + Session.Execute`，在 NX 主 UI 线程执行高精度 `NXOpen` / `NXOpen.UF` Python 代码，**不卡死缩放/旋转操作**；每步自动写入 `UndoMark`，**脚本中途报错自动 `UndoToMark` 回滚**，并暴露 `nx_list_undo_marks` / `nx_undo`（上一步，默认禁跨用户手工标记）/ `nx_redo`（下一步）。
- **防误覆盖与重建硬门禁**：保存前自动快照至 `_nxmcp_backups/` 并写入 `.nxmcp_manifest.json` 指纹；`nx_safe_save(save_work_only=True)` 使用 `SaveComponents.FalseValue` 绝不连带覆盖未备份子零件；`nx_list_backups` / `nx_restore_backup` 支持版本回退；`nx_preflight_rebuild` 强制在整机重建前检查 `IsModified`、手改痕迹并做全目录快照；`nx_exec_python` AST 拦截直调 `.Save` / `.SaveAs` / `.CloseAll` / 删除 `.prt`。
- **硬核工程精度工具**：真实体/面类型与圆弧半径核验（`AskFaceData`）、全局精确包围盒与组件最小间隙/干涉检查（`AskMinimumDist`）、DXF 真圆弧曲线提取、Facet 精细化防多边形显示、实时视口截图自检（`ImageExportBuilder`）。
- **本机官方 XML API 精准检索**：离线 SQLite FTS5 索引 `<UGII_BASE_DIR>\NXBIN\managed\NXOpen*.xml`，换机器或换 NX 版本只需改环境变量即可自动适配新版本文档与编译桥接器。

## 一、克隆后快速安装（3 步）
1. **安装 Python MCP 依赖**：
   ```powershell
   pip install -r requirements.txt
   ```
2. **针对本机 NX 版本编译桥接器（首次或更换 NX 2206 / 2312 / 2406 时）**：
   ```powershell
   powershell -ExecutionPolicy Bypass -File "nx_bridge_host\build_bridge.ps1" -NxBaseDir "你的NX安装路径"
   ```
3. **启动 NX 实时接管（任选一种）**：
   - **方式 A（推荐，随 NX 启动自动就绪）**：运行 `nx_bridge_host\launch_nx_with_mcp.bat`
   - **方式 B（在您已经打开的 NX 窗口中临时开启）**：在 NX 窗口按 `Alt + F8`，选择并运行 `nx_bridge_host\start_nxmcp_bridge.py`（或配置 `NXMCP_DIR` 后运行 `start_nxmcp_bridge.cs`）

## 二、多 AI 客户端接入
请参考 [clients/mcp_configs.json](clients/mcp_configs.json)，将占位符替换为您的 `python.exe` 与本仓库绝对路径后，写入 Antigravity（`~/.gemini/config/mcp_config.json`）、Codex（`~/.codex/config.toml`）、Claude Code 或 Cursor 配置即可。
