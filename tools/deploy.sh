#!/bin/bash
# Stamp CIRCUITPY from ../src/. Does not nuke. lib/ only with --lib.
# Optional --settings copies settings.json as well.
# settings.toml: only the keys in tools/board_settings.toml are set (the VM
# heap's start size); the rest of the board's file is kept.  --no-toml skips.
#
# Before copying anything, tools/board_guard.py checks that the board really
# is a sandswing Pico (build_info.py PROJECT, settings.json shape, optional
# UID pin in ~/.config/sandpico/sandswing.uid) and backs up the board's
# settings.json to ~/pico-settings/.  It refuses otherwise.
#   --first-install   allow a blank board
#   --force           deploy even though the guard refused
#   --dest DIR        use this mounted drive instead of finding $PICO_LABEL
#   (or just DIR)     (not unmounted afterwards)
#   --no-prompt       a read-only drive fails at once (no "press RUN" retry)
#
# The build stamp (build_info.py GIT) comes from git, or where there is no
# .git (raspberrypi's rsync copy) from build_stamp.txt, which
# tools/deploy-remote.sh writes on sandbells2 (tools/deploy_stamp.py).
# The drive is the one whose USB serial is the pinned UID (tools/pico_usb.py);
# a stale CIRCUITPYn mount left from an earlier plug-in is ignored.  A
# read-only drive: "Press RUN on the concentrator, then press Enter", and
# one more try (DEPLOY_RO_TRIES in all).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$ROOT/src"
LABEL="${PICO_LABEL:-CIRCUITPY}"
PROJECT="sandswing"
WITH_LIB=0
WITH_SETTINGS=0
WITH_TOML=1
PROMPT=1
DEST=""
DEPLOY_RO_TRIES=2          # the first try, and one more after a RUN press
DEPLOY_WAIT_S="${DEPLOY_WAIT_S:-90}"   # how long to wait for the Pico's drive after RUN
DEPLOY_FIRST_WAIT_S="${DEPLOY_FIRST_WAIT_S:-15}"   # the first look: time for the desktop to mount a just-plugged Pico
RO_ERROR="Read-only file system"
GUARD_ARGS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --lib) WITH_LIB=1 ;;
    --settings) WITH_SETTINGS=1 ;;
    --no-toml) WITH_TOML=0 ;;
    --no-prompt) PROMPT=0 ;;
    --force|--first-install) GUARD_ARGS+=("$1") ;;
    --dest)
      if [[ $# -lt 2 ]]; then
        echo "--dest needs a directory" >&2
        exit 2
      fi
      DEST="$2"
      shift ;;
    -*)
      echo "unknown argument: $1" >&2
      echo "usage: tools/deploy.sh [--settings] [--lib] [--no-toml] [--first-install] [--force] [--no-prompt] [--dest DIR]" >&2
      exit 2 ;;
    *) DEST="$1" ;;              # tools/deploy.sh /media/$USER/CIRCUITPY, like sandtest
  esac
  shift
done

if [[ ! -d "$SRC" ]]; then
  echo "no src dir: $SRC" >&2
  exit 1
fi

DATE="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
# git, else build_stamp.txt; a "+" says the files differ from that commit
HASH="$(python3 "$ROOT/tools/deploy_stamp.py" build-info "$ROOT" "$PROJECT" "$DATE")"
echo "build $HASH $DATE"

LIST="$ROOT/tools/files.txt"
mapfile -t FILES < <(grep -v '^[[:space:]]*#' "$LIST" | grep -v '^[[:space:]]*$')
for f in "${FILES[@]}" build_info.py; do
  if [[ ! -f "$SRC/$f" ]]; then
    echo "missing $SRC/$f" >&2
    exit 1
  fi
done

PY=()
for f in "${FILES[@]}"; do
  [[ "$f" == *.py ]] && PY+=("$SRC/$f")
done
python3 -m py_compile "$SRC/build_info.py" "${PY[@]}"
python3 -m json.tool "$SRC/settings.json" >/dev/null

say_ro() {
  echo "the Pico's drive is read-only ($1)." >&2
}

# -> MP, DEV (empty with --dest), RO (1 = mounted read-only)
find_drive() {
  RO=0
  if [[ -n "$DEST" ]]; then
    if [[ ! -d "$DEST" ]]; then
      echo "not a directory: $DEST (is the Pico plugged in and mounted?)" >&2
      exit 1
    fi
    MP="$DEST"
    DEV=""
    return
  fi
  local line kind
  line="$(python3 "$ROOT/tools/pico_usb.py" mount --project "$PROJECT" --label "$LABEL" --wait "$1")"
  IFS=$'\t' read -r kind DEV MP RO <<<"$line"
  if [[ "$kind" == need ]]; then
    # the desktop normally mounts it; over ssh udisks asks for this user's password
    echo "the desktop has not mounted $DEV; mounting it (udisks may ask for $USER's password)" >&2
    udisksctl mount -b "$DEV" >/dev/null || true
    line="$(python3 "$ROOT/tools/pico_usb.py" mount --project "$PROJECT" --label "$LABEL")"
    IFS=$'\t' read -r kind DEV MP RO <<<"$line"
  fi
  case "$kind" in
    mount) [[ "$RO" == ro ]] && RO=1 || RO=0 ;;
    need)
      echo "could not mount $DEV (over ssh udisksctl may need the desktop session: plug in and let it automount)" >&2
      exit 1 ;;
    *)
      echo "no Pico drive found (plug the Pico, wait for $LABEL)" >&2
      lsblk -o NAME,LABEL,MOUNTPOINT >&2 || true
      exit 1 ;;
  esac
}

# copy everything; 0 = done, 1 = the drive was read-only (anything else exits)
copy_all() {
  local err f
  err="$(mktemp)"
  if [[ "$WITH_TOML" -eq 1 ]]; then
    # before the code: the auto-reload the copy causes is a VM start, which reads it
    if ! python3 "$ROOT/tools/settings_toml.py" "$ROOT/tools/board_settings.toml" "$MP" 2>"$err"; then
      cat "$err" >&2
      if grep -q "$RO_ERROR" "$err"; then rm -f "$err"; return 1; fi
      rm -f "$err"; exit 1
    fi
  fi
  echo "stamp $SRC -> $MP (${DEV:-$MP}) $HASH"
  local list=("${FILES[@]}" build_info.py)
  for f in "${list[@]}"; do
    if ! cp "$SRC/$f" "$MP/$f" 2>"$err"; then
      cat "$err" >&2
      if grep -q "$RO_ERROR" "$err"; then rm -f "$err"; return 1; fi
      rm -f "$err"; exit 1
    fi
  done
  if [[ "$WITH_SETTINGS" -eq 1 ]]; then
    cp "$SRC/settings.json" "$MP/settings.json" 2>"$err" || { cat "$err" >&2; grep -q "$RO_ERROR" "$err" && { rm -f "$err"; return 1; }; rm -f "$err"; exit 1; }
    echo "settings.json copied"
  fi
  if [[ "$WITH_LIB" -eq 1 ]]; then
    mkdir -p "$MP/lib"
    cp -a "$SRC/lib/." "$MP/lib/" 2>"$err" || { cat "$err" >&2; grep -q "$RO_ERROR" "$err" && { rm -f "$err"; return 1; }; rm -f "$err"; exit 1; }
    echo "lib/ copied"
  fi
  rm -f "$err"
  return 0
}

attempt=1
find_drive "$DEPLOY_FIRST_WAIT_S"
while true; do
  if [[ "$RO" -eq 1 ]]; then
    say_ro "mounted ro: $MP"
  else
    # wrong-board guard + settings backup; nothing has been copied yet
    python3 "$ROOT/tools/board_guard.py" --project "$PROJECT" --dest "$MP" ${GUARD_ARGS[@]+"${GUARD_ARGS[@]}"}
    if copy_all; then
      break
    fi
    say_ro "a copy failed"
  fi
  if [[ "$attempt" -ge "$DEPLOY_RO_TRIES" ]]; then
    echo "still read-only after a RUN press. Press RUN, wait for the drive, and run this again." >&2
    exit 1
  fi
  if [[ "$PROMPT" -eq 0 || ! -t 0 ]]; then
    echo "Press RUN on the concentrator, wait for the drive, then run this again." >&2
    exit 1
  fi
  [[ -n "$DEV" ]] && { udisksctl unmount -b "$DEV" >/dev/null 2>&1 || true; }
  read -r -p "Press RUN on the concentrator, then press Enter " _
  attempt=$((attempt + 1))
  if [[ -z "$DEST" ]]; then
    python3 "$ROOT/tools/pico_usb.py" wait --project "$PROJECT" --timeout "$DEPLOY_WAIT_S" >&2 || exit 1
  fi
  find_drive "$DEPLOY_WAIT_S"
done

sync
if [[ -n "$DEV" ]]; then
  if udisksctl unmount -b "$DEV" >/dev/null 2>&1; then
    echo "unmounted $DEV"
  else
    echo "copied and synced; could not unmount $DEV (harmless)"
  fi
  echo "deployed $HASH: press RUN on the concentrator (not Ctrl-D)"
else
  echo "copied to $MP (left mounted) — boot line: SANDSWING $HASH $DATE"
fi
