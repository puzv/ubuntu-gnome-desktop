# Ubuntu GNOME Desktop Config

可迁移、可追踪、零外部 Python 依赖的 Ubuntu GNOME（Wayland）桌面视觉与交互配置仓库，配套统一管理工具 [`bin/desktopctl`](bin/desktopctl)。

## 视觉与交互架构

- **顶栏统一扁平胶囊（Flat Unified Top-Bar Capsules）**：通过 `Marble-Capsule-Glass` GNOME Shell 主题统一顶栏胶囊风格，视觉克制、无多余边框噪点。
- **Liquid Glass 液态玻璃质感**：快捷设置面板（Quick Settings）、弹出菜单、通知中心与底部悬浮 Dock 搭配 `Blur my Shell` 定制 Refraction / Luminosity 渲染管线。
- **1-A 原生窗口架构**：保持 GTK4 / libadwaita 完全原生（严禁写入 `~/.config/gtk-4.0/gtk.css`，避免 GNOME / libadwaita 升级后样式漂移）；GTK3 应用配套 `adw-gtk3-dark` 统一观感。
- **图标、光标与字体**：`Papirus-Dark` 图标 + `AnyaCursor`（32px）光标 + Windows 经典字体映射（`Microsoft YaHei UI` / `Segoe UI` / `Consolas`）。
- **Fcitx5 丝滑输入体验**：左右 `Shift` 键直接切换中英文（写入 `[Hotkey/TriggerKeys]`），配套 `caps-direct` Lua 扩展、自定义深浅双主题（`obsidian-slate` / `porcelain-light`）及 `kimpanel@kde.org` 候选框深色液态玻璃补丁。
- **微信智能托盘唤醒**：通过 `~/.local/bin/wechat-smart-launch` 直接经 Session D-Bus 触发系统托盘 `Show` 菜单项，秒开已最小化到托盘的微信，告别 15 秒光标转圈。

## 目录结构

```text
.
├── bin/
│   └── desktopctl                  # 核心 CLI（status / diff / capture / apply / bootstrap / rollback）
├── manifest/
│   └── components.json             # APT 依赖、上游主题/图标、9 个 GNOME 扩展与 Windows 字体清单
├── assets/
│   └── cursors/                    # AnyaCursor.tar.xz 及 SHA-256 校验文件
├── themes/
│   ├── Marble-Capsule-Glass-dark/  # GNOME Shell 深色胶囊 + 液态玻璃主题
│   ├── Marble-Capsule-Glass-light/ # GNOME Shell 浅色胶囊 + 液态玻璃主题
│   └── custom-overrides.css        # 主题自定义覆写样式参考
├── extensions/
│   └── overlays/kimpanel@kde.org/  # Kimpanel 候选框 panel.js + stylesheet.css 补丁
├── configs/
│   ├── applications/               # wechat.desktop.in（__HOME__ 模板）
│   ├── burn-my-windows/            # 窗口开关特效配置
│   ├── environment.d/              # PATH、光标主题与 Fcitx5 环境变量
│   ├── fcitx5/                     # Fcitx5 配置、caps-direct Lua 插件与主题
│   ├── fontconfig/                 # 字体优先级与回退映射
│   ├── gtk/                        # gtk-3.0 & gtk-4.0 settings.ini（不含 gtk-4.0/gtk.css）
│   └── monitors/                   # monitors.xml.example（仅 --with-monitors 时部署）
├── dconf/
│   └── gnome-desktop.dconf.in      # 精选 /org/gnome/ 配置模板（__HOME__ 占位符）
├── scripts/
│   └── bin/                        # wechat-smart-launch 与 restore-gnome-default.sh
└── tests/
    └── test_desktopctl.py          # 沙盒与隐私/可移植性自动化测试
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

> **提示**：如果 `extensions/overlays/kimpanel@kde.org/panel.js` 有改动，由于 GNOME Shell（Wayland）会在当前会话内缓存扩展 JS 模块，需要**注销并重新登录一次**后生效；其余 CSS、Fcitx5 和 dconf 配置均会自动热重载。

## 换新电脑 / 重装系统一键迁移指南

在全新的 Ubuntu GNOME 机器上克隆本仓库后，执行一条命令即可完成全套迁移：

```bash
# 先干跑确认所有步骤（离线预演，不做任何写入）
./bin/desktopctl bootstrap --dry-run

# 一键安装 APT 依赖 + adw-gtk3 v6.5 + Papirus 图标 + 9 个 GNOME 扩展 + 应用全部配置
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
- **首次迁移后**：请**注销并重新登录一次 Wayland 会话**，使新安装的 9 个 GNOME Shell 扩展、Kimpanel `panel.js` 补丁以及 `environment.d/999-dev-path.conf` 环境变量全部生效。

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
