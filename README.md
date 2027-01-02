# Ubuntu GNOME Desktop Config

可迁移、可追踪、零外部 Python 依赖的 Ubuntu GNOME（Wayland）桌面视觉与交互配置仓库，配套统一管理工具 [`bin/desktopctl`](bin/desktopctl)。

## 视觉与交互架构

- **三岛液态水晶胶囊（3-Island Prism Liquid Capsules）+ 统一淡白流光底线（`topbar-liquid-crystal@ubuntu-gnome-desktop`）**：通过本地扩展 `topbar-liquid-crystal@ubuntu-gnome-desktop` 将左/中/右三岛（`#panelLeft` / `#panelCenter` / `#panelRight`）接入 `Blur my Shell` Prism Liquid 液态玻璃渲染管线，并以统一淡白流光底线替代嵌套胶囊；当 `Blur my Shell` 暂停或禁用时，`Marble-Capsule-Glass` 主题自动回落为烟熏微透暗色胶囊（`rgba(14, 18, 28, 0.76)` + `1px` 顶部高光棱边），与下方液态玻璃弹窗和谐衔接。
- **Prism Liquid 液态棱镜玻璃管线**：快捷设置面板（Quick Settings）、弹出菜单、通知中心与底部悬浮 Dock 搭配 `Blur my Shell` 定制 Prism Liquid 渲染管线（Snell 凸超椭圆边缘折射、光谱色散、`-45°` 对角镜面高光与弹窗逐像素 `adaptive_brightness` 自适应亮度控制）。
- **1-A 原生窗口架构 + 全局深色模式**：保持 GTK4 / libadwaita 完全原生（严禁写入 `~/.config/gtk-4.0/gtk.css`，避免 GNOME / libadwaita 升级后样式漂移），启用原生 `color-scheme='prefer-dark'`；GTK3 应用配套 `adw-gtk3-dark`，窗口边缘配 `Rounded Window Corners Reborn` 1px 淡冰白玻璃微光描边。
- **图标、光标与字体**：自动生成的抗升级 `Papirus-Dark-Cyan` 冰青色文件夹子主题（继承 `Papirus-Dark`）+ `AnyaCursor`（32px）光标 + Windows 经典字体映射（`Microsoft YaHei UI` / `Segoe UI` / `Consolas`）+ `Symbols Nerd Font Mono` 终端符号回退。
- **终端与顶栏精简**：`Ptyxis` 92% 微透黑曜石蓝 `LiquidCrystal` 配色 + `Starship` 冰蓝胶囊提示符 + `Fastfetch` 硬件概览卡片；顶栏右岛 `Astra Monitor` 仅常驻 CPU（冰青）与内存（柔紫）柔光波形（磁盘与网络保留在下拉菜单）。
- **Vivid 动态壁纸引擎（`vivid-consumer-gnome@rikka.local` + `vivid-producer.service`）**：原生支持 GNOME Shell 50 Wayland 与 `Blur my Shell` 实时折射，直接引用本地/双系统 Steam Wallpaper Engine 壁纸库（场景/视频/网页全支持），配套图形管理入口 `Vivid 动态壁纸管理` 与开机自启服务。
- **Fcitx5 丝滑输入体验**：左右 `Shift` 键直接切换中英文（写入 `[Hotkey/TriggerKeys]`），配套 `caps-direct` Lua 扩展、自定义深浅双主题（`obsidian-slate` / `porcelain-light`）及 `kimpanel@kde.org` 候选框深色液态玻璃补丁。
- **微信智能托盘唤醒**：通过 `~/.local/bin/wechat-smart-launch` 直接经 Session D-Bus 触发系统托盘 `Show` 菜单项，秒开已最小化到托盘的微信，告别 15 秒光标转圈。
- **顶栏托盘双击唤起窗口（`tray-double-click@ubuntu-gnome-desktop`）**：统一增强 `ubuntu-appindicators` 右上角托盘图标的双击体验；已有窗口由合成器原生 `Main.activateWindow` 立即置顶聚焦（不误隐藏），关闭到托盘时自动按 `SNI Activate` → DBusMenu 主动作（「显示 / Open / 仪表板 / 首页」等）兜底唤醒并强制聚焦，同时完整保留单击/右键菜单与中键动作。
- **Smart Screenshot 智能截图与超清标注套件（`smart-screenshot@ubuntu-gnome-desktop` + `smart-shot`）**：`Alt+A` 全局触发并支持窗口智能吸附，经由常驻 `smart-shot.service` Unix Socket 实现零动画秒开；叠加层在 `1.25×` 分数缩放下采用 GTK4 GSK 物理像素 1:1 零模糊渲染，并支持 `2×` 超清矢量标注与隐私马赛克导出。

## 目录结构

```text
.
├── bin/
│   └── desktopctl                  # 核心 CLI（status / diff / capture / apply / bootstrap / rollback）
├── manifest/
│   └── components.json             # APT 依赖、上游主题/图标、11 个 GNOME 扩展（9 个 EGO + 2 个本地）与 Windows 字体清单
├── assets/
│   └── cursors/                    # AnyaCursor.tar.xz 及 SHA-256 校验文件
├── themes/
│   ├── Marble-Capsule-Glass-dark/  # GNOME Shell 深色胶囊 + 液态玻璃主题
│   ├── Marble-Capsule-Glass-light/ # GNOME Shell 浅色胶囊 + 液态玻璃主题
│   └── custom-overrides.css        # 主题自定义覆写样式参考
├── extensions/
│   ├── local/                      # 本地 GNOME Shell 扩展（topbar-liquid-crystal / smart-screenshot / tray-double-click）
│   └── overlays/kimpanel@kde.org/  # Kimpanel 候选框 panel.js + stylesheet.css 补丁
├── configs/
│   ├── applications/               # chatgpt.desktop（原生 Wayland）与 wechat.desktop.in（__HOME__ 模板）
│   ├── burn-my-windows/            # 窗口开关特效配置
│   ├── environment.d/              # PATH、光标主题、Wayland 应用默认提示与 Fcitx5 环境变量
│   ├── fcitx5/                     # Fcitx5 配置、caps-direct Lua 插件与主题
│   ├── fontconfig/                 # 字体优先级与回退映射
│   ├── gtk/                        # gtk-3.0 & gtk-4.0 settings.ini（不含 gtk-4.0/gtk.css）
│   ├── monitors/                   # monitors.xml.example（仅 --with-monitors 时部署）
│   └── systemd/user/               # smart-shot.service 常驻守护进程单元
├── dconf/
│   └── gnome-desktop.dconf.in      # 精选 /org/gnome/ 配置模板（__HOME__ 占位符）
├── scripts/
│   ├── bin/                        # smart-shot、wechat-smart-launch 与 restore-gnome-default.sh
│   └── lib/smart_shot/             # GTK4/GSK 智能截图叠加层、标注模型与 Unix Socket IPC 库
└── tests/
    ├── test_desktopctl.py          # 沙盒与隐私/可移植性自动化测试
    └── test_smart_shot.py          # Smart Screenshot 安全与渲染自动化测试
```

## 日常改动记录工作流

当你平时调整了 GNOME 扩展参数、主题 CSS、Fcitx5 设置或环境变量后，用 4 步同步回 Git：

```bash
# 1. 查看当前桌面整体健康状态（只读）
./bin/desktopctl status

# 2. 查看本机与仓库之间的统一差异（只读；加 --exit-code 可用于脚本检查）
./bin/desktopctl diff

# 3. 将本机变更回写到仓库（自动脱敏 $HOME -> __HOME__，绝不抓取词库/字体/.bak）
./bin/desktopctl capture --dry-run   # 可先预演
./bin/desktopctl capture

# 4. 审核差异并提交
git diff && git add -A && git commit -m "chore(desktop): sync desktop tweaks"
```

如果是拉取了仓库更新、要应用到当前机器：

```bash
./bin/desktopctl apply --dry-run     # 先预演，零写入
./bin/desktopctl apply               # 自动先备份 dconf，再部署并热重载
```

> **提示**：如果本地 GNOME Shell 扩展（`extensions/local/`）或 `extensions/overlays/kimpanel@kde.org/panel.js` 有改动，由于 GNOME Shell（Wayland）会在当前会话内缓存扩展 JS 模块，需要**注销并重新登录一次**后生效；若改动了 `configs/environment.d/`（光标或 Wayland 环境变量），`apply` 会同步更新当前 `systemd --user` / D-Bus 环境，但 GNOME Shell 及已运行应用同样需要一次**完整注销再登录（或重启）**才能彻底生效；其余 CSS、Fcitx5 和 dconf 配置均会自动热重载。

## 换新电脑 / 重装系统一键迁移指南

在全新的 Ubuntu GNOME 机器上克隆本仓库后，执行一条命令即可完成全套迁移：

```bash
# 先干跑确认所有步骤（离线预演，不做任何写入）
./bin/desktopctl bootstrap --dry-run

# 一键安装 APT 依赖 + adw-gtk3 v6.5 + Papirus 图标 + 11 个 GNOME 扩展（9 个 EGO + 2 个本地）+ 应用全部配置
./bin/desktopctl bootstrap --install-apt
```

### 可选参数

- **导入 Windows 字体**（如果双系统已挂载 Windows 分区，会自动探测 `/mnt/win-c/Windows/Fonts` 与 `/media/$USER/*/Windows/Fonts`，也可手动指定目录）：
  ```bash
  ./bin/desktopctl bootstrap --install-apt --import-win-fonts /path/to/Windows/Fonts
  ```
- **部署显示器布局示例**（不同机器显示器型号/分辨率不同，默认跳过，仅在确认匹配时启用）：
  ```bash
  ./bin/desktopctl bootstrap --install-apt --with-monitors
  ```
- **优雅清理 GTK4 残留**：部署时若检测到残留的 `~/.config/gtk-4.0/gtk.css`，会先备份移动到 `~/.config/gnome-backups/` 而非直接删除。
- **首次迁移后**：请**完整注销并重新登录一次 Wayland 会话（或重启）**，使新安装的 11 个 GNOME Shell 扩展（9 个 EGO + `extensions/local/` 本地扩展）、Kimpanel `panel.js` 补丁以及 `environment.d/`（`PATH`、光标主题与 Wayland 应用环境变量）全部生效。

## 安全回滚与隐私说明

### 安全回滚

每次在真实 `$HOME` 执行 `./bin/desktopctl apply` 之前，工具都会以原子写入方式把当前 `/org/gnome/` 完整快照保存到 `~/.config/gnome-backups/gnome-YYYYMMDD-HHMMSS.dconf`。

回滚采用三段式事务保护：先在隔离的临时 `dbus-run-session` 沙盒中校验目标快照语法（解析失败则立即中止、绝不触碰当前系统），再原子保存一份 `pre-rollback-*.dconf` 安全快照，最后执行 `dconf reset -f /org/gnome/` 并加载目标快照（若加载失败则自动从安全快照恢复）。

> **注意**：回滚会将整个 `/org/gnome/` 还原至所选快照时刻的状态，快照之后你对 GNOME 所做的其他改动也会一并撤销（但随时可通过刚才自动保存的 `pre-rollback-*.dconf` 找回）。

```bash
# 查看所有可用快照
./bin/desktopctl rollback --list

# 预演回滚到最新快照
./bin/desktopctl rollback --dry-run

# 执行回滚（默认恢复最新快照，也可传入指定 .dconf 路径）
./bin/desktopctl rollback
```

也可以直接运行部署在 `~/.local/bin/restore-gnome-default.sh` 的独立回滚脚本。

### 隐私与版权边界（为什么部分文件不入 Git）

本仓库通过 `.gitignore`、`desktopctl capture` 过滤规则和 `tests/test_desktopctl.py` 自动化测试三重保障，刻意排除以下文件：

- **Windows 商业字体（`.ttc` / `.ttf` / `.otf`）**：受微软字体许可约束且体积较大，迁移时通过 `--import-win-fonts` 从本机合法 Windows 分区导入，不上传 Git。
- **Fcitx5 个人输入数据（`user.dict`、`user.history`、`cached_layouts`）**：包含个人输入词频与历史记录，属于隐私数据，绝不纳入版本控制。
- **硬件与本机备份文件（`monitors.xml`、`*.bak`、个人绝对路径）**：所有路径均通过 `$HOME` / `__HOME__` 模板化，确保换用户名或换机器零硬编码直接可用。

## 自动化测试

运行沙盒测试套件（全程在临时目录中运行，绝不改动宿主机 `$HOME` 或实时 `dconf`）：

```bash
python3 -m unittest discover -s tests -v
```
