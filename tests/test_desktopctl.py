#!/usr/bin/env python3
"""Automated safety & portability tests for desktopctl and the desktop repo.

Strictly sandboxed: never mutates live $HOME or live dconf.
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
DESKTOPCTL = REPO_ROOT / "bin" / "desktopctl"

EXPECTED_EXTENSION_UUIDS = {
    "blur-my-shell@aunetx",
    "burn-my-windows@schneegans.github.com",
    "clipboard-indicator@tudmotu.com",
    "compiz-alike-magic-lamp-effect@hermes83.github.com",
    "just-perfection-desktop@just-perfection",
    "kimpanel@kde.org",
    "monitor@astraext.github.io",
    "rounded-window-corners@fxgn",
    "smart-screenshot@ubuntu-gnome-desktop",
    "topbar-liquid-crystal@ubuntu-gnome-desktop",
    "tray-double-click@ubuntu-gnome-desktop",
    "user-theme@gnome-shell-extensions.gcampax.github.com",
    "vivid-consumer-gnome@rikka.local",
}

FORBIDDEN_FILENAMES = {"user.dict", "user.history", "cached_layouts"}
FORBIDDEN_SUFFIXES = {".bak", ".ttc", ".ttf", ".otf"}


def run_desktopctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(DESKTOPCTL), *args],
        cwd=str(REPO_ROOT),
        text=True,
        capture_output=True,
        timeout=30,
    )


def load_desktopctl_module():
    loader = importlib.machinery.SourceFileLoader("desktopctl_under_test", str(DESKTOPCTL))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = mod
    loader.exec_module(mod)
    return mod


def snapshot_tree_hashes(root: Path) -> dict[str, tuple[str, str]]:
    """Return relative-path -> (kind, digest/target) map for byte-identity checks."""
    snap: dict[str, tuple[str, str]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for dname in dirnames:
            dp = Path(dirpath) / dname
            rel = str(dp.relative_to(root))
            if dp.is_symlink():
                snap[rel] = ("symlink", os.readlink(dp))
            else:
                snap[rel] = ("dir", "")
        for fname in sorted(filenames):
            fp = Path(dirpath) / fname
            rel = str(fp.relative_to(root))
            if fp.is_symlink():
                snap[rel] = ("symlink", os.readlink(fp))
            else:
                snap[rel] = ("file", hashlib.sha256(fp.read_bytes()).hexdigest())
    return snap


class DesktopCtlTest(unittest.TestCase):
    def test_manifest_valid(self) -> None:
        manifest_path = REPO_ROOT / "manifest" / "components.json"
        self.assertTrue(manifest_path.is_file(), f"Missing {manifest_path}")
        data = json.loads(manifest_path.read_text(encoding="utf-8"))

        for key in ("apt_packages", "upstream", "extensions", "windows_fonts"):
            self.assertIn(key, data, f"Missing top-level manifest key: {key}")

        self.assertIsInstance(data["apt_packages"], list)
        self.assertGreater(len(data["apt_packages"]), 0)

        upstream = data["upstream"]
        for ukey in ("adw_gtk3", "papirus_icons", "marble_shell"):
            self.assertIn(ukey, upstream, f"Missing upstream.{ukey}")

        exts = data["extensions"]
        self.assertIsInstance(exts, list)
        found_uuids = set()
        for ext in exts:
            self.assertIn("uuid", ext)
            self.assertIn("name", ext)
            self.assertIn("has_overlay", ext)
            found_uuids.add(ext["uuid"])
            if ext["uuid"] == "kimpanel@kde.org":
                self.assertTrue(ext["has_overlay"])

        self.assertEqual(found_uuids, EXPECTED_EXTENSION_UUIDS)

        wf = data["windows_fonts"]
        self.assertIn("dest_subdir", wf)
        self.assertIn("globs", wf)
        self.assertGreater(len(wf["globs"]), 0)

    def test_privacy_and_portability(self) -> None:
        live_home = str(Path.home().resolve())
        hardcoded_home_re = re.compile(r"/" + r"home/[a-zA-Z0-9._-]+")

        forbidden_files: list[str] = []
        hardcoded_hits: list[str] = []

        for dirpath, dirnames, filenames in os.walk(REPO_ROOT):
            dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__")]
            for fname in filenames:
                fpath = Path(dirpath) / fname
                rel = str(fpath.relative_to(REPO_ROOT))
                if fname in FORBIDDEN_FILENAMES or fpath.suffix.lower() in FORBIDDEN_SUFFIXES:
                    forbidden_files.append(rel)
                    continue
                # Skip known binary archives/images
                if fpath.suffix.lower() in {".xz", ".gz", ".png", ".jpg", ".jpeg", ".webp", ".zip"}:
                    continue
                try:
                    text = fpath.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    continue
                if live_home and live_home != "/" and live_home in text:
                    hardcoded_hits.append(f"{rel} (contains current home path)")
                elif hardcoded_home_re.search(text):
                    hardcoded_hits.append(f"{rel} (matches hardcoded home path)")
                if rel != "tests/test_desktopctl.py" and re.search(r"eui\.[0-9a-fA-F]{16,}", text):
                    hardcoded_hits.append(f"{rel} (contains hardware NVMe EUI)")

        # Monitors example must use a placeholder serial, never a real hardware serial
        mon_example = REPO_ROOT / "configs" / "monitors" / "monitors.xml.example"
        self.assertIn("REPLACE_WITH_YOUR_MONITOR_SERIAL", mon_example.read_text(encoding="utf-8"))

        self.assertEqual(
            forbidden_files,
            [],
            f"Forbidden private/font/backup files found in repo: {forbidden_files}",
        )
        self.assertEqual(
            hardcoded_hits,
            [],
            f"Hardcoded user home paths found in repo: {hardcoded_hits}",
        )

    def test_anya_cursor_archive_integrity(self) -> None:
        archive = REPO_ROOT / "assets" / "cursors" / "AnyaCursor.tar.xz"
        sha_file = REPO_ROOT / "assets" / "cursors" / "AnyaCursor.tar.xz.sha256"
        self.assertTrue(archive.is_file(), f"Missing {archive}")
        self.assertTrue(sha_file.is_file(), f"Missing {sha_file}")

        m = re.search(r"\b([0-9a-fA-F]{64})\b", sha_file.read_text(encoding="utf-8"))
        self.assertIsNotNone(m, "Invalid .sha256 file format")
        expected_sha = m.group(1).lower()

        h = hashlib.sha256()
        with archive.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        self.assertEqual(h.hexdigest(), expected_sha)

        has_index = False
        has_cursor = False
        fake_root = Path("/tmp/archive-check-root").resolve()

        with tarfile.open(archive, "r:xz") as tf:
            for member in tf.getmembers():
                name = member.name
                self.assertFalse(name.startswith("/"), f"Absolute tar path: {name}")
                self.assertNotIn("..", Path(name).parts, f"Traversal tar path: {name}")
                resolved = (fake_root / name).resolve()
                resolved.relative_to(fake_root)
                if member.issym() or member.islnk():
                    self.assertFalse(
                        member.linkname.startswith("/"),
                        f"Absolute link target: {name} -> {member.linkname}",
                    )
                    base = resolved.parent if member.issym() else fake_root
                    (base / member.linkname).resolve().relative_to(fake_root)

                norm = name.lstrip("./")
                if norm == "AnyaCursor/index.theme":
                    has_index = True
                if norm.startswith("AnyaCursor/cursors/") and norm != "AnyaCursor/cursors/":
                    has_cursor = True

        self.assertTrue(has_index, "AnyaCursor/index.theme not found in archive")
        self.assertTrue(has_cursor, "AnyaCursor/cursors/* entries not found in archive")

    def test_apply_sandbox_target_home(self) -> None:
        with tempfile.TemporaryDirectory(prefix="desktopctl-sandbox-") as td:
            sandbox = Path(td).resolve()

            # Pre-create fake kimpanel extension dir to verify .bak creation & overlay install
            kimpanel_dir = (
                sandbox / ".local" / "share" / "gnome-shell" / "extensions" / "kimpanel@kde.org"
            )
            kimpanel_dir.mkdir(parents=True, exist_ok=True)
            (kimpanel_dir / "panel.js").write_text("// original panel.js\n", encoding="utf-8")
            (kimpanel_dir / "stylesheet.css").write_text("/* original css */\n", encoding="utf-8")

            # Pre-create stray gtk-4.0/gtk.css to verify guardrail backs it up instead of deleting
            stray_gtk4 = sandbox / ".config" / "gtk-4.0" / "gtk.css"
            stray_gtk4.parent.mkdir(parents=True, exist_ok=True)
            stray_gtk4.write_text("window { background: red; }\n", encoding="utf-8")

            # Pre-create superseded 10-dev-path.conf to verify cleanup migration to 999-dev-path.conf
            legacy_env = sandbox / ".config" / "environment.d" / "10-dev-path.conf"
            legacy_env.parent.mkdir(parents=True, exist_ok=True)
            legacy_env.write_text("PATH=$HOME/.local/bin:$PATH\n", encoding="utf-8")

            res = run_desktopctl("apply", "--target-home", str(sandbox), "--no-reload")
            self.assertEqual(res.returncode, 0, f"apply failed:\n{res.stdout}\n{res.stderr}")

            # Themes & symlinks
            for tname in ("Marble-Capsule-Glass-dark", "Marble-Capsule-Glass-light"):
                t_css = sandbox / ".local" / "share" / "themes" / tname / "gnome-shell" / "gnome-shell.css"
                self.assertTrue(t_css.is_file(), f"Missing deployed theme CSS: {t_css}")
                t_link = sandbox / ".themes" / tname
                self.assertTrue(t_link.is_symlink(), f"Missing symlink: {t_link}")
                self.assertEqual(t_link.resolve(), (sandbox / ".local/share/themes" / tname).resolve())

            # Repo-only custom-overrides.css must NOT be deployed as a stray file
            self.assertFalse(
                (sandbox / ".local" / "share" / "themes" / "custom-overrides.css").exists(),
                "custom-overrides.css must remain repo-only and not be deployed to ~/.local/share/themes/",
            )

            # AnyaCursor & symlink
            self.assertTrue((sandbox / ".local/share/icons/AnyaCursor/index.theme").is_file())
            anya_link = sandbox / ".icons" / "AnyaCursor"
            self.assertTrue(anya_link.is_symlink())
            self.assertEqual(
                anya_link.resolve(), (sandbox / ".local/share/icons/AnyaCursor").resolve()
            )

            # Configs
            expected_configs = (
                ".config/gtk-3.0/settings.ini",
                ".config/gtk-4.0/settings.ini",
                ".config/fontconfig/fonts.conf",
                ".config/environment.d/999-dev-path.conf",
                ".config/environment.d/20-cursor-theme.conf",
                ".config/environment.d/30-wayland-apps.conf",
                ".config/environment.d/fcitx5.conf",
                ".local/share/applications/chatgpt.desktop",
                ".config/burn-my-windows/profiles/default.conf",
                ".config/burn-my-windows/profiles/wechat-no-effect.conf",
                ".config/burn-my-windows/profiles/smart-shot-no-effect.conf",
                ".config/burn-my-windows/profiles/vivid-no-effect.conf",
                ".local/share/org.gnome.Ptyxis/palettes/LiquidCrystal.palette",
                ".config/starship.toml",
                ".config/fastfetch/config.jsonc",
                ".config/bash/liquid-terminal.sh",
                ".config/systemd/user/smart-shot.service",
                ".config/systemd/user/vivid-producer.service",
                ".local/share/applications/vivid-wallpaper.desktop",
                ".local/lib/smart_shot/__init__.py",
                ".local/lib/smart_shot/model.py",
                ".local/lib/smart_shot/ipc.py",
                ".local/lib/smart_shot/overlay.py",
                ".local/share/gnome-shell/extensions/smart-screenshot@ubuntu-gnome-desktop/metadata.json",
                ".local/share/gnome-shell/extensions/smart-screenshot@ubuntu-gnome-desktop/extension.js",
                ".local/share/gnome-shell/extensions/smart-screenshot@ubuntu-gnome-desktop/schemas/org.gnome.shell.extensions.smart-screenshot.gschema.xml",
                ".local/share/gnome-shell/extensions/topbar-liquid-crystal@ubuntu-gnome-desktop/metadata.json",
                ".local/share/gnome-shell/extensions/topbar-liquid-crystal@ubuntu-gnome-desktop/extension.js",
                ".local/share/gnome-shell/extensions/tray-double-click@ubuntu-gnome-desktop/metadata.json",
                ".local/share/gnome-shell/extensions/tray-double-click@ubuntu-gnome-desktop/extension.js",
                ".local/share/gnome-shell/extensions/tray-double-click@ubuntu-gnome-desktop/matcher.js",
                ".config/fcitx5/config",
                ".config/fcitx5/profile",
                ".config/fcitx5/conf/classicui.conf",
                ".config/fcitx5/conf/pinyin.conf",
                ".config/fcitx5/conf/punctuation.conf",
                ".config/fcitx5/conf/chttrans.conf",
                ".config/fcitx5/conf/cloudpinyin.conf",
                ".config/fcitx5/conf/notifications.conf",
                ".local/share/fcitx5/addon/caps-direct.conf",
                ".local/share/fcitx5/lua/caps-direct/main.lua",
                ".local/share/fcitx5/themes/obsidian-slate/theme.conf",
                ".local/share/fcitx5/themes/porcelain-light/theme.conf",
            )
            for rel in expected_configs:
                self.assertTrue((sandbox / rel).is_file(), f"Missing deployed config: {rel}")

            # Legacy 10-dev-path.conf should be backed up and moved away
            self.assertFalse(legacy_env.exists(), "Legacy 10-dev-path.conf was not moved on apply")
            legacy_baks = list((sandbox / ".config" / "gnome-backups").glob("10-dev-path.conf.*"))
            self.assertEqual(len(legacy_baks), 1, "Expected backup of legacy 10-dev-path.conf")

            # Custom multi-var 10-dev-path.conf must be preserved untouched
            custom_legacy = sandbox / ".config" / "environment.d" / "10-dev-path.conf"
            custom_legacy.write_text("PATH=$HOME/.local/bin:$PATH\nGOPATH=$HOME/go\n", encoding="utf-8")
            res_custom = run_desktopctl("apply", "--target-home", str(sandbox), "--no-reload")
            self.assertEqual(res_custom.returncode, 0, res_custom.stderr)
            self.assertTrue(custom_legacy.is_file(), "Custom multi-var 10-dev-path.conf must not be removed")
            self.assertIn("GOPATH=$HOME/go", custom_legacy.read_text(encoding="utf-8"))

            # Rendered wechat.desktop
            wechat_desktop = sandbox / ".local/share/applications/wechat.desktop"
            self.assertTrue(wechat_desktop.is_file())
            wd_text = wechat_desktop.read_text(encoding="utf-8")
            self.assertNotIn("__HOME__", wd_text)
            self.assertIn(f"{sandbox}/.local/bin/wechat-smart-launch", wd_text)

            # Deployed chatgpt.desktop Wayland override
            chatgpt_desktop = sandbox / ".local/share/applications/chatgpt.desktop"
            self.assertTrue(chatgpt_desktop.is_file())
            cg_text = chatgpt_desktop.read_text(encoding="utf-8")
            self.assertIn("TryExec=chatgpt", cg_text)
            self.assertIn(
                "Exec=chatgpt --ozone-platform=wayland --enable-wayland-ime %U",
                cg_text,
            )

            # Executable scripts
            for script_name in (
                "wechat-smart-launch",
                "smart-shot",
                "vivid-producer",
                "vivid-open-ui",
                "restore-gnome-default.sh",
            ):
                sp = sandbox / ".local" / "bin" / script_name
                self.assertTrue(sp.is_file(), f"Missing deployed script: {sp}")
                self.assertTrue(os.access(sp, os.X_OK), f"Script not executable: {sp}")

            # Kimpanel overlay installed & original backed up once
            self.assertEqual(
                (kimpanel_dir / "panel.js.bak").read_text(encoding="utf-8"),
                "// original panel.js\n",
            )
            self.assertEqual(
                (kimpanel_dir / "stylesheet.css.bak").read_text(encoding="utf-8"),
                "/* original css */\n",
            )
            self.assertEqual(
                (kimpanel_dir / "panel.js").read_bytes(),
                (REPO_ROOT / "extensions/overlays/kimpanel@kde.org/panel.js").read_bytes(),
            )
            self.assertEqual(
                (kimpanel_dir / "stylesheet.css").read_bytes(),
                (REPO_ROOT / "extensions/overlays/kimpanel@kde.org/stylesheet.css").read_bytes(),
            )

            # Stray gtk-4.0/gtk.css must be moved into gnome-backups/, never permanently lost
            self.assertFalse(stray_gtk4.exists(), "Stray gtk-4.0/gtk.css was not moved")
            gtk4_backups = list((sandbox / ".config" / "gnome-backups").glob("gtk4-gtk.css.*"))
            self.assertEqual(len(gtk4_backups), 1, "Expected backup of stray gtk-4.0/gtk.css")
            self.assertEqual(
                gtk4_backups[0].read_text(encoding="utf-8"),
                "window { background: red; }\n",
            )

            # monitors.xml must NOT be copied without --with-monitors
            self.assertFalse((sandbox / ".config/monitors.xml").exists())

            # Second apply must be idempotent and preserve original .bak
            res2 = run_desktopctl("apply", "--target-home", str(sandbox), "--no-reload")
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertEqual(
                (kimpanel_dir / "panel.js.bak").read_text(encoding="utf-8"),
                "// original panel.js\n",
            )

            # Explicit --with-monitors deploys monitors.xml
            res3 = run_desktopctl(
                "apply", "--target-home", str(sandbox), "--with-monitors", "--no-reload"
            )
            self.assertEqual(res3.returncode, 0, res3.stderr)
            self.assertTrue((sandbox / ".config/monitors.xml").is_file())

    def test_apply_dry_run_and_bootstrap_dry_run(self) -> None:
        r_apply = run_desktopctl("apply", "--dry-run")
        self.assertEqual(
            r_apply.returncode, 0, f"apply --dry-run failed:\n{r_apply.stdout}\n{r_apply.stderr}"
        )
        r_boot = run_desktopctl("bootstrap", "--dry-run")
        self.assertEqual(
            r_boot.returncode, 0, f"bootstrap --dry-run failed:\n{r_boot.stdout}\n{r_boot.stderr}"
        )
        r_cap = run_desktopctl("capture", "--dry-run")
        self.assertEqual(
            r_cap.returncode, 0, f"capture --dry-run failed:\n{r_cap.stdout}\n{r_cap.stderr}"
        )

    def test_status_and_diff_readonly(self) -> None:
        r_status = run_desktopctl("status")
        self.assertEqual(
            r_status.returncode, 0, f"status failed:\n{r_status.stdout}\n{r_status.stderr}"
        )
        self.assertIn("Ubuntu GNOME Desktop Status", r_status.stdout)

        r_diff = run_desktopctl("diff")
        self.assertEqual(
            r_diff.returncode, 0, f"diff failed:\n{r_diff.stdout}\n{r_diff.stderr}"
        )

    def test_dconf_template_rendering(self) -> None:
        tmpl_path = REPO_ROOT / "dconf" / "gnome-desktop.dconf.in"
        self.assertTrue(tmpl_path.is_file(), f"Missing {tmpl_path}")
        raw = tmpl_path.read_text(encoding="utf-8")

        live_home = str(Path.home().resolve())
        self.assertIn("__HOME__", raw)
        self.assertNotIn(live_home, raw)

        for section in (
            "[desktop/interface]",
            "[settings-daemon/global-shortcuts/wechat]",
            "[shell]",
            "[shell/extensions/blur-my-shell]",
            "[shell/extensions/dash-to-dock]",
            "[shell/extensions/user-theme]",
        ):
            self.assertIn(section, raw, f"Missing required dconf section: {section}")

        # SmartShot owns <Alt>a; stock GNOME Print must not conflict and WeChat must be unbound
        self.assertIn("'smart-screenshot@ubuntu-gnome-desktop'", raw)
        self.assertIn("'io.github.ubuntu_gnome_desktop.SmartShot'", raw)
        self.assertNotIn("show-screenshot-ui=['<Alt>a'", raw)
        mod = load_desktopctl_module()
        parsed_dconf = dict(mod.parse_dconf_ini(raw))
        wechat_gs = dict(parsed_dconf.get("settings-daemon/global-shortcuts/wechat", []))
        self.assertIn("shortcuts", wechat_gs)
        self.assertNotIn("'shortcuts':", wechat_gs["shortcuts"])

        synthetic_home = os.path.join(os.sep, "home", "alice")
        rendered = raw.replace("__HOME__", synthetic_home)
        self.assertNotIn("__HOME__", rendered)
        self.assertIn(synthetic_home, rendered)

    def test_dash_to_dock_hover_reveal_config(self) -> None:
        mod = load_desktopctl_module()
        tmpl_path = REPO_ROOT / "dconf" / "gnome-desktop.dconf.in"
        sections = dict(mod.parse_dconf_ini(tmpl_path.read_text(encoding="utf-8")))
        self.assertIn("shell/extensions/dash-to-dock", sections)
        dock = dict(sections["shell/extensions/dash-to-dock"])

        self.assertEqual(dock.get("dock-position"), "'BOTTOM'")
        self.assertEqual(dock.get("dock-fixed"), "false")
        self.assertEqual(dock.get("intellihide"), "true")
        self.assertEqual(dock.get("intellihide-mode"), "'MAXIMIZED_WINDOWS'")
        self.assertEqual(dock.get("autohide"), "true")
        self.assertEqual(dock.get("autohide-in-fullscreen"), "true")
        # Keep native Meta.Barrier enabled with zero threshold; require-pressure-to-show=false
        # falls back to GNOME Shell PointerWatcher, which stalls when CoreIdleMonitor is inhibited.
        self.assertEqual(dock.get("require-pressure-to-show"), "true")
        self.assertLessEqual(float(dock["pressure-threshold"]), 5.0)
        self.assertGreaterEqual(float(dock["pressure-threshold"]), 0.0)

        anim_time = float(dock["animation-time"])
        hide_delay = float(dock["hide-delay"])
        self.assertGreaterEqual(anim_time, 0.25)
        self.assertLessEqual(anim_time, 0.4)
        self.assertGreater(hide_delay, 0.0)
        self.assertLessEqual(hide_delay, 0.4)

    def test_liquid_glass_pipelines_and_theme_overrides_sync(self) -> None:
        mod = load_desktopctl_module()
        tmpl_path = REPO_ROOT / "dconf" / "gnome-desktop.dconf.in"
        raw = tmpl_path.read_text(encoding="utf-8")
        self.assertEqual(mod.format_dconf_ini(mod.parse_dconf_ini(raw)), raw)

        sections = dict(mod.parse_dconf_ini(raw))
        self.assertIn("shell/extensions/blur-my-shell/popup", sections)
        popup = dict(sections["shell/extensions/blur-my-shell/popup"])
        self.assertEqual(popup.get("show-border"), "false")
        self.assertEqual(popup.get("style-popup"), "1")

        self.assertIn("shell/extensions/blur-my-shell/dash-to-dock", sections)
        bms_dock = dict(sections["shell/extensions/blur-my-shell/dash-to-dock"])
        self.assertEqual(bms_dock.get("style-dash-to-dock"), "1")

        self.assertIn("shell", sections)
        shell_cfg = dict(sections["shell"])
        self.assertIn("enabled-extensions", shell_cfg)
        self.assertIn(
            "'topbar-liquid-crystal@ubuntu-gnome-desktop'",
            shell_cfg["enabled-extensions"],
        )

        tlc_dir = (
            REPO_ROOT / "extensions" / "local" / "topbar-liquid-crystal@ubuntu-gnome-desktop"
        )
        tlc_meta_path = tlc_dir / "metadata.json"
        tlc_ext_path = tlc_dir / "extension.js"
        self.assertTrue(tlc_meta_path.is_file(), f"Missing {tlc_meta_path}")
        self.assertTrue(tlc_ext_path.is_file(), f"Missing {tlc_ext_path}")

        tlc_meta = json.loads(tlc_meta_path.read_text(encoding="utf-8"))
        self.assertEqual(tlc_meta.get("uuid"), "topbar-liquid-crystal@ubuntu-gnome-desktop")
        self.assertIn("50", tlc_meta.get("shell-version", []))

        tlc_js = tlc_ext_path.read_text(encoding="utf-8")
        self.assertRegex(
            tlc_js,
            r"\bexport\s+default\s+class\b[^{]*\bextends\s+Extension\b",
            "topbar-liquid-crystal extension.js must export a default Extension subclass",
        )
        for token in (
            "bms-popup-blur-target",
            "bms-redraw-blur-instant",
            "topbar-flow-ready",
            "topbar-island-empty",
            "popup?.enabled",
            "instanceof St.Bin",
            "this.connect('destroy'",
        ):
            self.assertIn(
                token,
                tlc_js,
                f"Missing expected token {token!r} in {tlc_ext_path}",
            )
        self.assertNotIn(
            "#38bdf8",
            tlc_js.lower(),
            "Blue underline color #38bdf8 must not appear in topbar-liquid-crystal extension.js",
        )
        self.assertIsNone(
            re.search(r"\b56\s*,\s*189\s*,\s*248\b", tlc_js),
            "Blue underline RGB (56, 189, 248) must not appear in topbar-liquid-crystal extension.js",
        )

        marker = "/* === Custom Capsule Top Bar & Liquid Glass Popups === */"
        overrides_path = REPO_ROOT / "themes" / "custom-overrides.css"
        dark_css_path = (
            REPO_ROOT / "themes" / "Marble-Capsule-Glass-dark" / "gnome-shell" / "gnome-shell.css"
        )
        light_css_path = (
            REPO_ROOT / "themes" / "Marble-Capsule-Glass-light" / "gnome-shell" / "gnome-shell.css"
        )
        kimpanel_css_path = (
            REPO_ROOT / "extensions" / "overlays" / "kimpanel@kde.org" / "stylesheet.css"
        )

        overrides_text = overrides_path.read_text(encoding="utf-8")
        self.assertTrue(
            overrides_text.startswith(marker),
            f"{overrides_path} must start with {marker!r}",
        )
        dark_css_text = dark_css_path.read_text(encoding="utf-8")
        self.assertIn(marker, dark_css_text, f"Missing custom overrides marker in {dark_css_path}")
        embedded_tail = dark_css_text[dark_css_text.index(marker) :]
        self.assertEqual(
            overrides_text.rstrip("\n") + "\n",
            embedded_tail.rstrip("\n") + "\n",
            "themes/custom-overrides.css drifted from embedded tail of Marble-Capsule-Glass-dark gnome-shell.css",
        )

        self.assertTrue(light_css_path.is_file(), f"Missing {light_css_path}")
        light_css_text = light_css_path.read_text(encoding="utf-8")
        kimpanel_css_text = kimpanel_css_path.read_text(encoding="utf-8")
        all_st_stylesheets = (
            (overrides_path, overrides_text),
            (dark_css_path, dark_css_text),
            (light_css_path, light_css_text),
            (kimpanel_css_path, kimpanel_css_text),
        )

        unsupported_st_css = (":not(", "var(--", "backdrop-filter")
        for css_path, css_text in all_st_stylesheets:
            for construct in unsupported_st_css:
                self.assertNotIn(
                    construct,
                    css_text,
                    f"Unsupported GNOME Shell St CSS construct {construct!r} found in {css_path}",
                )

        # GNOME Shell St CSS only supports a single box-shadow per declaration
        for css_path, css_text in all_st_stylesheets:
            for m in re.finditer(r"box-shadow\s*:([^;]+);", css_text):
                stripped_val = re.sub(r"rgba?\([^)]*\)", "", m.group(1))
                self.assertNotIn(
                    ",",
                    stripped_val,
                    f"Comma-separated multi-shadow unsupported by St CSS in {css_path}: {m.group(0)}",
                )

        # Verify 3-island top-bar CSS structure, flow-ready suppression, no nested hover bg, and privacy pills
        css_no_comments = re.sub(r"/\*.*?\*/", "", overrides_text, flags=re.S)
        css_rules: list[tuple[list[str], str]] = []
        for rule_match in re.finditer(r"([^{}]+)\{([^{}]+)\}", css_no_comments):
            selectors = [
                re.sub(r"\s+", " ", sel.strip())
                for sel in rule_match.group(1).split(",")
                if sel.strip()
            ]
            css_rules.append((selectors, rule_match.group(2)))

        island_bodies = [
            body
            for sels, body in css_rules
            if set(sels) == {"#panelLeft", "#panelCenter", "#panelRight"}
        ]
        self.assertTrue(
            island_bodies,
            "Missing 3-island #panelLeft, #panelCenter, #panelRight rule in themes/custom-overrides.css",
        )
        bg_match = re.search(r"background-color\s*:([^;]+);", island_bodies[0])
        self.assertIsNotNone(bg_match, "Missing fallback background-color on 3-island capsule rule")
        self.assertNotIn(
            "!important",
            bg_match.group(1),
            "3-island fallback background-color must omit !important so Blur my Shell Prism Liquid overrides it",
        )

        empty_island_selectors = {
            "#panel.unlock-screen #panelLeft",
            "#panel.unlock-screen #panelCenter",
            "#panel.login-screen #panelLeft",
            "#panelLeft.topbar-island-empty",
            "#panelCenter.topbar-island-empty",
            "#panelRight.topbar-island-empty",
        }
        empty_island_bodies = [
            body
            for sels, body in css_rules
            if empty_island_selectors.issubset(set(sels))
        ]
        self.assertTrue(
            empty_island_bodies,
            "Missing empty/lock-screen island collapse rule in themes/custom-overrides.css",
        )
        self.assertRegex(
            empty_island_bodies[0],
            r"padding\s*:\s*0\s*!important\s*;",
            "Empty/lock-screen island collapse rule must zero out padding",
        )

        flow_ready_bodies = [
            body
            for sels, body in css_rules
            if any(sel.startswith("#panel.topbar-flow-ready ") for sel in sels)
        ]
        self.assertTrue(
            flow_ready_bodies,
            "Missing #panel.topbar-flow-ready rule to suppress static underline",
        )
        self.assertTrue(
            any(re.search(r"box-shadow\s*:\s*none\s*!important\s*;", b) for b in flow_ready_bodies),
            "#panel.topbar-flow-ready rule must suppress static box-shadow underline",
        )

        right_hover_bodies = [
            body
            for sels, body in css_rules
            if "#panelRight .panel-button:hover" in sels
        ]
        self.assertTrue(
            right_hover_bodies,
            "Missing #panelRight .panel-button:hover rule in themes/custom-overrides.css",
        )
        for body in right_hover_bodies:
            m_bg = re.search(r"background-color\s*:([^;]+);", body)
            if m_bg is not None:
                self.assertRegex(
                    m_bg.group(1).strip(),
                    r"^transparent\s*!important$",
                    "#panelRight .panel-button:hover must keep background-color transparent !important",
                )
        self.assertTrue(
            any(
                re.search(r"background-color\s*:\s*transparent\s*!important\s*;", b)
                for b in right_hover_bodies
            ),
            "#panelRight .panel-button:hover must explicitly clear nested hover background",
        )

        for pill_cls in (".screen-sharing-indicator", ".screen-recording-indicator"):
            pill_bodies = [
                body
                for sels, body in css_rules
                if any(sel.endswith(pill_cls) for sel in sels)
            ]
            self.assertTrue(
                pill_bodies,
                f"Missing preserved privacy warning pill rule for {pill_cls}",
            )
            self.assertTrue(
                any(re.search(r"background-color\s*:\s*rgba\([^)]+\)\s*!important\s*;", b) for b in pill_bodies),
                f"Privacy warning pill {pill_cls} must keep explicit warning background-color",
            )

        try:
            import gi

            gi.require_version("GLib", "2.0")
            from gi.repository import GLib
        except (ImportError, ValueError):
            self.skipTest("PyGObject GLib unavailable for Blur my Shell pipeline verification")

        self.assertIn("shell/extensions/blur-my-shell", sections)
        bms = dict(sections["shell/extensions/blur-my-shell"])
        self.assertIn("pipelines", bms)
        variant = GLib.Variant.parse(
            GLib.VariantType.new("a{sa{sv}}"), bms["pipelines"], None, None
        )
        self.assertEqual(variant.print_(False), bms["pipelines"])

        # Enforce exact single-wrapped GVariant child types across EVERY pipeline:
        # PyGObject .unpack() recursively strips nested 'v' wrappers, masking <<{...}>>
        # double-wrapping that crashes Blur my Shell's GJS unpack_pipelines().
        for idx in range(variant.n_children()):
            p_entry = variant.get_child_value(idx)
            p_id = p_entry.get_child_value(0).get_string()
            p_dict = p_entry.get_child_value(1)
            effects_av = p_dict.lookup_value("effects", None)
            self.assertIsNotNone(effects_av, f"Pipeline {p_id!r} missing effects array")
            self.assertEqual(
                effects_av.get_type_string(),
                "av",
                f"Pipeline {p_id!r} effects must have GVariant type 'av'",
            )
            for eff_idx in range(effects_av.n_children()):
                eff_box = effects_av.get_child_value(eff_idx)
                eff_inner = eff_box.get_variant()
                self.assertEqual(
                    eff_inner.get_type_string(),
                    "a{sv}",
                    f"Pipeline {p_id!r} effect[{eff_idx}] must be single-wrapped 'a{{sv}}', "
                    f"got {eff_inner.get_type_string()!r}",
                )
                params_dict = eff_inner.lookup_value("params", None)
                if params_dict is not None:
                    self.assertEqual(
                        params_dict.get_type_string(),
                        "a{sv}",
                        f"Pipeline {p_id!r} effect[{eff_idx}].params must be 'a{{sv}}'",
                    )
                    for param_idx in range(params_dict.n_children()):
                        param_entry = params_dict.get_child_value(param_idx)
                        param_key = param_entry.get_child_value(0).get_string()
                        param_val = param_entry.get_child_value(1).get_variant()
                        self.assertNotEqual(
                            param_val.get_type_string(),
                            "v",
                            f"Pipeline {p_id!r} effect[{eff_idx}].params[{param_key!r}] "
                            "must not be double-wrapped in 'v'",
                        )

        pipelines = variant.unpack()

        self.assertIn("pipeline_liquid_glass_menu", pipelines)
        menu_effects = pipelines["pipeline_liquid_glass_menu"]["effects"]
        menu_types = [eff["type"] for eff in menu_effects]
        self.assertEqual(menu_types, ["adaptive_brightness", "luminosity", "refraction"])
        self.assertNotIn("noise", menu_types)

        for css_path, css_text in (
            (kimpanel_css_path, kimpanel_css_text),
            (overrides_path, overrides_text),
        ):
            k_no_comments = re.sub(r"/\*.*?\*/", "", css_text, flags=re.S)
            k_blurred = [
                m.group(1)
                for m in re.finditer(
                    r"\.bms-popup-blurred\.popup-menu-content\.kimpanel-popup-content\s*\{([^{}]+)\}",
                    k_no_comments,
                )
            ]
            self.assertTrue(
                k_blurred,
                f"Missing blurred Kimpanel popup rule in {css_path}",
            )
            self.assertRegex(
                k_blurred[0],
                r"background-color\s*:\s*transparent\s*!important\s*;",
                f"Blurred Kimpanel popup in {css_path} must keep background-color transparent !important so BMS specular rim is unobstructed",
            )

        menu_adapt = menu_effects[0]["params"]
        self.assertIs(menu_adapt["auto"], True)
        self.assertIs(type(menu_adapt["mode"]), int)
        self.assertEqual(menu_adapt["mode"], 0)
        self.assertEqual(menu_adapt["min_brightness"], 0.0)
        self.assertLessEqual(menu_adapt["max_brightness"], 0.26)

        menu_refr = menu_effects[2]["params"]
        self.assertGreater(menu_refr["edge_shadow"], 0.0)
        self.assertLessEqual(menu_refr["edge_shadow"], 0.4)
        self.assertLessEqual(menu_refr["rim_width"], 1.35)
        self.assertGreaterEqual(menu_refr["tint"], 0.20)
        self.assertGreater(menu_refr["refraction_style"], 0.5)
        self.assertEqual(menu_refr["fresnel_angle"], -45.0)

        self.assertIn("pipeline_liquid_glass_dock", pipelines)
        dock_effects = pipelines["pipeline_liquid_glass_dock"]["effects"]
        dock_types = [eff["type"] for eff in dock_effects]
        self.assertEqual(dock_types, ["luminosity", "refraction"])
        self.assertNotIn("noise", dock_types)

        dock_refr = dock_effects[1]["params"]
        self.assertGreater(dock_refr["reach"], 24.0)
        self.assertEqual(dock_refr["edge_shadow"], 0.0)
        self.assertGreater(dock_refr["refraction_style"], 0.5)
        self.assertEqual(dock_refr["fresnel_angle"], -45.0)

    def test_wayland_cursor_and_apps_config(self) -> None:
        mod = load_desktopctl_module()
        cursor_pairs = mod._parse_env_d_file(
            REPO_ROOT / "configs" / "environment.d" / "20-cursor-theme.conf"
        )
        cursor_dict = dict(cursor_pairs)
        self.assertEqual(cursor_dict.get("XCURSOR_THEME"), "AnyaCursor")
        self.assertNotIn(
            "XCURSOR_SIZE",
            cursor_dict,
            "20-cursor-theme.conf must not hardcode XCURSOR_SIZE (breaks XWayland 2x cursor scaling)",
        )

        wayland_pairs = mod._parse_env_d_file(
            REPO_ROOT / "configs" / "environment.d" / "30-wayland-apps.conf"
        )
        wayland_dict = dict(wayland_pairs)
        self.assertEqual(wayland_dict.get("ELECTRON_OZONE_PLATFORM_HINT"), "auto")
        self.assertEqual(wayland_dict.get("MOZ_ENABLE_WAYLAND"), "1")

        chatgpt_path = REPO_ROOT / "configs" / "applications" / "chatgpt.desktop"
        chatgpt_desktop = chatgpt_path.read_text(encoding="utf-8")
        self.assertIn("TryExec=chatgpt", chatgpt_desktop)
        self.assertIn(
            "Exec=chatgpt --ozone-platform=wayland --enable-wayland-ime %U",
            chatgpt_desktop,
        )

        # If upstream system chatgpt.desktop is installed, verify non-Exec metadata hasn't drifted
        upstream_chatgpt = Path("/usr/share/applications/chatgpt.desktop")
        if upstream_chatgpt.is_file():
            def _parse_desktop(text: str) -> dict[str, str]:
                out: dict[str, str] = {}
                for ln in text.splitlines():
                    ln = ln.strip()
                    if not ln or ln.startswith("#") or ln.startswith("[") or "=" not in ln:
                        continue
                    k, v = ln.split("=", 1)
                    out[k.strip()] = v.strip()
                return out

            repo_meta = _parse_desktop(chatgpt_desktop)
            sys_meta = _parse_desktop(upstream_chatgpt.read_text(encoding="utf-8"))
            for key in ("Name", "Icon", "Type", "MimeType"):
                self.assertEqual(
                    repo_meta.get(key),
                    sys_meta.get(key),
                    f"chatgpt.desktop key {key!r} drifted from {upstream_chatgpt}",
                )

    def test_systemd_user_env_sync_and_sandbox_isolation(self) -> None:
        mod = load_desktopctl_module()
        with tempfile.TemporaryDirectory(prefix="desktopctl-envsync-") as td:
            sandbox = Path(td).resolve()

            # 1. Sandbox apply and dry-run must NEVER invoke systemctl / dbus-update-activation-environment
            recorded_sandbox_cmds: list[list[str]] = []
            orig_run_cmd = mod.run_cmd

            def spy_run_cmd(cmd: list[str], *args, **kwargs):
                recorded_sandbox_cmds.append(list(cmd))
                return orig_run_cmd(cmd, *args, **kwargs)

            with (
                contextlib.redirect_stdout(io.StringIO()),
                mock.patch.object(mod, "run_cmd", side_effect=spy_run_cmd),
            ):
                rc1 = mod.apply_desktop(
                    target_home=sandbox,
                    is_sandbox=True,
                    dry_run=False,
                    with_monitors=False,
                    no_dconf=True,
                    force_dconf=False,
                    no_reload=False,
                )
                rc2 = mod.apply_desktop(
                    target_home=sandbox,
                    is_sandbox=False,
                    dry_run=True,
                    with_monitors=False,
                    no_dconf=True,
                    force_dconf=False,
                    no_reload=False,
                )
            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)
            forbidden_bins = {"systemctl", "dbus-update-activation-environment"}
            leaked = [c for c in recorded_sandbox_cmds if c and c[0] in forbidden_bins]
            self.assertEqual(leaked, [], f"Sandbox/dry-run leaked live env commands: {leaked}")

            # 2. Live _sync_systemd_user_env clears XCURSOR_SIZE and sets tracked cursor/Wayland env vars
            live_cmds: list[list[str]] = []
            fake_ok = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

            def mock_live_run(cmd: list[str], *args, **kwargs):
                live_cmds.append(list(cmd))
                return fake_ok

            with (
                contextlib.redirect_stdout(io.StringIO()),
                mock.patch.object(mod.shutil, "which", side_effect=lambda b: f"/usr/bin/{b}"),
                mock.patch.object(mod, "run_cmd", side_effect=mock_live_run),
            ):
                mod._sync_systemd_user_env(sandbox)

            self.assertIn(["systemctl", "--user", "daemon-reload"], live_cmds)
            self.assertIn(["systemctl", "--user", "unset-environment", "XCURSOR_SIZE"], live_cmds)
            self.assertLess(
                live_cmds.index(["systemctl", "--user", "daemon-reload"]),
                live_cmds.index(["systemctl", "--user", "unset-environment", "XCURSOR_SIZE"]),
            )
            expected_vars = [
                "XCURSOR_THEME=AnyaCursor",
                "ELECTRON_OZONE_PLATFORM_HINT=auto",
                "MOZ_ENABLE_WAYLAND=1",
            ]
            self.assertIn(["systemctl", "--user", "set-environment", *expected_vars], live_cmds)
            self.assertIn(
                ["dbus-update-activation-environment", "--systemd", *expected_vars],
                live_cmds,
            )

    def test_dry_run_leaves_sandbox_byte_identical(self) -> None:
        with tempfile.TemporaryDirectory(prefix="desktopctl-dryrun-") as td:
            sandbox = Path(td).resolve()
            (sandbox / ".config" / "gtk-4.0").mkdir(parents=True, exist_ok=True)
            (sandbox / ".config" / "gtk-4.0" / "gtk.css").write_text("/* keep */\n", encoding="utf-8")
            (sandbox / ".icons" / "default").mkdir(parents=True, exist_ok=True)
            (sandbox / ".icons" / "default" / "index.theme").write_text("[Icon Theme]\nInherits=Adwaita\n", encoding="utf-8")

            before = snapshot_tree_hashes(sandbox)
            res = run_desktopctl("apply", "--dry-run", "--target-home", str(sandbox), "--no-reload")
            self.assertEqual(res.returncode, 0, f"apply --dry-run failed:\n{res.stdout}\n{res.stderr}")
            self.assertIn("Would write", res.stdout)
            after = snapshot_tree_hashes(sandbox)
            self.assertEqual(before, after, "apply --dry-run mutated sandbox filesystem!")

    def test_capture_sandbox_no_leak(self) -> None:
        with tempfile.TemporaryDirectory(prefix="desktopctl-cap-") as td:
            sandbox = Path(td).resolve()
            # Pre-create kimpanel extension dir so apply deploys the overlay too
            (sandbox / ".local" / "share" / "gnome-shell" / "extensions" / "kimpanel@kde.org").mkdir(
                parents=True, exist_ok=True
            )
            res_apply = run_desktopctl("apply", "--target-home", str(sandbox), "--no-reload")
            self.assertEqual(res_apply.returncode, 0, res_apply.stderr)

            # Dry-run capture against sandbox must skip live session dconf and never leak live $HOME
            res_cap = run_desktopctl("capture", "--dry-run", "--target-home", str(sandbox))
            self.assertEqual(res_cap.returncode, 0, f"capture failed:\n{res_cap.stdout}\n{res_cap.stderr}")
            self.assertIn("Skipping live session dconf", res_cap.stdout)
            self.assertNotIn("dconf/gnome-desktop.dconf.in", res_cap.stdout)

            # diff against freshly applied sandbox must report zero drift (and skip live dconf)
            res_diff = run_desktopctl("diff", "--exit-code", "--target-home", str(sandbox))
            self.assertEqual(res_diff.returncode, 0, f"unexpected sandbox diff:\n{res_diff.stdout}")

    def test_tar_traversal_rejected(self) -> None:
        mod = load_desktopctl_module()
        with tempfile.TemporaryDirectory(prefix="desktopctl-tar-") as td:
            td_path = Path(td).resolve()
            bad_tar = td_path / "evil.tar.gz"
            with tarfile.open(bad_tar, "w:gz") as tf:
                info = tarfile.TarInfo(name="../escape.txt")
                payload = b"pwned"
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))

            with tarfile.open(bad_tar, "r:gz") as tf:
                with self.assertRaises(ValueError):
                    mod.validate_tar_members(tf, td_path / "out")

    def test_burn_my_windows_wechat_no_effect_profile(self) -> None:
        mod = load_desktopctl_module()
        tracked_repo_rels = {fm.repo_rel for fm in mod.TRACKED_FILES}
        profiles_to_check = (
            ("wechat-no-effect.conf", {"wechat", "wechatappex"}),
            ("smart-shot-no-effect.conf", {"io.github.ubuntu_gnome_desktop.smartshot", "smart-shot"}),
            ("vivid-no-effect.conf", {"vivid", "vivid-consumer-gnome", "io.github.ayasa520.vivid"}),
        )
        for fname, expected_apps in profiles_to_check:
            profile_path = REPO_ROOT / "configs" / "burn-my-windows" / "profiles" / fname
            self.assertTrue(profile_path.is_file(), f"Missing {profile_path}")
            self.assertIn(f"configs/burn-my-windows/profiles/{fname}", tracked_repo_rels)

            raw = profile_path.read_text(encoding="utf-8")
            self.assertIn("[burn-my-windows-profile]", raw)
            self.assertNotIn("-enable-effect=true", raw)

            try:
                import gi

                gi.require_version("GLib", "2.0")
                gi.require_version("Gio", "2.0")
                from gi.repository import GLib, Gio
            except (ImportError, ValueError):
                self.assertIn("profile-high-priority=true", raw)
                self.assertIn("fire-enable-effect=false", raw)
                continue

            kf = GLib.KeyFile()
            kf.load_from_data(raw, len(raw.encode("utf-8")), GLib.KeyFileFlags.NONE)
            self.assertTrue(kf.has_group("burn-my-windows-profile"))

            app_val = GLib.Variant.parse(
                None, kf.get_value("burn-my-windows-profile", "profile-app"), None, None
            ).unpack()
            apps = {item.strip().lower() for item in app_val.split("|")}
            for expected_app in expected_apps:
                self.assertIn(expected_app, apps)

            prio_val = GLib.Variant.parse(
                None,
                kf.get_value("burn-my-windows-profile", "profile-high-priority"),
                None,
                None,
            ).unpack()
            self.assertTrue(prio_val)

            fire_val = GLib.Variant.parse(
                None,
                kf.get_value("burn-my-windows-profile", "fire-enable-effect"),
                None,
                None,
            ).unpack()
            self.assertFalse(fire_val)

            schema_dir = (
                Path.home()
                / ".local/share/gnome-shell/extensions/burn-my-windows@schneegans.github.com/schemas"
            )
            if schema_dir.is_dir():
                src = Gio.SettingsSchemaSource.new_from_directory(
                    str(schema_dir), Gio.SettingsSchemaSource.get_default(), False
                )
                schema = src.lookup("org.gnome.shell.extensions.burn-my-windows-profile", True)
                if schema is not None:
                    backend = Gio.keyfile_settings_backend_new(
                        str(profile_path), "/org/gnome/shell/extensions/", None
                    )
                    settings = Gio.Settings.new_full(schema, backend, None)
                    enabled = [
                        k
                        for k in schema.list_keys()
                        if k.endswith("-enable-effect") and settings.get_boolean(k)
                    ]
                    self.assertEqual(
                        enabled, [], f"Expected zero effects enabled in {fname}, got: {enabled}"
                    )

    def test_rollback_resets_added_keys(self) -> None:
        if not shutil.which("dbus-run-session") or not shutil.which("dconf"):
            self.skipTest("dbus-run-session or dconf unavailable")

        with tempfile.TemporaryDirectory(prefix="desktopctl-rollback-") as td:
            fake_home = Path(td).resolve()
            xdg_cfg = fake_home / ".config"
            xdg_run = fake_home / "run"
            xdg_cfg.mkdir(parents=True, exist_ok=True)
            xdg_run.mkdir(parents=True, exist_ok=True)
            os.chmod(xdg_run, 0o700)
            backup_path = xdg_cfg / "gnome-backups" / "gnome-20270101-000000.dconf"
            backup_path.parent.mkdir(parents=True, exist_ok=True)

            # Isolate HOME, XDG_CONFIG_HOME, and XDG_RUNTIME_DIR BEFORE dbus-run-session starts
            # so ca.desrt.dconf writes exclusively into the temp directory.
            iso_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("DBUS_SESSION_BUS_ADDRESS", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR", "DCONF_PROFILE")
            }
            iso_env["HOME"] = str(fake_home)
            iso_env["XDG_CONFIG_HOME"] = str(xdg_cfg)
            iso_env["XDG_RUNTIME_DIR"] = str(xdg_run)

            script = f"""
set -euo pipefail
dconf write /org/gnome/desktop/interface/gtk-theme "'Yaru'"
dconf dump /org/gnome/ > {str(backup_path)!r}
# Simulate apply adding a key that was previously at default (not in backup)
dconf write /org/gnome/desktop/interface/cursor-theme "'AnyaCursor'"
# 1. Verify desktopctl rollback resets the added key
{sys.executable!r} {str(DESKTOPCTL)!r} rollback {str(backup_path)!r}
val1="$(dconf read /org/gnome/desktop/interface/cursor-theme || true)"
theme1="$(dconf read /org/gnome/desktop/interface/gtk-theme || true)"
test -z "$val1"
test "$theme1" = "'Yaru'"
# 2. Verify standalone restore-gnome-default.sh also resets the added key
dconf write /org/gnome/desktop/interface/cursor-theme "'AnyaCursor'"
bash {str(REPO_ROOT / 'scripts/bin/restore-gnome-default.sh')!r} {str(backup_path)!r}
val2="$(dconf read /org/gnome/desktop/interface/cursor-theme || true)"
theme2="$(dconf read /org/gnome/desktop/interface/gtk-theme || true)"
test -z "$val2"
test "$theme2" = "'Yaru'"
echo "ROLLBACK_RESET_OK"
"""
            res = subprocess.run(
                ["dbus-run-session", "--", "bash", "-c", script],
                env=iso_env,
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(
                res.returncode,
                0,
                f"Isolated rollback reset test failed:\n{res.stdout}\n{res.stderr}",
            )
            self.assertIn("ROLLBACK_RESET_OK", res.stdout)

    def test_rollback_malformed_backup_preserves_live_state(self) -> None:
        if not shutil.which("dbus-run-session") or not shutil.which("dconf"):
            self.skipTest("dbus-run-session or dconf unavailable")

        with tempfile.TemporaryDirectory(prefix="desktopctl-malformed-rb-") as td:
            fake_home = Path(td).resolve()
            xdg_cfg = fake_home / ".config"
            xdg_run = fake_home / "run"
            bdir = xdg_cfg / "gnome-backups"
            bdir.mkdir(parents=True, exist_ok=True)
            xdg_run.mkdir(parents=True, exist_ok=True)
            os.chmod(xdg_run, 0o700)

            valid_snap = bdir / "gnome-20270101-120000.dconf"
            pre_rb_snap = bdir / "pre-rollback-20270101-130000.dconf"
            trunc_snap = bdir / "truncated.dconf"
            unquoted_snap = bdir / "unquoted.dconf"

            valid_snap.write_text("[desktop/interface]\ngtk-theme='Yaru'\n", encoding="utf-8")
            pre_rb_snap.write_text("[desktop/interface]\ngtk-theme='WrongPreRollback'\n", encoding="utf-8")
            trunc_snap.write_text("[desktop/wm/keybindings]\nclose=['<Super>q\n", encoding="utf-8")
            unquoted_snap.write_text("[desktop/interface]\ngtk-theme=Yaru\n", encoding="utf-8")

            iso_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("DBUS_SESSION_BUS_ADDRESS", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR", "DCONF_PROFILE")
            }
            iso_env["HOME"] = str(fake_home)
            iso_env["XDG_CONFIG_HOME"] = str(xdg_cfg)
            iso_env["XDG_RUNTIME_DIR"] = str(xdg_run)

            script = f"""
set -euo pipefail
dconf write /org/gnome/desktop/wm/keybindings/close "['<Alt>F4']"
dconf write /org/gnome/desktop/background/picture-uri "'file:///wallpaper.png'"

# 1. Truncated & unquoted backups must fail in BOTH desktopctl rollback and restore-gnome-default.sh
for bad in {str(trunc_snap)!r} {str(unquoted_snap)!r}; do
  if {sys.executable!r} {str(DESKTOPCTL)!r} rollback "$bad" >/dev/null 2>&1; then
    echo "FAIL: desktopctl accepted malformed $bad" >&2; exit 1
  fi
  if bash {str(REPO_ROOT / 'scripts/bin/restore-gnome-default.sh')!r} "$bad" >/dev/null 2>&1; then
    echo "FAIL: restore-gnome-default.sh accepted malformed $bad" >&2; exit 1
  fi
done

# 2. Seeded keys MUST survive untouched after rejected rollbacks
test "$(dconf read /org/gnome/desktop/wm/keybindings/close)" = "['<Alt>F4']"
test "$(dconf read /org/gnome/desktop/background/picture-uri)" = "'file:///wallpaper.png'"

# 3. Default rollback (no explicit arg) MUST pick gnome-*.dconf, NOT pre-rollback-*.dconf
{sys.executable!r} {str(DESKTOPCTL)!r} rollback
test "$(dconf read /org/gnome/desktop/interface/gtk-theme)" = "'Yaru'"
echo "MALFORMED_AND_DEFAULT_OK"
"""
            res = subprocess.run(
                ["dbus-run-session", "--", "bash", "-c", script],
                env=iso_env,
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(
                res.returncode,
                0,
                f"Malformed backup safety test failed:\n{res.stdout}\n{res.stderr}",
            )
            self.assertIn("MALFORMED_AND_DEFAULT_OK", res.stdout)

    def test_reverse_deployment_coverage(self) -> None:
        mod = load_desktopctl_module()
        manifest = json.loads(
            (REPO_ROOT / "manifest" / "components.json").read_text(encoding="utf-8")
        )

        covered_rels: set[str] = set()

        for fm in mod.TRACKED_FILES:
            covered_rels.add(fm.repo_rel)
            if not fm.optional_in_live:
                self.assertTrue(
                    (REPO_ROOT / fm.repo_rel).is_file(),
                    f"Missing tracked repo file: {fm.repo_rel}",
                )

        for repo_dir_rel, _ in mod.TRACKED_DIRS:
            repo_dir = REPO_ROOT / repo_dir_rel
            self.assertTrue(repo_dir.is_dir(), f"Missing tracked repo directory: {repo_dir_rel}")
            for dirpath, dirnames, filenames in os.walk(repo_dir):
                dirnames[:] = [d for d in dirnames if d != "__pycache__"]
                for fname in filenames:
                    fpath = Path(dirpath) / fname
                    if fpath.suffix.lower() in {".pyc", ".pyo"} or mod.is_forbidden_name(fpath):
                        continue
                    covered_rels.add(fpath.relative_to(REPO_ROOT).as_posix())

        for fname in mod.KIMPANEL_OVERLAY_FILES:
            rel = f"extensions/overlays/{mod.KIMPANEL_UUID}/{fname}"
            self.assertTrue((REPO_ROOT / rel).is_file(), f"Missing Kimpanel overlay file: {rel}")
            covered_rels.add(rel)

        for uuid, files in mod.LOCAL_EXTENSIONS:
            for fname in files:
                rel = f"extensions/local/{uuid}/{fname}"
                self.assertTrue(
                    (REPO_ROOT / rel).is_file(), f"Missing local extension file: {rel}"
                )
                covered_rels.add(rel)

        # Manifest-to-desktopctl alignment
        self.assertEqual(
            {u for u, _ in mod.LOCAL_EXTENSIONS},
            {e["uuid"] for e in manifest["extensions"] if e.get("source") == "local"},
            "LOCAL_EXTENSIONS in bin/desktopctl drifted from local extensions in manifest/components.json",
        )
        self.assertEqual(
            {e["uuid"] for e in manifest["extensions"] if e.get("has_overlay")},
            {mod.KIMPANEL_UUID},
            "Overlay extensions in manifest/components.json drifted from KIMPANEL_UUID in bin/desktopctl",
        )

        # Explicit special-handled repo files (templated/archived/optional/repo-only)
        covered_rels.update(
            {
                mod.MONITORS_REPO_REL,
                mod.DCONF_TEMPLATE_PATH.relative_to(REPO_ROOT).as_posix(),
                mod.CURSOR_ARCHIVE_PATH.relative_to(REPO_ROOT).as_posix(),
                mod.CURSOR_SHA256_PATH.relative_to(REPO_ROOT).as_posix(),
                "themes/custom-overrides.css",
            }
        )

        uncovered: list[str] = []
        for root_name in ("configs", "scripts", "extensions", "themes", "dconf", "assets"):
            root_dir = REPO_ROOT / root_name
            self.assertTrue(root_dir.is_dir(), f"Missing deployable root directory: {root_name}")
            for dirpath, dirnames, filenames in os.walk(root_dir):
                dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
                for fname in sorted(filenames):
                    fpath = Path(dirpath) / fname
                    if fpath.suffix.lower() in {".pyc", ".pyo"} or mod.is_forbidden_name(fpath):
                        continue
                    rel = fpath.relative_to(REPO_ROOT).as_posix()
                    if rel not in covered_rels:
                        uncovered.append(rel)

        self.assertEqual(
            uncovered,
            [],
            "Unregistered deployable files found on disk. Register new files in bin/desktopctl "
            "(TRACKED_FILES, TRACKED_DIRS, LOCAL_EXTENSIONS, or KIMPANEL_OVERLAY_FILES) or "
            f"explicitly account for them in test_reverse_deployment_coverage: {uncovered}",
        )

    def test_cli_bootstrap_help_matches_manifest_extension_count(self) -> None:
        ext_count = len(
            json.loads(
                (REPO_ROOT / "manifest" / "components.json").read_text(encoding="utf-8")
            )["extensions"]
        )
        expected_label = f"{ext_count} extensions"

        res_boot = run_desktopctl("bootstrap", "--help")
        self.assertEqual(
            res_boot.returncode,
            0,
            f"bootstrap --help failed:\n{res_boot.stdout}\n{res_boot.stderr}",
        )
        self.assertIn(expected_label, re.sub(r"\s+", " ", res_boot.stdout))

        res_top = run_desktopctl("--help")
        self.assertEqual(
            res_top.returncode,
            0,
            f"--help failed:\n{res_top.stdout}\n{res_top.stderr}",
        )
        self.assertIn(expected_label, re.sub(r"\s+", " ", res_top.stdout))

    def test_shell_scripts_and_gschemas_valid(self) -> None:
        if shutil.which("bash"):
            for script_path in (
                REPO_ROOT / "scripts" / "bin" / "restore-gnome-default.sh",
                REPO_ROOT / "scripts" / "bin" / "vivid-producer",
                REPO_ROOT / "scripts" / "bin" / "vivid-open-ui",
                REPO_ROOT / "configs" / "bash" / "liquid-terminal.sh",
            ):
                self.assertTrue(script_path.is_file(), f"Missing {script_path}")
                res = subprocess.run(
                    ["bash", "-n", str(script_path)],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(
                    res.returncode,
                    0,
                    f"bash -n failed for {script_path}:\n{res.stdout}\n{res.stderr}",
                )

        if shutil.which("glib-compile-schemas"):
            local_ext_root = REPO_ROOT / "extensions" / "local"
            schema_dirs = sorted(
                p for p in local_ext_root.rglob("schemas") if p.is_dir()
            )
            self.assertGreater(
                len(schema_dirs),
                0,
                f"Expected at least one schemas directory under {local_ext_root}",
            )
            for schema_dir in schema_dirs:
                xml_files = sorted(schema_dir.glob("*.gschema.xml"))
                self.assertGreater(
                    len(xml_files),
                    0,
                    f"Expected at least one *.gschema.xml file in {schema_dir}",
                )
                res = subprocess.run(
                    ["glib-compile-schemas", "--strict", "--dry-run", str(schema_dir)],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(
                    res.returncode,
                    0,
                    f"glib-compile-schemas failed for {schema_dir}:\n{res.stdout}\n{res.stderr}",
                )

    @staticmethod
    def _find_pygobject_ast_violations(source: str, label: str) -> list[str]:
        tree = ast.parse(source, filename=label)
        violations: list[str] = []
        for node in ast.walk(tree):
            lineno = getattr(node, "lineno", "?")
            if isinstance(node, ast.Attribute) and node.attr in {
                "append_cairo",
                "append_scaled_texture",
            }:
                tag = (
                    "[pygobject/gi-cairo-absent]"
                    if node.attr == "append_cairo"
                    else "[gtk4/wayland-fractional-gsk-and-2x-redact]"
                )
                violations.append(f"{label}:{lineno}: banned .{node.attr} access ({tag})")
            if isinstance(node, ast.Name) and node.id == "PangoCairo":
                violations.append(
                    f"{label}:{lineno}: banned PangoCairo reference ([pygobject/gi-cairo-absent])"
                )
            if isinstance(node, ast.Attribute) and node.attr == "PangoCairo":
                violations.append(
                    f"{label}:{lineno}: banned PangoCairo attribute ([pygobject/gi-cairo-absent])"
                )
            if isinstance(node, ast.alias) and (
                "PangoCairo" in node.name
                or (node.asname is not None and "PangoCairo" in node.asname)
            ):
                violations.append(
                    f"{label}:{lineno}: banned PangoCairo import ([pygobject/gi-cairo-absent])"
                )
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr.startswith("init")
                and isinstance(node.func.value, ast.Call)
            ):
                ctor_expr = ast.unparse(node.func.value.func)
                if any(ctor_expr.endswith(t) for t in ("RoundedRect", "Rect", "Point")):
                    violations.append(
                        f"{label}:{lineno}: banned chained {ctor_expr}().{node.func.attr}(...) "
                        "([pygobject/gsk-plain-struct-uaf])"
                    )
        return violations

    def test_python_ast_bans_known_pygobject_crash_patterns(self) -> None:
        smart_shot_lib_files = sorted(
            (REPO_ROOT / "scripts" / "lib" / "smart_shot").glob("*.py")
        )
        self.assertGreater(
            len(smart_shot_lib_files),
            0,
            "Expected Python modules under scripts/lib/smart_shot/",
        )

        gui_runtime_files = [
            REPO_ROOT / "scripts" / "bin" / "smart-shot",
            REPO_ROOT / "scripts" / "bin" / "wechat-smart-launch",
            *smart_shot_lib_files,
        ]
        all_python_files = [
            REPO_ROOT / "bin" / "desktopctl",
            *gui_runtime_files,
        ]
        audit_script = (
            REPO_ROOT
            / ".agents"
            / "skills"
            / "desktop-health-audit"
            / "scripts"
            / "collect_audit_metrics.py"
        )
        if audit_script.is_file():
            all_python_files.append(audit_script)

        sources: dict[Path, str] = {}
        for py_path in all_python_files:
            self.assertTrue(py_path.is_file(), f"Missing Python source: {py_path}")
            source = py_path.read_text(encoding="utf-8")
            ast.parse(source, filename=str(py_path))
            sources[py_path] = source

        violations: list[str] = []
        for py_path in gui_runtime_files:
            rel = py_path.relative_to(REPO_ROOT).as_posix()
            violations.extend(self._find_pygobject_ast_violations(sources[py_path], rel))

        self.assertEqual(
            violations,
            [],
            "Banned PyGObject crash patterns detected:\n" + "\n".join(violations),
        )

        # Negative and positive fixture assertions to prove guardrail catches real regressions
        bad_fixture = (
            "from gi.repository import Graphene, Gsk, PangoCairo as PC\n"
            "def f(snapshot, rect, tex):\n"
            "    snapshot.append_cairo(rect)\n"
            "    snapshot.append_scaled_texture(tex, 0, rect)\n"
            "    rr = Gsk.RoundedRect().init_from_rect(rect, 4.0)\n"
            "    r = Graphene.Rect().init(0, 0, 10, 10)\n"
            "    p = Graphene.Point().init(1, 2)\n"
            "    return rr, r, p, PC\n"
        )
        bad_hits = self._find_pygobject_ast_violations(bad_fixture, "fixture_bad.py")
        joined_hits = "\n".join(bad_hits)
        self.assertIn("append_cairo", joined_hits)
        self.assertIn("append_scaled_texture", joined_hits)
        self.assertIn("PangoCairo", joined_hits)
        self.assertIn("Gsk.RoundedRect().init_from_rect", joined_hits)
        self.assertIn("Graphene.Rect().init", joined_hits)
        self.assertIn("Graphene.Point().init", joined_hits)

        good_fixture = (
            "from gi.repository import Graphene, Gsk\n"
            "def g(snapshot, rect, tex):\n"
            "    rr = Gsk.RoundedRect()\n"
            "    rr.init_from_rect(rect, 4.0)\n"
            "    r = Graphene.Rect()\n"
            "    r.init(0, 0, 10, 10)\n"
            "    p = Graphene.Point()\n"
            "    p.init(1, 2)\n"
            "    snapshot.append_texture(tex, rect)\n"
            "    return rr, r, p\n"
        )
        self.assertEqual(self._find_pygobject_ast_violations(good_fixture, "fixture_good.py"), [])

    def test_audit_collector_readonly_safety_and_redaction(self) -> None:
        collector_path = (
            REPO_ROOT
            / ".agents"
            / "skills"
            / "desktop-health-audit"
            / "scripts"
            / "collect_audit_metrics.py"
        )
        self.assertTrue(collector_path.is_file(), f"Missing {collector_path}")

        with tempfile.TemporaryDirectory(prefix="audit-collector-test-") as td:
            td_path = Path(td)
            base_clean_env = {
                k: v for k, v in os.environ.items() if not k.startswith("GIT_")
            }
            base_clean_env["PYTHONDONTWRITEBYTECODE"] = "1"

            # 1. Option-shaped --since, explicit empty --since=, and home-containing --since
            probe_path = td_path / "probe-option-injection"
            probe_sentinel = td_path / "existing-sentinel"
            probe_sentinel.write_text("sentinel-intact\n", encoding="utf-8")
            for bad_target in (probe_path, probe_sentinel):
                res_inj = subprocess.run(
                    [sys.executable, "-B", str(collector_path), f"--since=--output={bad_target}"],
                    cwd=str(REPO_ROOT),
                    env=base_clean_env,
                    text=True,
                    capture_output=True,
                    timeout=20,
                )
                self.assertEqual(res_inj.returncode, 2, "Collector must exit 2 on option-shaped --since")
            self.assertFalse(probe_path.exists(), "Option-shaped --since created a file!")
            self.assertEqual(
                probe_sentinel.read_text(encoding="utf-8"),
                "sentinel-intact\n",
                "Option-shaped --since modified or deleted an existing sentinel file!",
            )

            res_empty = subprocess.run(
                [sys.executable, "-B", str(collector_path), "--since="],
                cwd=str(REPO_ROOT),
                env=base_clean_env,
                text=True,
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(res_empty.returncode, 2, "Explicit empty --since= must fail closed")

            # Invalid --since containing $HOME must scrub home path in stderr diagnostic
            real_home = td_path / "real_home"
            real_home.mkdir()
            link_home = td_path / "link_home"
            link_home.symlink_to(real_home)
            home_err_env = {**base_clean_env, "HOME": str(link_home)}
            res_home_err = subprocess.run(
                [sys.executable, "-B", str(collector_path), f"--since={link_home}/badref"],
                cwd=str(REPO_ROOT),
                env=home_err_env,
                text=True,
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(res_home_err.returncode, 2)
            self.assertNotIn(str(link_home), res_home_err.stderr)
            self.assertNotIn(str(real_home.resolve()), res_home_err.stderr)
            self.assertIn("$HOME/badref", res_home_err.stderr)

            # 2. Default mode must report opt-in runtime checks as NOT_RUN
            res_def = subprocess.run(
                [sys.executable, "-B", str(collector_path)],
                cwd=str(REPO_ROOT),
                env=base_clean_env,
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(res_def.returncode, 0, res_def.stderr)
            data = json.loads(res_def.stdout)
            for opt_key in ("unittest", "desktopctl_status", "desktopctl_diff", "journal"):
                self.assertEqual(data["verification"][opt_key]["status"], "NOT_RUN")

            # 3. Module-level checks: OID regex, home scrubbing, escaping deprecations, failed git, isolated git
            loader = importlib.machinery.SourceFileLoader("audit_collector_under_test", str(collector_path))
            spec = importlib.util.spec_from_loader(loader.name, loader)
            assert spec is not None
            cmod = importlib.util.module_from_spec(spec)
            sys.modules[loader.name] = cmod
            loader.exec_module(cmod)

            # Intermediate-length OID (e.g. 50 hex chars) must be rejected; 40 and 64 accepted
            self.assertTrue(bool(cmod.HEX_OID_RE.fullmatch("a" * 40)))
            self.assertTrue(bool(cmod.HEX_OID_RE.fullmatch("a" * 64)))
            self.assertFalse(bool(cmod.HEX_OID_RE.fullmatch("a" * 50)))

            # Symlinked $HOME scrubbing (lexical and resolved spellings both redacted)
            with mock.patch.dict(os.environ, {"HOME": str(link_home)}):
                sample = f"lex={link_home}/a res={real_home.resolve()}/b"
                self.assertEqual(cmod.scrub_home(sample), "lex=$HOME/a res=$HOME/b")

            # classify_desktopctl_status table-driven classification contract
            status_cases = (
                (1, [], "FAIL"),
                (0, ["[MISS] foo"], "FAIL"),
                (0, ["[MISS] foo", "[WARN] bar"], "FAIL"),
                (0, ["[WARN] Could not inspect live dconf: bus error"], "FAIL"),
                (0, ["[WARN] smart-shot (bin_exec=True, unit=True, active=False)"], "DRIFT"),
                (0, ["[WARN] gtk-4.0/gtk.css absent (FOUND $HOME/.config/gtk-4.0/gtk.css)"], "DRIFT"),
                (
                    0,
                    ["[WARN] $HOME/.local/share/fonts/windows (2 font files; core msyh/segoeui/consola=False)"],
                    "DRIFT",
                ),
                (0, ["[WARN] unknown warning"], "DRIFT"),
                (0, ["[DIFF] configs/fcitx5/config"], "DRIFT"),
                (0, [], "PASS"),
            )
            for rc_val, lines_val, expected_status in status_cases:
                with self.subTest(rc=rc_val, non_ok=lines_val):
                    self.assertEqual(
                        cmod.classify_desktopctl_status(rc_val, lines_val),
                        expected_status,
                    )

            # dedup_journal keeps newest unique entries in chronological order without mutating input
            journal_lines = [
                "t1 host u[1]: A",
                "t2 host u[1]: B",
                "t3 host u[1]: A",
                "t4 host u[1]: C",
            ]
            journal_orig = list(journal_lines)
            self.assertEqual(
                cmod.dedup_journal(journal_lines, 3),
                ["t2 host u[1]: B", "t3 host u[1]: A", "t4 host u[1]: C"],
            )
            self.assertEqual(
                cmod.dedup_journal(journal_lines, 2),
                ["t3 host u[1]: A", "t4 host u[1]: C"],
            )
            self.assertEqual(cmod.dedup_journal(journal_lines, 0), [])
            self.assertEqual(cmod.dedup_journal(journal_lines, -1), [])
            self.assertEqual(journal_lines, journal_orig)

            with mock.patch.dict(os.environ, {"HOME": str(link_home)}):
                noisy_journal = [
                    "-- Boot 0123456789abcdef",
                    "   ",
                    f"t1 host u[1]: failed reading {link_home}/cfg",
                    "-- No entries --",
                    f"t2 host u[1]: failed reading {real_home.resolve()}/cfg",
                ]
                self.assertEqual(
                    cmod.dedup_journal(noisy_journal, 5),
                    ["t2 host u[1]: failed reading $HOME/cfg"],
                )

            # Extensionless ownership + path traversal & escaping-symlink rejection
            fake_root = td_path / "fake_repo"
            (fake_root / "scripts" / "bin").mkdir(parents=True)
            (fake_root / "scripts" / "bin" / "smart-shot").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            outside_file = td_path / "outside.py"
            outside_file.write_text("# outside\n", encoding="utf-8")
            esc_link = fake_root / "esc_link.py"
            esc_link.symlink_to(outside_file)
            fake_out = (
                f"test_x ... {fake_root / 'scripts/bin/smart-shot'}:42: DeprecationWarning: extless warn\n"
                f"{fake_root}/../outside.py:7: DeprecationWarning: abs traversal warn\n"
                "../outside.py:8: DeprecationWarning: rel traversal warn\n"
                f"{esc_link}:9: DeprecationWarning: symlink escape warn\n"
                "/usr/lib/python3/dist-packages/gi/events.py:803: DeprecationWarning: gi warn\n"
            )
            proj_w, ext_w = cmod.parse_deprecations(fake_out, fake_root)
            self.assertEqual(proj_w, ["scripts/bin/smart-shot:42: DeprecationWarning: extless warn"])
            self.assertEqual(len(ext_w), 4)

            # Failed git status must yield dirty_count=None and status="ERROR", and run_git must set GIT_NO_LAZY_FETCH=1
            recorded_envs: list[dict[str, str] | None] = []

            def fake_run_cmd(cmd, *, timeout=30, py_env=False, extra_env=None, cwd=None):
                recorded_envs.append(extra_env)
                if "status" in cmd:
                    return 128, "", "fatal: simulated git status failure"
                return 0, "main\n", ""

            with mock.patch.object(cmod, "run_cmd", side_effect=fake_run_cmd):
                failed_bl = cmod.collect_git_baseline(None, 5)
            self.assertEqual(failed_bl["status"], "ERROR")
            self.assertIsNone(failed_bl["dirty_count"])
            self.assertTrue(any("status:" in e for e in failed_bl["git_errors"]))
            self.assertTrue(
                all(
                    e is not None and e.get("GIT_OPTIONAL_LOCKS") == "0" and e.get("GIT_NO_LAZY_FETCH") == "1"
                    for e in recorded_envs
                )
            )

            # Isolated temporary Git repository fixture with outer disposable repo & sentinel protection
            if shutil.which("git"):
                git_iso_env = {
                    **base_clean_env,
                    "HOME": str(real_home),
                    "GIT_CONFIG_GLOBAL": "/dev/null",
                    "GIT_CONFIG_NOSYSTEM": "1",
                }
                # Outer disposable repo simulating inherited GIT_DIR / GIT_INDEX_FILE pollution
                outer_repo = td_path / "outer_repo"
                outer_repo.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=outer_repo, env=git_iso_env, check=True)
                subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=outer_repo, env=git_iso_env, check=True)
                subprocess.run(["git", "config", "user.name", "Test"], cwd=outer_repo, env=git_iso_env, check=True)
                outer_sentinel = outer_repo / "sentinel.txt"
                outer_sentinel.write_text("keep-me\n", encoding="utf-8")
                subprocess.run(["git", "add", "sentinel.txt"], cwd=outer_repo, env=git_iso_env, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "outer"], cwd=outer_repo, env=git_iso_env, check=True)
                outer_idx = outer_repo / ".git" / "index"
                outer_idx_before = outer_idx.read_bytes()
                outer_mtime_before = outer_idx.stat().st_mtime_ns
                outer_cfg_before = (outer_repo / ".git" / "config").read_bytes()

                # Simulate polluted inherited GIT_* env pointing at outer_repo, then strip GIT_* inside fixture
                with mock.patch.dict(
                    os.environ,
                    {
                        "GIT_DIR": str(outer_repo / ".git"),
                        "GIT_WORK_TREE": str(outer_repo),
                        "GIT_INDEX_FILE": str(outer_idx),
                    },
                ):
                    inner_iso_env = {
                        **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
                        "PYTHONDONTWRITEBYTECODE": "1",
                        "HOME": str(real_home),
                        "GIT_CONFIG_GLOBAL": "/dev/null",
                        "GIT_CONFIG_NOSYSTEM": "1",
                    }
                    repo_tmp = td_path / "repo"
                    repo_tmp.mkdir()
                    subprocess.run(["git", "init", "-q"], cwd=repo_tmp, env=inner_iso_env, check=True)
                    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo_tmp, env=inner_iso_env, check=True)
                    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_tmp, env=inner_iso_env, check=True)
                    tracked = repo_tmp / "file.txt"
                    tracked.write_text("v1\n", encoding="utf-8")
                    subprocess.run(["git", "add", "file.txt"], cwd=repo_tmp, env=inner_iso_env, check=True)
                    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_tmp, env=inner_iso_env, check=True)
                    os.utime(tracked, (1_700_000_000, 1_700_000_000))
                    idx = repo_tmp / ".git" / "index"
                    before_bytes = idx.read_bytes()
                    before_mtime = idx.stat().st_mtime_ns

                    with mock.patch.dict(os.environ, inner_iso_env, clear=True):
                        bl = cmod.collect_git_baseline(None, 5, cwd=repo_tmp)
                        self.assertEqual(bl["status"], "OK")
                        self.assertEqual(bl["dirty_count"], 0)
                        self.assertEqual(idx.read_bytes(), before_bytes)
                        self.assertEqual(idx.stat().st_mtime_ns, before_mtime)
                        with self.assertRaises(ValueError):
                            cmod.collect_git_baseline(f"--output={td_path / 'evil.txt'}", 5, cwd=repo_tmp)
                        self.assertFalse((td_path / "evil.txt").exists())

                self.assertEqual(outer_sentinel.read_text(encoding="utf-8"), "keep-me\n")
                self.assertEqual(outer_idx.read_bytes(), outer_idx_before)
                self.assertEqual(outer_idx.stat().st_mtime_ns, outer_mtime_before)
                self.assertEqual((outer_repo / ".git" / "config").read_bytes(), outer_cfg_before)

    def test_kimpanel_pango_markup_light_foregrounds(self) -> None:
        """Kimpanel inline Pango foregrounds must stay light for dark Liquid Glass popups.

        kimpanel@kde.org/panel.js overrides St/Clutter CSS via inline Pango
        `<span foreground="...">` markup inside setLookupTableCursor(), so dark
        colors like #1e293b render candidates unreadable on dark glass panels.
        """
        panel_path = REPO_ROOT / "extensions" / "overlays" / "kimpanel@kde.org" / "panel.js"
        self.assertTrue(panel_path.is_file(), f"Missing {panel_path}")
        src = panel_path.read_text(encoding="utf-8")

        start = src.find("setLookupTableCursor(")
        self.assertNotEqual(start, -1, "Missing setLookupTableCursor() in kimpanel panel.js")
        open_brace = src.find("{", start)
        self.assertNotEqual(open_brace, -1, "Missing opening brace for setLookupTableCursor()")
        depth = 0
        end = -1
        for idx in range(open_brace, len(src)):
            ch = src[idx]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = idx + 1
                    break
        self.assertGreater(end, open_brace, "Unterminated setLookupTableCursor() block")
        block = src[start:end].lower()

        for expected_color in ("#f8fafc", "#cbd5e1", "#dbeafe", "#ffffff"):
            self.assertIn(
                expected_color,
                block,
                f"Expected light Pango color {expected_color} in setLookupTableCursor()",
            )
        self.assertNotIn(
            "#1e293b",
            block,
            "Dark foreground #1e293b must not appear in setLookupTableCursor()",
        )

    def test_fcitx5_shift_trigger_config_contract(self) -> None:
        """Fcitx5 Shift triggers must live under [Hotkey/TriggerKeys], never AltTriggerKeys.

        Fcitx5 ignores [Hotkey/AltTriggerKeys] whenever a new input context starts
        inactive (English), forcing Ctrl+Space in every newly opened application.
        """
        cfg_path = REPO_ROOT / "configs" / "fcitx5" / "config"
        self.assertTrue(cfg_path.is_file(), f"Missing {cfg_path}")

        sections: dict[str, dict[str, str]] = {}
        current_section: str | None = None
        for raw_line in cfg_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("[") and line.endswith("]"):
                current_section = line[1:-1].strip()
                sections.setdefault(current_section, {})
                continue
            if "=" in line and current_section is not None:
                key, val = line.split("=", 1)
                sections[current_section][key.strip()] = val.strip()

        self.assertIn("Hotkey/TriggerKeys", sections)
        trigger_vals = set(sections["Hotkey/TriggerKeys"].values())
        for expected_key in ("Shift_L", "Shift_R", "Control+space"):
            self.assertIn(
                expected_key,
                trigger_vals,
                f"Missing {expected_key!r} in [Hotkey/TriggerKeys]",
            )

        self.assertIn("Hotkey", sections)
        self.assertEqual(sections["Hotkey"].get("AltTriggerKeys"), "")
        self.assertEqual(sections["Hotkey"].get("ModifierOnlyKeyTimeout"), "250")

        self.assertIn("Behavior", sections)
        self.assertEqual(sections["Behavior"].get("ShareInputState"), "Program")

    def test_environment_d_path_override_sort_order(self) -> None:
        """Active PATH= assignments in configs/environment.d/ must live only in 999-*.conf.

        systemd-environment-d-generator evaluates all environment.d directories in
        a single filename-sorted pass, so Ubuntu's /usr/lib/environment.d/99-environment.conf
        and 990-snapd.conf overwrite PATH set by lower-numbered user files.
        """
        env_dir = REPO_ROOT / "configs" / "environment.d"
        self.assertTrue(env_dir.is_dir(), f"Missing {env_dir}")
        conf_files = sorted(env_dir.glob("*.conf"))
        self.assertGreater(len(conf_files), 0, "Expected *.conf files in configs/environment.d/")

        path_files: list[str] = []
        for conf in conf_files:
            for raw_line in conf.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if re.match(r"^(?:export\s+)?PATH\s*=", line):
                    path_files.append(conf.name)
                    self.assertTrue(
                        conf.name.startswith("999-"),
                        f"Active PATH= assignment in {conf.name} must live in a 999-*.conf file",
                    )

        self.assertGreater(
            len(path_files),
            0,
            "Expected at least one 999-*.conf file defining PATH= in configs/environment.d/",
        )

    def test_smart_screenshot_extension_uses_main_activate_window(self) -> None:
        """SmartShot extension must activate via Main.activateWindow(), never raw win.activate().

        Calling metaWindow.activate(ts) from an Overview-enabled keybinding leaves
        GNOME Shell Overview open holding the input grab.
        """
        ext_path = (
            REPO_ROOT
            / "extensions"
            / "local"
            / "smart-screenshot@ubuntu-gnome-desktop"
            / "extension.js"
        )
        self.assertTrue(ext_path.is_file(), f"Missing {ext_path}")
        src = ext_path.read_text(encoding="utf-8")

        self.assertIn("Main.activateWindow(", src)
        self.assertIsNone(
            re.search(r"\b(?:win|metaWindow|meta_window)\.activate\s*\(", src),
            "Raw win.activate() / metaWindow.activate() must not be used in smart-screenshot extension.js",
        )

    def test_wechat_desktop_template_contract(self) -> None:
        """wechat.desktop.in must disable StartupNotify and route Exec through wechat-smart-launch.

        Closing Linux WeChat to the tray leaves zero mapped windows; StartupNotify=true
        with direct /usr/bin/wechat execution stalls the cursor for ~15s instead of raising tray.
        """
        tmpl_path = REPO_ROOT / "configs" / "applications" / "wechat.desktop.in"
        self.assertTrue(tmpl_path.is_file(), f"Missing {tmpl_path}")

        kv: dict[str, str] = {}
        for raw_line in tmpl_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or line.startswith("[") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            kv[key.strip()] = val.strip()

        self.assertEqual(kv.get("StartupNotify"), "false")
        self.assertEqual(kv.get("Exec"), "__HOME__/.local/bin/wechat-smart-launch %U")

    def test_wechat_smart_launch_unit_behavior(self) -> None:
        """Sandboxed unit tests for scripts/bin/wechat-smart-launch (no live WeChat or D-Bus)."""
        try:
            import gi

            gi.require_version("Gio", "2.0")
            gi.require_version("GLib", "2.0")
            from gi.repository import GLib
        except (ImportError, ValueError):
            self.skipTest("PyGObject Gio/GLib unavailable for wechat-smart-launch unit tests")

        script_path = REPO_ROOT / "scripts" / "bin" / "wechat-smart-launch"
        self.assertTrue(script_path.is_file(), f"Missing {script_path}")

        loader = importlib.machinery.SourceFileLoader("wechat_smart_launch_under_test", str(script_path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        wmod = importlib.util.module_from_spec(spec)
        sys.modules[loader.name] = wmod
        loader.exec_module(wmod)

        # 1. POSIX ERE escaping escapes only POSIX ERE metacharacters (never '-' or '/')
        raw_path = r"/opt/my-app v1.0+test(a)[b]\c^$*?{}|~"
        escaped = wmod._escape_posix_ere(raw_path)
        self.assertEqual(escaped, r"/opt/my-app v1\.0\+test\(a\)\[b\]\\c\^\$\*\?\{\}\|~")
        self.assertNotIn(r"\-", escaped)
        self.assertNotIn(r"\/", escaped)

        # 2. Recursion guard rejects symlinks pointing back to wechat-smart-launch
        with tempfile.TemporaryDirectory(prefix="wechat-launch-test-") as td:
            td_path = Path(td)
            self_link = td_path / "wechat"
            self_link.symlink_to(script_path)

            self.assertTrue(wmod._is_self_executable(str(self_link)))
            self.assertTrue(wmod._is_self_executable(str(script_path)))
            self.assertTrue(wmod._is_self_executable("/tmp/fake/wechat-smart-launch"))

            with (
                mock.patch.object(wmod.shutil, "which", return_value=str(self_link)),
                mock.patch.object(wmod.os.path, "isfile", return_value=False),
            ):
                self.assertIsNone(wmod._resolve_wechat_binary())
                self.assertEqual(
                    wmod._candidate_wechat_paths(),
                    ("/usr/bin/wechat", "/opt/wechat/wechat"),
                )

            # Fallback to /usr/bin/wechat when PATH resolves to self symlink
            with (
                mock.patch.object(wmod.shutil, "which", return_value=str(self_link)),
                mock.patch.object(wmod.os.path, "isfile", side_effect=lambda p: p == "/usr/bin/wechat"),
                mock.patch.object(wmod.os, "access", side_effect=lambda p, m: p == "/usr/bin/wechat"),
            ):
                self.assertEqual(wmod._resolve_wechat_binary(), "/usr/bin/wechat")

            # Safe custom binary + symlink includes both lexical and realpath
            real_dir = td_path / "custom+dir (1)"
            real_dir.mkdir()
            real_bin = real_dir / "wechat-bin"
            real_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            os.chmod(real_bin, 0o755)
            custom_link = td_path / "wechat-custom"
            custom_link.symlink_to(real_bin)

            with mock.patch.object(wmod.shutil, "which", return_value=str(custom_link)):
                resolved = wmod._resolve_wechat_binary()
                self.assertEqual(resolved, str(custom_link))
                cands = wmod._candidate_wechat_paths(resolved)
                self.assertEqual(
                    cands,
                    (
                        "/usr/bin/wechat",
                        "/opt/wechat/wechat",
                        str(custom_link),
                        str(real_bin.resolve()),
                    ),
                )

            # main() refuses to execv a self-executable or missing binary
            with (
                mock.patch.object(wmod.sys, "argv", ["wechat-smart-launch"]),
                mock.patch.object(wmod, "_resolve_wechat_binary", return_value=str(self_link)),
                mock.patch.object(wmod, "is_wechat_running", return_value=False),
                mock.patch.object(wmod.os, "execv") as mock_execv,
                contextlib.redirect_stderr(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as cm:
                    wmod.main()
                self.assertEqual(cm.exception.code, 127)
                mock_execv.assert_not_called()

        # 3. is_wechat_running exit-code handling (0 -> True, 1 -> False, 2 -> False + stderr)
        recorded_cmds: list[list[str]] = []

        def _make_pgrep(rc: int):
            def _fake_run(cmd, **kwargs):
                recorded_cmds.append(list(cmd))
                return subprocess.CompletedProcess(args=cmd, returncode=rc)

            return _fake_run

        with mock.patch.object(wmod.subprocess, "run", side_effect=_make_pgrep(0)):
            self.assertTrue(wmod.is_wechat_running("/opt/my-dir/wechat+1.0"))
        self.assertEqual(recorded_cmds[-1][:4], ["pgrep", "-u", str(os.getuid()), "-f"])
        self.assertIn(r"/opt/my-dir/wechat\+1\.0", recorded_cmds[-1][4])
        self.assertTrue(recorded_cmds[-1][4].startswith("^("))
        self.assertTrue(recorded_cmds[-1][4].endswith(")($| )"))

        err_buf = io.StringIO()
        with (
            mock.patch.object(wmod.subprocess, "run", side_effect=_make_pgrep(1)),
            contextlib.redirect_stderr(err_buf),
        ):
            self.assertFalse(wmod.is_wechat_running("/usr/bin/wechat"))
        self.assertEqual(err_buf.getvalue(), "")

        err_buf = io.StringIO()
        with (
            mock.patch.object(wmod.subprocess, "run", side_effect=_make_pgrep(2)),
            contextlib.redirect_stderr(err_buf),
        ):
            self.assertFalse(wmod.is_wechat_running("/usr/bin/wechat"))
        self.assertIn("pgrep", err_buf.getvalue().lower())

        # 4. find_wechat_sni, find_show_item_id, wake_wechat, DBUS fallback, and --dry-run
        class _FakeVariant:
            def __init__(self, value):
                self._value = value

            def unpack(self):
                return self._value

        class _FakeBus:
            def __init__(self, names, id_map, menu_items):
                self._names = names
                self._id_map = id_map
                self._menu_items = menu_items
                self.calls: list[tuple[str, str, str, str, object]] = []

            def call_sync(self, bus_name, obj_path, iface, method, params, *_args):
                self.calls.append((bus_name, obj_path, iface, method, params))
                if method == "ListNames":
                    return _FakeVariant((self._names,))
                if method == "Get":
                    val = self._id_map.get(bus_name)
                    if isinstance(val, Exception):
                        raise val
                    return _FakeVariant((val,))
                if method == "GetLayout":
                    return _FakeVariant((1, (0, {}, self._menu_items)))
                return _FakeVariant(())

        sni_bus = _FakeBus(
            names=[
                ":1.42",
                "org.kde.StatusNotifierItem-10-1",
                "org.kde.StatusNotifierItem-20-1",
                "org.kde.StatusNotifierItem-30-1",
            ],
            id_map={
                "org.kde.StatusNotifierItem-10-1": RuntimeError("dead service"),
                "org.kde.StatusNotifierItem-20-1": "fcitx",
                "org.kde.StatusNotifierItem-30-1": "WeChat",
            },
            menu_items=[],
        )
        self.assertEqual(wmod.find_wechat_sni(sni_bus), "org.kde.StatusNotifierItem-30-1")

        empty_sni_bus = _FakeBus(names=["org.kde.StatusNotifierItem-20-1"], id_map={"org.kde.StatusNotifierItem-20-1": "fcitx"}, menu_items=[])
        self.assertIsNone(wmod.find_wechat_sni(empty_sni_bus))

        for label, expected_id in (("_Show", 11), ("显示微信", 22), ("打开主窗口", 33)):
            menu_bus = _FakeBus(
                names=[],
                id_map={},
                menu_items=[(1, {"label": "Settings"}), (expected_id, {"label": label})],
            )
            self.assertEqual(wmod.find_show_item_id(menu_bus, "svc"), expected_id)

        unmatched_bus = _FakeBus(names=[], id_map={}, menu_items=[(1, {"label": "Quit"})])
        self.assertIsNone(wmod.find_show_item_id(unmatched_bus, "svc"))

        # wake_wechat with item_id invokes com.canonical.dbusmenu.Event & sets DBUS fallback
        wake_bus_menu = _FakeBus(
            names=["org.kde.StatusNotifierItem-99-1"],
            id_map={"org.kde.StatusNotifierItem-99-1": "wechat"},
            menu_items=[(7, {"label": "显示"})],
        )
        env_no_dbus = {k: v for k, v in os.environ.items() if k != "DBUS_SESSION_BUS_ADDRESS"}
        with (
            mock.patch.dict(os.environ, env_no_dbus, clear=True),
            mock.patch.object(wmod.Gio, "bus_get_sync", return_value=wake_bus_menu),
        ):
            self.assertTrue(wmod.wake_wechat(dry_run=False))
            self.assertEqual(
                os.environ.get("DBUS_SESSION_BUS_ADDRESS"),
                f"unix:path=/run/user/{os.getuid()}/bus",
            )
        self.assertTrue(
            any(
                c[1] == "/MenuBar" and c[2] == "com.canonical.dbusmenu" and c[3] == "Event"
                and isinstance(c[4], GLib.Variant) and c[4].unpack()[0] == 7
                for c in wake_bus_menu.calls
            )
        )

        # wake_wechat without item_id falls back to StatusNotifierItem.Activate
        wake_bus_activate = _FakeBus(
            names=["org.kde.StatusNotifierItem-99-1"],
            id_map={"org.kde.StatusNotifierItem-99-1": "wechat"},
            menu_items=[(1, {"label": "Quit"})],
        )
        with mock.patch.object(wmod.Gio, "bus_get_sync", return_value=wake_bus_activate):
            self.assertTrue(wmod.wake_wechat(dry_run=False))
        self.assertTrue(
            any(
                c[1] == "/StatusNotifierItem"
                and c[2] == "org.kde.StatusNotifierItem"
                and c[3] == "Activate"
                for c in wake_bus_activate.calls
            )
        )

        # main() --dry-run paths: WECHAT_NOT_RUNNING and DRY_RUN_OK
        out_not_running = io.StringIO()
        with (
            mock.patch.object(wmod.sys, "argv", ["wechat-smart-launch", "--dry-run"]),
            mock.patch.object(wmod, "_resolve_wechat_binary", return_value="/usr/bin/wechat"),
            mock.patch.object(wmod, "is_wechat_running", return_value=False),
            mock.patch.object(wmod.os, "execv") as mock_execv,
            contextlib.redirect_stdout(out_not_running),
        ):
            wmod.main()
        self.assertEqual(out_not_running.getvalue().strip(), "WECHAT_NOT_RUNNING")
        mock_execv.assert_not_called()

        out_dry_ok = io.StringIO()
        dry_bus = _FakeBus(
            names=["org.kde.StatusNotifierItem-55-1"],
            id_map={"org.kde.StatusNotifierItem-55-1": "wechat"},
            menu_items=[(12, {"label": "Show"})],
        )
        with (
            mock.patch.object(wmod.sys, "argv", ["wechat-smart-launch", "--dry-run"]),
            mock.patch.object(wmod, "_resolve_wechat_binary", return_value="/usr/bin/wechat"),
            mock.patch.object(wmod, "is_wechat_running", return_value=True),
            mock.patch.object(wmod.Gio, "bus_get_sync", return_value=dry_bus),
            mock.patch.object(wmod.os, "execv") as mock_execv,
            contextlib.redirect_stdout(out_dry_ok),
        ):
            wmod.main()
        self.assertEqual(
            out_dry_ok.getvalue().strip(),
            "DRY_RUN_OK: service=org.kde.StatusNotifierItem-55-1 show_item_id=12",
        )
        self.assertFalse(any(c[3] in ("Event", "Activate") for c in dry_bus.calls))
        mock_execv.assert_not_called()

    def test_smart_shot_cli_bootstrap_and_missing_preview(self) -> None:
        """Sandboxed unit tests for scripts/bin/smart-shot CLI without importing GTK."""
        script_path = REPO_ROOT / "scripts" / "bin" / "smart-shot"
        self.assertTrue(script_path.is_file(), f"Missing {script_path}")

        loader = importlib.machinery.SourceFileLoader("smart_shot_cli_under_test", str(script_path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        smod = importlib.util.module_from_spec(spec)
        sys.modules[loader.name] = smod
        loader.exec_module(smod)

        expected_lib = str((REPO_ROOT / "scripts" / "lib").resolve())
        trimmed_path = [p for p in sys.path if Path(p).resolve() != Path(expected_lib)]
        with mock.patch.object(sys, "path", list(trimmed_path)):
            smod._bootstrap_import_path()
            self.assertEqual(sys.path[0], expected_lib)

        with tempfile.TemporaryDirectory(prefix="smart-shot-cli-test-") as td:
            missing_png = Path(td) / "does-not-exist.png"
            err_buf = io.StringIO()
            with (
                mock.patch.dict(sys.modules, {"smart_shot.overlay": None}),
                contextlib.redirect_stderr(err_buf),
            ):
                rc = smod.main(["--preview", str(missing_png)])
            self.assertEqual(rc, 1)
            self.assertIn("preview image not found", err_buf.getvalue())
            self.assertIn(str(missing_png), err_buf.getvalue())

    def test_beautification_and_vivid_invariants(self) -> None:
        """Verify Papirus-Dark-Cyan child theme, bashrc hook idempotency, Ptyxis merge, and dconf upgrades."""
        mod = load_desktopctl_module()

        # 1. dconf template invariants for dark mode, cyan icons, slim Astra, 1px rim, and Vivid
        raw = (REPO_ROOT / "dconf" / "gnome-desktop.dconf.in").read_text(encoding="utf-8")
        sections = dict(mod.parse_dconf_ini(raw))

        iface = dict(sections["desktop/interface"])
        self.assertEqual(iface.get("color-scheme"), "'prefer-dark'")
        self.assertEqual(iface.get("icon-theme"), "'Papirus-Dark-Cyan'")

        shell_cfg = dict(sections["shell"])
        self.assertIn("'vivid-consumer-gnome@rikka.local'", shell_cfg["enabled-extensions"])

        rwcr = dict(sections["shell/extensions/rounded-window-corners-reborn"])
        self.assertEqual(rwcr.get("border-width"), "1")
        self.assertEqual(rwcr.get("skip-libadwaita-app"), "false")
        self.assertIn("'vivid-consumer-gnome'", rwcr.get("blacklist", ""))

        astra = dict(sections["shell/extensions/astra-monitor"])
        prof_json = ast.literal_eval(astra["profiles"])
        prof = json.loads(prof_json)["default"]
        self.assertIs(prof["processor-header-show"], True)
        self.assertIs(prof["memory-header-show"], True)
        self.assertIs(prof["storage-header-show"], False)
        self.assertIs(prof["network-header-show"], False)
        self.assertEqual(prof["processor-header-graph-color1"], "rgba(56,189,248,0.95)")
        self.assertEqual(prof["memory-header-graph-color1"], "rgba(129,140,248,0.85)")

        # 2. Papirus-Dark-Cyan child icon theme generator in sandbox (including transitive aliases)
        with tempfile.TemporaryDirectory(prefix="desktopctl-papirus-cyan-") as td:
            sandbox = Path(td).resolve()
            places48 = sandbox / ".local" / "share" / "icons" / "Papirus" / "48x48" / "places"
            places48.mkdir(parents=True, exist_ok=True)
            (places48 / "folder-cyan.svg").write_text("<svg/>", encoding="utf-8")
            (places48 / "folder-cyan-downloads.svg").write_text("<svg/>", encoding="utf-8")
            (places48 / "folder-cyan-image-people.svg").write_text("<svg/>", encoding="utf-8")
            (places48 / "user-cyan-home.svg").write_text("<svg/>", encoding="utf-8")
            (places48 / "folder-red.svg").write_text("<svg/>", encoding="utf-8")
            # Transitive alias chains matching real Papirus places/
            (places48 / "folder-blue.svg").write_text("<svg/>", encoding="utf-8")
            (places48 / "folder-blue-image-people.svg").write_text("<svg/>", encoding="utf-8")
            (places48 / "folder.svg").symlink_to("folder-blue.svg")
            (places48 / "gtk-directory.svg").symlink_to("folder.svg")
            (places48 / "folder-image-people.svg").symlink_to("folder-blue-image-people.svg")
            (places48 / "folder-publicshare.svg").symlink_to("folder-image-people.svg")
            (places48 / "folder-root.svg").symlink_to("folder-red.svg")

            with contextlib.redirect_stdout(io.StringIO()):
                changed = mod._sync_papirus_cyan_child_theme(
                    sandbox, is_sandbox=True, dry_run=False
                )
            self.assertGreater(changed, 0)
            child = sandbox / ".local" / "share" / "icons" / "Papirus-Dark-Cyan"
            self.assertTrue((child / "index.theme").is_file())
            self.assertIn("Inherits=Papirus-Dark", (child / "index.theme").read_text(encoding="utf-8"))
            self.assertEqual(
                os.readlink(child / "48x48" / "places" / "folder.svg"),
                "../../../Papirus/48x48/places/folder-cyan.svg",
            )
            self.assertEqual(
                os.readlink(child / "48x48" / "places" / "user-home.svg"),
                "../../../Papirus/48x48/places/user-cyan-home.svg",
            )
            self.assertEqual(
                os.readlink(child / "48x48" / "places" / "folder-publicshare.svg"),
                "../../../Papirus/48x48/places/folder-cyan-image-people.svg",
            )
            self.assertEqual(
                os.readlink(child / "48x48" / "places" / "gtk-directory.svg"),
                "../../../Papirus/48x48/places/folder-cyan.svg",
            )
            # Non-default color alias (folder-root -> folder-red) must NOT be overridden to cyan
            self.assertFalse((child / "48x48" / "places" / "folder-root.svg").exists())

            # Second sync must be idempotent (0 changes)
            with contextlib.redirect_stdout(io.StringIO()):
                changed2 = mod._sync_papirus_cyan_child_theme(
                    sandbox, is_sandbox=True, dry_run=False
                )
            self.assertEqual(changed2, 0)

            # 3. bashrc terminal hook preserves user lines, 0600 mode, and symlink target
            real_bashrc = sandbox / "dotfiles-bashrc"
            real_bashrc.write_text("# user custom line\nexport FOO=1\n", encoding="utf-8")
            os.chmod(real_bashrc, 0o600)
            bashrc_link = sandbox / ".bashrc"
            bashrc_link.symlink_to(real_bashrc)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertTrue(mod._ensure_bashrc_terminal_hook(sandbox, dry_run=False))
                self.assertFalse(mod._ensure_bashrc_terminal_hook(sandbox, dry_run=False))
            self.assertTrue(bashrc_link.is_symlink(), ".bashrc symlink must be preserved")
            self.assertEqual(os.stat(real_bashrc).st_mode & 0o777, 0o600)
            bc_text = real_bashrc.read_text(encoding="utf-8")
            self.assertIn("export FOO=1", bc_text)
            self.assertEqual(bc_text.count(mod.BASHRC_TERMINAL_BEGIN), 1)

        # 4. Ptyxis profile merge preserves existing profile UUIDs and fails closed on dconf read error
        calls: list[tuple[list[str], str | None]] = []

        def fake_run(cmd, *, input_text=None, use_dbus=False, check=False, timeout=60):
            calls.append((list(cmd), input_text))
            if cmd[:2] == ["dconf", "read"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="['existing-uuid-1234']\n", stderr=""
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with (
            contextlib.redirect_stdout(io.StringIO()),
            mock.patch.object(mod.shutil, "which", return_value="/usr/bin/dconf"),
            mock.patch.object(mod, "run_cmd", side_effect=fake_run),
        ):
            mod._apply_ptyxis_liquid_profile(dry_run=False)

        load_calls = [inp for cmd, inp in calls if cmd[:2] == ["dconf", "load"]]
        self.assertEqual(len(load_calls), 1)
        assert load_calls[0] is not None
        self.assertIn("'existing-uuid-1234'", load_calls[0])
        self.assertIn(f"'{mod.PTYXIS_LIQUID_UUID}'", load_calls[0])
        self.assertIn("opacity=0.92", load_calls[0])
        self.assertIn("palette='LiquidCrystal'", load_calls[0])

        # Fail-closed when dconf read fails: must NOT call dconf load
        fail_calls: list[list[str]] = []

        def fake_fail_read(cmd, *, input_text=None, use_dbus=False, check=False, timeout=60):
            fail_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="dbus unavailable")

        err_buf = io.StringIO()
        with (
            contextlib.redirect_stderr(err_buf),
            mock.patch.object(mod.shutil, "which", return_value="/usr/bin/dconf"),
            mock.patch.object(mod, "run_cmd", side_effect=fake_fail_read),
        ):
            mod._apply_ptyxis_liquid_profile(dry_run=False)
        self.assertFalse(any(c[:2] == ["dconf", "load"] for c in fail_calls))
        self.assertIn("skipping Ptyxis profile merge", err_buf.getvalue())

    def test_tray_double_click_extension_contract_and_gjs_matcher(self) -> None:
        """Verify tray-double-click@ubuntu-gnome-desktop contracts, dconf registration, and GJS matcher logic."""
        mod = load_desktopctl_module()
        raw = (REPO_ROOT / "dconf" / "gnome-desktop.dconf.in").read_text(encoding="utf-8")
        sections = dict(mod.parse_dconf_ini(raw))
        shell_cfg = dict(sections["shell"])
        self.assertIn(
            "'tray-double-click@ubuntu-gnome-desktop'",
            shell_cfg["enabled-extensions"],
        )

        ext_dir = REPO_ROOT / "extensions" / "local" / "tray-double-click@ubuntu-gnome-desktop"
        meta_path = ext_dir / "metadata.json"
        ext_path = ext_dir / "extension.js"
        matcher_path = ext_dir / "matcher.js"
        for p in (meta_path, ext_path, matcher_path):
            self.assertTrue(p.is_file(), f"Missing {p}")

        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta.get("uuid"), "tray-double-click@ubuntu-gnome-desktop")
        self.assertIn("50", meta.get("shell-version", []))

        ext_js = ext_path.read_text(encoding="utf-8")
        self.assertRegex(
            ext_js,
            r"\bexport\s+default\s+class\b[^{]*\bextends\s+Extension\b",
            "tray-double-click extension.js must export a default Extension subclass",
        )
        for token in (
            "Main.activateWindow",
            "captured-event",
            "instanceof St.Bin",
            "tray-icon",
            "ProvideXdgActivationToken",
            "get_startup_notify_id(null, [])",
            "com.canonical.dbusmenu",
            "GetLayout",
            "[0, 2, []]",
            "toggle-type",
            "window-created",
            "global.window_manager",
            "notify::mapped",
            "Main.actionMode",
            "win.get_workspace",
            "snapshotIndicator",
            "disable()",
        ):
            self.assertIn(token, ext_js, f"Missing expected token {token!r} in {ext_path}")

        gjs_bin = shutil.which("gjs")
        if not gjs_bin:
            self.skipTest("gjs not installed; skipping runtime ESM matcher tests")

        matcher_uri = matcher_path.resolve().as_uri()
        test_js = f"""
import {{
    DoubleClickTracker,
    collectIndicatorTokens,
    extractCmdlineTokens,
    pickBestWindow,
    pickOpenMenuItem,
}} from '{matcher_uri}';

function assert(cond, msg) {{
    if (!cond)
        throw new Error('ASSERTION FAILED: ' + msg);
}}

// 1. DoubleClickTracker state machine
const dc = new DoubleClickTracker();
assert(dc.recordPress(1000, 100, 20, 400, 5) === 1, '1st click');
assert(dc.recordPress(1200, 106, 24, 400, 5) === 2, '2nd click within min 8px jitter');
assert(dc.recordPress(1300, 106, 24, 400, 5) === 1, '3rd click starts new cycle');
assert(dc.recordPress(1900, 106, 24, 400, 5) === 1, 'slow click resets');
assert(dc.recordPress(2050, 140, 24, 400, 5) === 1, 'far click resets');
assert(dc.recordPress(1900, 140, 24, 400, 5) === 1, 'backwards timestamp resets');
dc.reset();
assert(dc.recordPress(3000, 10, 10, 400, 5) === 1, 'post-reset 1st click');

// 2. Cmdline tokenization (Chromium/Electron space-joined & NUL-separated)
const cgTokens = extractCmdlineTokens('/usr/lib/chatgpt/ChatGPT --ozone-platform=wayland --enable-wayland-ime\\0');
assert(cgTokens.has('chatgpt'), 'ChatGPT space-joined cmdline');
assert(!cgTokens.has('wayland'), 'flags excluded');

const biliTokens = extractCmdlineTokens('/opt/apps/io.github.msojocs.bilibili/files/bin/electron/electron --no-sandbox /opt/apps/io.github.msojocs.bilibili/files/bin/app/app.asar\\0');
assert(biliTokens.has('bilibili'), 'Bilibili reverse-DNS token');
assert(!biliTokens.has('electron'), 'generic electron excluded');
assert(!biliTokens.has('app'), 'generic app excluded');

const genericOnly = collectIndicatorTokens({{indicatorId: 'chrome_status_icon_1', rawCmdline: '/usr/bin/python3\\0'}});
assert(genericOnly.size === 0, 'generic tokens must not produce false matches');

// 3. Tiered window matching (PID > AppId > non-generic token; excludes skip_taskbar & WeChatAppEx)
const windows = [
    {{window: 'skip', pid: 11339, wmClass: 'wechat', appId: 'wechat.desktop', windowTypeIsNormal: true, isOverrideRedirect: false, isSkipTaskbar: true, minimized: false, userTime: 999}},
    {{window: 'wx-mini', pid: 11423, wmClass: 'WeChatAppEx', appId: 'com.tencent.wechatappex.desktop', windowTypeIsNormal: true, isOverrideRedirect: false, isSkipTaskbar: false, minimized: false, userTime: 500}},
    {{window: 'wx-main', pid: 11339, wmClass: 'wechat', appId: 'wechat.desktop', windowTypeIsNormal: true, isOverrideRedirect: false, isSkipTaskbar: false, minimized: true, userTime: 200}},
    {{window: 'cg-main', pid: 22718, wmClass: 'chatgpt', appId: 'chatgpt.desktop', windowTypeIsNormal: true, isOverrideRedirect: false, isSkipTaskbar: false, minimized: false, userTime: 300}},
    {{window: 'chrome', pid: 99999, wmClass: 'google-chrome', appId: 'google-chrome.desktop', windowTypeIsNormal: true, isOverrideRedirect: false, isSkipTaskbar: false, minimized: false, userTime: 900}},
];
assert(pickBestWindow(windows, {{indicatorPid: 11339, indicatorId: 'wechat'}}).window === 'wx-main', 'WeChat PID match skips skip_taskbar');
assert(pickBestWindow(windows, {{indicatorPid: 0, indicatorId: 'wechat'}}).window === 'wx-main', 'WeChat token match does not pick WeChatAppEx');
assert(pickBestWindow([windows[1]], {{indicatorPid: 0, indicatorId: 'wechat'}}) === null, 'WeChat must not match WeChatAppEx alone');
assert(pickBestWindow(windows, {{indicatorPid: 0, indicatorId: 'chrome_status_icon_1', rawCmdline: '/usr/lib/chatgpt/ChatGPT --ozone-platform=wayland\\0'}}).window === 'cg-main', 'ChatGPT matches chatgpt not google-chrome');

// 4. DBusMenu open-item scoring across ChatGPT, Bilibili, WeChat, Clash Verge, update-notifier
const chatgptMenu = [
    {{id: 11, label: 'Recent', enabled: false, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
    {{id: 12, label: '如何打开系统托盘窗口并显示菜单', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
    {{id: 13, label: 'Dashboard', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
    {{id: 14, label: '首页', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
    {{id: 16, label: 'New Chat', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
    {{id: 18, label: 'Open ChatGPT', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
    {{id: 20, label: 'Quit', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
];
assert(pickOpenMenuItem(chatgptMenu, {{indicatorId: 'chrome_status_icon_1', rawCmdline: '/usr/lib/chatgpt/ChatGPT --ozone-platform=wayland\\0'}}).id === 18, 'ChatGPT picks Open ChatGPT over chat titles even named Dashboard/首页');

const biliMenu = [
    {{id: 1, label: '首页', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
    {{id: 2, label: '设置', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
    {{id: 3, label: '意见反馈', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
    {{id: 4, label: '官网', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
    {{id: 5, label: '退出应用', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
];
assert(pickOpenMenuItem(biliMenu, {{indicatorId: 'bilibili_status_icon_1'}}).id === 1, 'Bilibili picks 首页');

const wechatMenu = [
    {{id: 2, label: '_显示', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
    {{id: 1, label: '退出微信', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
];
assert(pickOpenMenuItem(wechatMenu, {{indicatorId: 'wechat'}}).id === 2, 'WeChat strips mnemonic and picks 显示');

const clashMenu = [
    {{id: 135, label: '仪表板', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
    {{id: 137, label: '出站模式 (规则)', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: true}},
    {{id: 145, label: '系统代理', enabled: true, visible: true, type: 'standard', toggleType: 'checkmark', isSubmenu: false}},
    {{id: 148, label: '轻量模式', enabled: true, visible: true, type: 'standard', toggleType: 'checkmark', isSubmenu: false}},
    {{id: 149, label: '打开目录', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
    {{id: 162, label: '退出', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
];
assert(pickOpenMenuItem(clashMenu, {{indicatorId: 'clash-verge-rev-tray'}}).id === 135, 'Clash Verge picks 仪表板');
assert(pickOpenMenuItem(clashMenu.slice(1), {{indicatorId: 'clash-verge-rev-tray'}}) === null, 'Clash Verge never picks 打开目录');

const toggleAndStartupMenu = [
    {{id: 1, label: 'Show', enabled: true, visible: true, type: 'standard', toggleType: 'checkmark', isSubmenu: false}},
    {{id: 2, label: 'Open Window', enabled: true, visible: true, type: 'standard', toggleType: 'radio', isSubmenu: false}},
    {{id: 3, label: 'Open at Login', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
    {{id: 4, label: 'Launch at Startup', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
    {{id: 5, label: 'Show Tray Icon', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
    {{id: 6, label: '显示悬浮窗', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
    {{id: 7, label: '显示歌词', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
    {{id: 8, label: '显示托盘图标', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
];
assert(pickOpenMenuItem(toggleAndStartupMenu, {{indicatorId: 'music-app'}}) === null, 'toggles, startup, tray, and overlay items must never be auto-triggered');

const updateNotifierMenu = [
    {{id: 2, label: 'Install Now', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
    {{id: 3, label: 'Show Updates', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
    {{id: 5, label: 'Show notifications', enabled: true, visible: true, type: 'standard', toggleType: '', isSubmenu: false}},
];
assert(pickOpenMenuItem(updateNotifierMenu, {{indicatorId: 'software-update-available'}}) === null, 'update-notifier must not auto-trigger');

print('GJS_MATCHER_TESTS_OK');
"""
        with tempfile.TemporaryDirectory(prefix="gjs-tray-test-") as td:
            script_path = Path(td) / "test_matcher.mjs"
            script_path.write_text(test_js, encoding="utf-8")
            proc = subprocess.run(
                [gjs_bin, "-m", str(script_path)],
                text=True,
                capture_output=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"GJS test failed:\n{proc.stdout}\n{proc.stderr}")
            self.assertIn("GJS_MATCHER_TESTS_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
