#!/usr/bin/env python3
"""Automated safety & portability tests for desktopctl and the desktop repo.

Strictly sandboxed: never mutates live $HOME or live dconf.
"""

from __future__ import annotations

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
    "user-theme@gnome-shell-extensions.gcampax.github.com",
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
                ".config/environment.d/fcitx5.conf",
                ".config/burn-my-windows/profiles/default.conf",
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

            # Executable scripts
            for script_name in ("wechat-smart-launch", "restore-gnome-default.sh"):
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
            "[shell]",
            "[shell/extensions/blur-my-shell]",
            "[shell/extensions/dash-to-dock]",
            "[shell/extensions/user-theme]",
        ):
            self.assertIn(section, raw, f"Missing required dconf section: {section}")

        synthetic_home = os.path.join(os.sep, "home", "alice")
        rendered = raw.replace("__HOME__", synthetic_home)
        self.assertNotIn("__HOME__", rendered)
        self.assertIn(synthetic_home, rendered)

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


if __name__ == "__main__":
    unittest.main()
