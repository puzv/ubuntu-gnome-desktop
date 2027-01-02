# Ubuntu GNOME Desktop (`ubuntu-gnome-desktop`)

Portable, zero-dependency Ubuntu GNOME (Wayland) desktop configuration, custom Shell extensions, Smart Screenshot toolkit, and unified management CLI ([`bin/desktopctl`](bin/desktopctl)).

## 1. Target Runtime & Dependency Constraints

- **Target stack**: Ubuntu 26.04 LTS+, GNOME Shell 50+ (Wayland, GJS ESM, St CSS), GTK 4.22 / Libadwaita (authoritative APT packages & extensions live in [`manifest/components.json`](manifest/components.json)).
- **CLI runtime**: [`bin/desktopctl`](bin/desktopctl) uses **Python 3.12+ standard library only** — zero PyPI or npm packages.
- **GTK4 / Cairo boundary**: GUI helpers rely on `python3-gi`, `python3-cairo`, and `python3-pil`. `python3-gi-cairo` is absent by default on Ubuntu, so **never** call `Gtk.Snapshot.append_cairo` or `PangoCairo`; render overlays with pure GTK4 GSK nodes (`append_texture`, `append_color`, `append_border`, `append_layout`) under `GSK_RENDERER=opengl` + `GSK_DEBUG=full-redraw`, and use standalone `pycairo` + Pillow for offscreen vectors/text.
- **Physical-pixel truth**: Keep Smart Screenshot geometry, snapping, annotations, and exports in physical screenshot pixels so fractional Wayland scaling (e.g. `1.25×`) renders 1:1 without blur or coordinate drift.

## 2. Source-of-Truth & Deployment Ownership

- **Portability & privacy scrubbing**: Tracked files must stay portable and scrubbed (`__HOME__` / `$HOME` placeholders). Strictly exclude hardcoded user home paths, Fcitx5 personal dictionaries (`user.dict`, `user.history`, `cached_layouts`), Microsoft font binaries (`.ttc`, `.ttf`, `.otf`), `.bak` backups, real monitor serials, and NVMe EUI identifiers.
- **Mandatory deployment registration**: Every deployable file under `configs/`, `scripts/`, `extensions/`, or `themes/` MUST be registered in [`bin/desktopctl`](bin/desktopctl) (`TRACKED_FILES`, `TRACKED_DIRS`, `LOCAL_EXTENSIONS`, or `KIMPANEL_OVERLAY_FILES`).
- **Manifest & dconf parity**: Any APT package or GNOME extension change must update [`manifest/components.json`](manifest/components.json); new managed extension dconf subtrees must also be allowlisted in `ALLOWED_EXTENSION_DCONF_PREFIXES` in [`bin/desktopctl`](bin/desktopctl).
- **Native GTK4 invariant**: Keep GTK4 / Libadwaita completely native — never deploy `~/.config/gtk-4.0/gtk.css` (preserve `desktopctl`'s backup-on-detect guardrail).
- **Opt-in hardware configs**: Keep [`configs/monitors/monitors.xml.example`](configs/monitors/monitors.xml.example) opt-in via `--with-monitors` with placeholder serial `REPLACE_WITH_YOUR_MONITOR_SERIAL`.

## 3. Code Navigation & `.codegraph` Blind Spots

- **Indexed modules**: Call `codegraph_explore` first for indexed `.py` and `.js` modules (`scripts/lib/smart_shot/*`, `extensions/**`, `tests/*`).
- **Extensionless executables**: `.codegraph/` skips extensionless scripts — read [`bin/desktopctl`](bin/desktopctl), [`scripts/bin/smart-shot`](scripts/bin/smart-shot), and [`scripts/bin/wechat-smart-launch`](scripts/bin/wechat-smart-launch) directly via `read_file`.
- **Declarative assets**: Read [`manifest/components.json`](manifest/components.json), [`dconf/gnome-desktop.dconf.in`](dconf/gnome-desktop.dconf.in), and `configs/**` directly when auditing dconf keys, systemd user units, or theme CSS.

## 4. Safe Verification & Session Caveats

- **Sandboxed test suite** (~2–3s; isolated temp dirs / `dbus-run-session`, never mutates `$HOME` or live `dconf`; disable bytecode to avoid untracked `__pycache__`):
  ```bash
  PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -v
  ```
- **Read-only live checks** (safe anytime):
  ```bash
  ./bin/desktopctl status
  ./bin/desktopctl diff --exit-code
  ./bin/desktopctl apply --dry-run
  ```
- **No unrequested live mutations**: Do **NOT** run live `apply`, `capture`, `bootstrap`, or `rollback` against `$HOME` unless the user explicitly asks to mutate or sync the active desktop (use `--target-home <tmp>` for isolated apply checks).
- **Wayland session caching**: GNOME Shell caches extension ESM `.js` modules per Wayland session; changes to `extensions/**/*.js` or `configs/environment.d/*` require a Wayland re-login to take full effect.
- **Resident helper reload**: Changes to `scripts/bin/smart-shot` or `scripts/lib/smart_shot/*` only require restarting `smart-shot.service` via `systemctl --user`, without a Wayland re-login.

## 5. Project Memory & Periodic Health Audit

- **Read before editing**: Read [`.agents/wiki/PITFALLS.md`](.agents/wiki/PITFALLS.md) before modifying code (keyed `[domain/topic]` root-cause rules; graduate deterministic invariants into `tests/` when entries exceed 20, hard cap 30).
- **Periodic health audit**: For periodic read-only repository health and cross-subsystem audits, use [`.agents/skills/desktop-health-audit/SKILL.md`](.agents/skills/desktop-health-audit/SKILL.md).
- **Maintenance**: Keep `AGENTS.md` concise (~45–60 lines); update it when runtime constraints, registration ownership, or verification workflows change — never turn it into a changelog.
