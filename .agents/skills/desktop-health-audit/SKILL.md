---
name: desktop-health-audit
description: >-
  Run a strictly read-only periodic repository health and architecture audit for
  ubuntu-gnome-desktop (deployment/registry coherence, GNOME Shell 50 GJS/St CSS
  lifecycle & compatibility, GTK4/GSK Wayland daemon & deprecations, and
  maintainability / PITFALLS graduation). Use when the user asks for a repo-wide
  audit, health check, or architecture review. Do not use for single-diff or PR
  pre-delivery review (use independent-review instead).
---

# Ubuntu GNOME Desktop Health Audit (`ubuntu-gnome-desktop`)

以独立、严格只读的审查视角全面评估当前仓库健康度，并输出可落地的分级报告。

> **Hard Read-Only Execution Contract（强制只读契约）**：
> - 严禁修改、新建、删除或格式化仓库内任何文件；严禁修改真实 `$HOME` 或实时 `dconf`。
> - 严禁调用 `desktopctl apply` / `capture` / `bootstrap` / `rollback`，严禁触发热重载、`systemctl --user restart` 或重启任何守护进程。
> - 调用 Python 时必须始终附加 `PYTHONDONTWRITEBYTECODE=1 python3 -B`，避免在仓库中产生 `__pycache__` 或 `.pyc`。
> - 严格区分 `PASS` / `FAIL` / `DRIFT` / `NOT_RUN` / `UNAVAILABLE`：**绝不可把未运行的检查标记或推断为 `PASS`**。
> - 完成报告后立即停止，等待用户确认后再决定是否实施整改。

## 1. 上下文与证据采集

1. 先读取以下仓库记忆与文档基线（以当前文件内容为准，不依赖过期假设）：
   - [`AGENTS.md`](../../../AGENTS.md)
   - [`.agents/wiki/PITFALLS.md`](../../wiki/PITFALLS.md)
   - [`README.md`](../../../README.md)
2. 运行只读确定性采集脚本（单次输出完整脱敏 JSON，脚本不会向仓库写入任何文件）：
   ```bash
   PYTHONDONTWRITEBYTECODE=1 python3 -B \
     .agents/skills/desktop-health-audit/scripts/collect_audit_metrics.py \
     --run-tests --run-live-status --with-journal
   ```
   可选参数：
   - `--since <git-ref>`：指定增量聚焦起点（`<since>..HEAD`）；未传入时默认回顾最近 `10` 次提交。
   - `--recent-commits <N>`：自定义无 `--since` 时的近期提交窗口大小（默认 `10`）。
   - **无桌面 / Headless / 容器环境**：省略 `--run-live-status` 与/或 `--with-journal`，对应检查项将显式报告 `NOT_RUN`，避免在缺少会话总线或用户日志时误报失败。
3. 代码深入导航规则：
   - 已索引的 `.py` / `.js` 模块（`scripts/lib/smart_shot/*.py`、`extensions/**/*.js`、`tests/*.py`）优先使用 `codegraph_explore` 追踪调用链与所有权；
   - **`.codegraph/` 不索引无扩展名可执行脚本**：审查 `bin/desktopctl`、`scripts/bin/smart-shot`、`scripts/bin/wechat-smart-launch` 时必须直接使用 `read_file` 核实源码，切勿将其当成索引盲区遗漏。

## 2. 验证归属边界与四项审查维度

**验证归属原则（Ownership Rule）**：
- 基于仓库静态输入即可稳定判定的确定性不变量 -> 毕业沉淀进 `tests/`（`unittest`）；
- 宿主机 `$HOME`、实时 `dconf` 与运行态漂移监测 -> 归属 `desktopctl status` / `desktopctl diff`；
- 跨层契约语义、扩展生命周期、运行时兼容性与文档同步判断 -> 归属本只读健康审计。

### 维度一 (D1)：跨层部署契约与文档一致性
- **注册表与部署根目录闭环**：核对 `bin/desktopctl` 权威清单（`TRACKED_FILES`、`TRACKED_DIRS`、`LOCAL_EXTENSIONS`、`KIMPANEL_OVERLAY_FILES`、`ALLOWED_EXTENSION_DCONF_PREFIXES`）与 `configs/`、`scripts/`、`extensions/`、`themes/`、`dconf/`、`assets/` 实际文件，确认零未映射孤儿文件与零缺失源文件。
- **元数据与模板对齐**：交叉核对 `manifest/components.json`、`dconf/gnome-desktop.dconf.in`、`configs/monitors/monitors.xml.example` 占位符及 `AnyaCursor.tar.xz.sha256`，确认零硬编码个人主目录路径、零禁止入库的词库/商业字体/`.bak` 文件。
- **入口引用与文档同步**：核查 `configs/systemd/user/*.service` 的 `ExecStart`、`configs/applications/*` 的 `Exec`/`TryExec` 与 `scripts/bin/*` 对应关系；检查 `README.md` 与 `AGENTS.md` 是否完整覆盖所有本地扩展 UUID、可执行脚本与核心目录。

### 维度二 (D2)：GNOME Shell 50（GJS / St CSS）生命周期与运行时兼容性
- **生命周期与资源所有权**：审查 `extensions/local/*` 与 `extensions/overlays/kimpanel@kde.org/*` 的 `enable()` / `disable()` 对称清理：信号连接（`connect` / `connectObject` / `disconnect`）、定时器与 Later（`timeout_add` / `idle_add` / `Source.remove`）、`Main.wm` 等 monkey-patch 还原、Actor/overlay 销毁、锁屏（`screenShield`）与 `monitors-changed` 取消路径。
- **反机械计数原则**：脚本输出的 `landmarks` 行号**仅作导航路标**，注册次数与销毁次数相等**绝不证明无内存或信号泄漏**；必须按语义逐项核实对象所有权、重入与异常分支。
- **GNOME Shell 50 专项契约**：
  - `metadata.json` `shell-version` 与 `glib-compile-schemas --strict --dry-run`；
  - 调用 `Blur my Shell` 前必须校验 `global.blur_my_shell?._popup?.enabled`，且 Ubuntu 下 `dconf` 固定 `style-popup=1` / `style-dash-to-dock=1`；
  - Overview 快捷键通过 `Main.activateWindow` 激活窗口；空岛可见性检查 `St.Bin` 内层子组件；Kimpanel 同时维护 `panel.js` Pango 前景色与 `stylesheet.css`。
- **St CSS 语法与双主题区分**：禁止多值逗号分隔 `box-shadow`（防日志刷屏 `Ignoring excess values in shadow`）、避免在 User Theme 中用 `!important` 与扩展样式冲突；**区分浅色主题（`Marble-Capsule-Glass-light`）与深色主题（`Marble-Capsule-Glass-dark` + `themes/custom-overrides.css`）**——两者均须满足 St CSS 语法兼容要求，但切勿把深色专属覆写误报为浅色主题缺失。结合过滤后的用户日志核查 `St-WARNING` 与 `JS ERROR`。

### 维度三 (D3)：GTK4 / GSK 常驻守护进程与 Wayland 集成
- **PyGObject / GSK 稳定性红线**：审查 `scripts/bin/smart-shot`、`scripts/lib/smart_shot/*.py`、`scripts/bin/wechat-smart-launch`：
  - 严禁对 `Gsk.RoundedRect` 等 plain struct 链式调用 `.init*()`（防堆 UAF）；
  - 严禁零外部依赖脚本调用 `append_cairo`、`PangoCairo` 或 `append_scaled_texture`；
  - 保持 `GSK_RENDERER=opengl`、`GSK_DEBUG=full-redraw`、透明根窗口（防 KMS Direct Scanout 黑帧）与 `PassthroughFixed.do_contains` 命中契约，以及私有 Unix Socket / tmpfs `0600` 防穿越校验。
- **弃用告警精准归因**：严格区分 `project_owned_deprecations`（项目自身代码调用点，如 `Gtk.Widget.get_style_context`、`Gtk.Snapshot.render_background`）与 `external_gi_deprecations`（系统 `/usr/lib/...` 上游 `gi` 传递告警），不得将发行版上游噪声误报为项目 P1 缺陷。
- **Wayland 生态与服务健康**：核查 `configs/environment.d/` 编号排序（`999-dev-path.conf` 排在系统 `99-` 之后）、禁止硬编码 `XCURSOR_SIZE`、`DBUS_SESSION_BUS_ADDRESS` 兜底与 `smart-shot.service` 当次启动日志。
- **纯视觉观感、动画流畅度或需真机交互验证的体验项**一律归入「待人工确认项」，不混入 P0/P1。

### 维度四 (D4)：模块可维护性、`.codegraph` 盲区与 `PITFALLS.md` 毕业评估
- **分类体量与职责凝聚度**：审阅脚本的 `files_by_category` 与 `largest_python_symbols`（`>= 80` 行），评估核心编排或渲染模块的职责边界；**不设机械 500 行报错红线**（区分声明式配置、主题 CSS、测试套件与核心代码）。
- **`.codegraph` 盲区核查**：重点检查无扩展名脚本（`bin/desktopctl`、`scripts/bin/smart-shot`、`scripts/bin/wechat-smart-launch`）的入口职责、耦合度与单元测试覆盖。
- **`PITFALLS.md` 毕业与容量评估**：对照 [`.agents/wiki/PITFALLS.md`](../../wiki/PITFALLS.md) 核查重复 key、与现状冲突的过时条目及总条数——**达到 20 条发出预警、`> 20` 条触发将稳定不变量毕业为 `tests/` 自动化测试或结构门禁并删除对应散文条目，硬上限 30 条**。

## 3. 报告输出契约

报告开头必须给出固定基线与检查矩阵：

```markdown
### 审计基线
- **分支 / HEAD**：`<branch>` @ `<short-sha>`（脏文件：`<N>`）
- **增量窗口**：`<since>..HEAD` 或 `last <N> commits`

### 检查项覆盖与状态
| 检查项 | 状态 | 摘要 |
| --- | --- | --- |
| `bash_syntax` | `PASS` / `FAIL` / `UNAVAILABLE` | ... |
| `gschema_compile` | `PASS` / `FAIL` / `UNAVAILABLE` | ... |
| `unittest` | `PASS` / `FAIL` / `NOT_RUN` | ... |
| `desktopctl_status` | `PASS` / `DRIFT` / `FAIL` / `NOT_RUN` | ... |
| `desktopctl_diff` | `PASS` / `DRIFT` / `FAIL` / `NOT_RUN` | ... |
| `journal` | `PASS` / `FAIL` / `NOT_RUN` / `UNAVAILABLE` | ... |
```

随后按优先级分级列出客观发现（**零可执行发现 / Zero actionable findings 是完全合法的结果**，无实质证据时严禁凑数）：
- **P0（崩溃 / 安全 / 隐私 / 数据与部署阻断）**：UAF/运行时崩溃、路径或隐私泄漏、不可逆配置损坏、核心服务或扩展无法加载。
- **P1（确定性缺陷 / 契约漂移 / 显著结构债）**：部署注册表与文档/清单失步、确定的信号/定时器泄漏、项目自身 API 弃用风险、高风险未测逻辑或 `PITFALLS.md` 超限未毕业。
- **P2（低风险清理与演进建议）**：文档细项补全、模块拆分建议、次要测试补强。

每条发现**必须**包含 4 项要素：
1. `file:line` 精确定位；
2. 客观触发路径或命令/日志证据；
3. 最小改动建议；
4. **永久验证归属**：明确标注 `unittest` / `desktopctl` / `doc` / `manual` 之一。

报告末尾必须单独附上：
1. **待人工确认项（Needs Human Confirmation）**：纯视觉观感、真机 Wayland 交互体验、上游发行版 `gi` 弃用跟踪或架构权衡事项。
2. **建议分批整改与测试毕业顺序**：按收益/风险比列出可独立验收的小批次（标明哪些条目应毕业为 `tests/` 自动化断言）。输出报告后立即停止，等待用户指令。
