#!/usr/bin/env bash
set -euo pipefail

export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=/run/user/$(id -u)/bus}"

BACKUP_DIR="${HOME}/.config/gnome-backups"
LEGACY_BACKUP="${HOME}/.config/gnome-backup-pre-option1.dconf"

usage() {
  cat <<'EOF'
Usage: restore-gnome-default.sh [--list] [--dry-run] [BACKUP_FILE]

Transactionally restore GNOME desktop dconf settings (/org/gnome/) from:
  1. An explicit BACKUP_FILE path, or
  2. The newest non-pre-rollback snapshot in ~/.config/gnome-backups/gnome-*.dconf, or
  3. Fallback ~/.config/gnome-backup-pre-option1.dconf.

Before touching live /org/gnome/, the backup is validated in isolation and a
pre-rollback safety snapshot is saved atomically.
EOF
}

DRY_RUN=0
LIST_ONLY=0
EXPLICIT_BACKUP=""

while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help)
      usage
      exit 0
      ;;
    --list)
      LIST_ONLY=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -*)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
    *)
      if [ -n "$EXPLICIT_BACKUP" ]; then
        echo "Error: multiple backup paths provided." >&2
        exit 2
      fi
      EXPLICIT_BACKUP="$1"
      shift
      ;;
  esac
done

list_backups() {
  local found=0
  if [ -d "$BACKUP_DIR" ]; then
    while IFS= read -r f; do
      [ -n "$f" ] || continue
      printf '%s\n' "$f"
      found=1
    done < <(find "$BACKUP_DIR" -maxdepth 1 -type f -name '*.dconf' ! -name 'pre-rollback-*.dconf' | sort -r)
    while IFS= read -r f; do
      [ -n "$f" ] || continue
      printf '%s (pre-rollback safety)\n' "$f"
      found=1
    done < <(find "$BACKUP_DIR" -maxdepth 1 -type f -name 'pre-rollback-*.dconf' | sort -r)
  fi
  if [ -f "$LEGACY_BACKUP" ]; then
    printf '%s\n' "$LEGACY_BACKUP"
    found=1
  fi
  if [ "$found" -eq 0 ]; then
    echo "No GNOME dconf backups found in $BACKUP_DIR or $LEGACY_BACKUP." >&2
    return 1
  fi
}

validate_backup() {
  local file="$1"
  if [ ! -s "$file" ] || ! grep -q '^\[' "$file"; then
    echo "[error] Backup file appears empty or has no [section] headers: $file" >&2
    return 1
  fi

  if command -v dbus-run-session >/dev/null 2>&1 && command -v dconf >/dev/null 2>&1; then
    local val_dir
    val_dir="$(mktemp -d "${TMPDIR:-/tmp}/restore-dconf-validate.XXXXXX")"
    mkdir -p "$val_dir/.config" "$val_dir/run"
    chmod 700 "$val_dir/run"
    local rc=0
    env -i PATH="$PATH" HOME="$val_dir" XDG_CONFIG_HOME="$val_dir/.config" XDG_RUNTIME_DIR="$val_dir/run" \
      dbus-run-session -- dconf load /org/gnome/ < "$file" >/dev/null 2>&1 || rc=$?
    rm -rf "$val_dir"
    if [ "$rc" -ne 0 ]; then
      echo "[error] Backup failed isolated dconf load validation: $file" >&2
      return 1
    fi
    return 0
  fi

  if command -v python3 >/dev/null 2>&1; then
    python3 - "$file" <<'PY'
import sys, gi
gi.require_version("GLib", "2.0")
from gi.repository import GLib
data = open(sys.argv[1], "rb").read()
kf = GLib.KeyFile()
kf.load_from_data(data.decode("utf-8"), len(data), GLib.KeyFileFlags.NONE)
groups, _ = kf.get_groups()
if not groups:
    raise SystemExit("No INI groups")
for g in groups:
    keys, _ = kf.get_keys(g)
    for k in keys:
        GLib.Variant.parse(None, kf.get_value(g, k), None, None)
PY
    return $?
  fi

  return 0
}

if [ "$LIST_ONLY" -eq 1 ]; then
  list_backups
  exit $?
fi

BACKUP=""
if [ -n "$EXPLICIT_BACKUP" ]; then
  BACKUP="$EXPLICIT_BACKUP"
else
  if [ -d "$BACKUP_DIR" ]; then
    BACKUP="$(find "$BACKUP_DIR" -maxdepth 1 -type f -name 'gnome-*.dconf' | sort -r | head -n 1 || true)"
    if [ -z "$BACKUP" ]; then
      BACKUP="$(find "$BACKUP_DIR" -maxdepth 1 -type f -name '*.dconf' ! -name 'pre-rollback-*.dconf' | sort -r | head -n 1 || true)"
    fi
  fi
  if [ -z "$BACKUP" ] && [ -f "$LEGACY_BACKUP" ]; then
    BACKUP="$LEGACY_BACKUP"
  fi
fi

if [ -z "$BACKUP" ] || [ ! -f "$BACKUP" ]; then
  echo "Backup not found: ${BACKUP:-$BACKUP_DIR/*.dconf or $LEGACY_BACKUP}" >&2
  exit 1
fi

# Phase 1: Pre-flight validation in isolation (zero contact with live dconf)
validate_backup "$BACKUP"

if [ "$DRY_RUN" -eq 1 ]; then
  echo "[dry-run] Validated $BACKUP."
  echo "[dry-run] Would save pre-rollback safety snapshot, run: dconf reset -f /org/gnome/ && dconf load /org/gnome/ < $BACKUP"
  exit 0
fi

# Phase 2: Atomic pre-rollback safety snapshot of live /org/gnome/
mkdir -p "$BACKUP_DIR"
STAMP="$(date +%Y%m%d-%H%M%S)"
PRE_ROLLBACK_SNAP="${BACKUP_DIR}/pre-rollback-${STAMP}.dconf"
TMP_SNAP="$(mktemp "${BACKUP_DIR}/.pre-rollback-${STAMP}.XXXXXX.tmp")"
trap 'rm -f "$TMP_SNAP"' EXIT
dconf dump /org/gnome/ > "$TMP_SNAP"
mv -f "$TMP_SNAP" "$PRE_ROLLBACK_SNAP"
trap - EXIT

# Phase 3: Reset + load with automatic recovery on failure
dconf reset -f /org/gnome/
if ! dconf load /org/gnome/ < "$BACKUP"; then
  echo "[error] dconf load failed; recovering pre-rollback state from $PRE_ROLLBACK_SNAP" >&2
  dconf reset -f /org/gnome/ || true
  dconf load /org/gnome/ < "$PRE_ROLLBACK_SNAP" || true
  exit 1
fi

echo "Reset and restored GNOME settings from $BACKUP"
echo "Pre-rollback safety snapshot saved at $PRE_ROLLBACK_SNAP"
echo "Note: Log out and log back in if you disabled/removed any GNOME Shell extensions."
