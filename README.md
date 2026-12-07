# NXMCP —— Siemens NX 实时直接接管 & 高精度 CAD MCP

面向 **Siemens NX（已适配 NX 2312）** 的独立跨 AI 工具 MCP 引擎。一次部署，可供 **Antigravity、Codex、Claude Code、Cursor** 等支持 stdio MCP 的客户端共用。

## 为什么做专用 NXMCP（而不是泛化开源底座）
- **实时接管当前打开的 NX 窗口**：通过本机编译的 `.NET Bridge + WinForms Timer + Session.Execute`，在 NX 主 UI 线程执行高精度 `NXOpen` / `NXOpen.UF` Python 代码，**不卡死缩放/旋转操作**；每步自动写入 `UndoMark`，**脚本中途报错自动 `UndoToMark` 回滚**；`nx_list_undo_marks` / `nx_undo`（默认禁跨用户手工标记）/ `nx_redo`（带 `DisplayPart/WorkPart` 上下文锚点恢复与界面手工栈冲突失效保护）稳定可靠。
- **防误覆盖与重建硬门禁**：保存前自动快照至 `_nxmcp_backups/` 并写入 `.nxmcp_manifest.json` 指纹；`nx_safe_save` 默认 `SaveComponents.FalseValue` 绝不连带覆盖未备份子零件，遇 `HAND_EDITED_ON_DISK` 外部手改痕迹默认硬阻断；支持 `nx_set_directory_lock`（`.nxmcp_lock.json` 目录保护锁）；`nx_restore_backup` 支持 `BasePart.Reopen` 即时重载刷新；`nx_exec_python` 双重（AST + 运行时 I/O）拦截直调 `.Save/.SaveAs/.CloseAll/.Close`、`os.replace`/`shutil` 与 `%TEMP%` 外 `.prt` 写入。
- **强协议引导、场景分流（Profile）与极致省 Token 架构**：内置 `FastMCP.instructions` 自动路由规则与 Pydantic `Literal` 参数强校验（降低调用拼写错误）；支持 `--profile full | 3d | drafting`（或环境变量 `NXMCP_PROFILE`）按任务域隔离工具列表（`3d` 模式零工程图规则与参数干扰，`drafting` 模式屏蔽重型 3D 造型/曲面工具并按需读取 [skills/nxmcp-drafting/SKILL.md](skills/nxmcp-drafting/SKILL.md) / MCP Resource `nxmcp://playbooks/drafting`）；建模回执默认采用 `verify_level="compact"`，并自动过滤规则解析交界边（平面直角/圆柱孔口）锐边噪音，单步回执最高压缩 **91.4%**，同时在发现开放边界/G0缝隙时自动保留告警采样与 `[HINT]` 自愈提示。
- **大装配漏斗式 L0→L3 分流与特征/图纸读取**：
  - `nx_get_session_state` 默认仅返回 L0 极简摘要与全量脏零件列表，支持表达式检索（`expr_filter`）与 `include_features=True`（**特征树 ↔ 表达式 ↔ 所属体血缘映射**）；
  - `nx_query_assembly`（L1）支持逐层展开 `parent_path`、关键词、空间 `bbox_region` 邻近件筛选与唯一 **`occurrence_path`**（区分同款标准件实例）；
  - `nx_inspect_geometry`（L2）支持部分加载按需拉单件（`LoadThisPartFully()`）、**AABB 数学下界剪枝加速测距**、`include_features=True`；专职 `nx_query_drawings`（仅 `full` / `drafting` 模式）强制 **L0（Sheet/View 目录）→ L1（按页/视图/关键词精准过滤）** 漏斗读图，拒绝一次性倒出数百条尺寸；
  - `nx_drafting_ops`（仅 `full` / `drafting` 模式）在 1 个 `UndoMark` 内原子完成 **建标准图纸页 + 自动算比例排布三视图/剖视图/轴测图 + 基础外形尺寸标注 + 技术要求注释 + 视图防碰撞/防越界诊断**；
  - `nx_capture_view` 支持 `isolate_components` 局部孤立显隐截图并自动还原。
- **高密度“语义级复合工程积木”（`nx_building_blocks.py` + `nx_surface_tools.py` + `nx_drafting_tools.py`，支持 `3d`/`drafting`/`full` 分流）**：
  - 全系列造型积木支持 **`body_name` 命名打标** 与 `target_body="last_created" | <body_name>` 寻址，彻底摆脱多步建模下标漂移；
  - `nx_batch_ops`（单轮调用顺序执行造体/阵孔/倒角/抽壳等多步工艺，整体包裹在 1 个 `UndoMark` 内支持中途报错自动全撤回）；
  - `nx_create_primitive`（方块/圆柱/一步空心圆管 `tube`/圆锥/防崩溃 UF 旋转，带避共面融合与即时尺寸返回）；
  - `nx_extrude_profile`（直插精确 `LINE/ARC/CIRCLE` 与 DXF 曲线轮廓拉伸，支持 `through_all` 自动算贯穿切槽）；
  - `nx_drill_holes`（点列/矩形阵列/圆周 PCD 阵列孔与沉头阶梯孔一键批打）；
  - `nx_modify_features`（无需猜 Tag 的语义选边倒斜/倒圆 `all_top_edges` / `vertical_edges` / `circular_edges` + `edit_expressions` 联动刷新 + 布尔）；
  - `nx_place_or_move_component`（装配加件与绕任意枢轴点旋转调姿，同一次返回直接可选 `check_clearance_with` 验干涉）；
  - `nx_surface_and_shell_op`（自由曲面放样 `through_curves`、扫掠 `swept`、偏置 `offset_surface`、片体缝合转实体 `sew`、加厚 `thicken`，以及语义删面抽壳 `shell`、脱模拔模 `draft`、对称镜像体 `mirror_body`）；
  - `nx_inspect_surface_quality`（L3 深度曲面体检：自由/开放边统计、跨边 G0 间隙与 G1 连续性及法向翻转检测、最小曲率半径防自交预警、自交/尖刺缺陷、拔模倒扣角度扫描、3D 精确体积/表面积/质量/重心）；
  - `nx_export_cad`（支持 `STEP AP203/AP214/AP242` 实体 B-Rep、`Parasolid .x_t`、`STL` 二进制/ASCII，以及 2D 工程图 `PDF` / `DXF` / `DWG` 安全导出，自带锁保护与备份护栏）。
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

## 二、多 AI 客户端接入与多窗口端口
- 请参考 [clients/mcp_configs.json](clients/mcp_configs.json)，将占位符替换为您的 `python.exe` 与本仓库绝对路径后，写入 Antigravity（`~/.gemini/config/mcp_config.json`）、Codex（`~/.codex/config.toml`）、Claude Code 或 Cursor 配置即可。
- **场景分流（可选）**：在启动参数追加 `--profile 3d`（纯三维建模/装配，剥离 2D 参数）或 `--profile drafting`（专职 2D 工程图，屏蔽重型 3D 工具），或设置环境变量 `NXMCP_PROFILE`；三种模式均连接同一个 `18312` NX Bridge 窗口，无需重开 NX。
- 如需同时打开多个 Siemens NX 窗口并分别接管，可为第二实例设置不同端口（如在启动前 `set NXMCP_PORT=18313`，并在对应 MCP 配置的 `env` 中对齐 `NXMCP_PORT`）。
- 建议对正式产品图纸目录调用 `nx_set_directory_lock(target_dir, locked=True)` 上锁，并要求所有 AI 工具严禁绕过 `NXMCP` 在终端直接用 `run_journal.exe` 写 `.prt` 文件。
