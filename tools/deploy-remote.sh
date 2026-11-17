#!/bin/bash
# deploy-remote.sh -- the whole Pico deploy, run on sandbells2 from this repo:
#
#   tools/deploy-remote.sh            (or --dry-run to only print the steps)
#
#  1. refuses if tracked files have uncommitted changes (--allow-dirty: deploy
#     them anyway, stamped "+");
#  2. writes build_stamp.txt (git hash / describe / dirty, tools/deploy_stamp.py),
#     so raspberrypi's copy, which has no .git, is stamped with the real build;
#  3. rsyncs this repo to DEPLOY_HOST:DEPLOY_DIR (never src/settings.json, never .git);
#  4. stops pico-log there; "Move the Pico USB to raspberrypi, then press Enter";
#     waits for the Pico (its USB serial = the pinned UID);
#  5. runs tools/deploy.sh there (it asks for a RUN press if the drive is read-only);
#  6. "Press RUN, move the USB back to sandbells2, then press Enter"; waits for
#     the Pico here; starts pico-log there; reads the build back from the Pico's
#     serial heartbeat (sudo: stops DEPLOY_READ_UNIT meanwhile); restarts the
#     sandbells ingests (sudo).
#
# Settings: tools/deploy-remote.conf (defaults), ~/.config/sandpico/deploy-remote.conf,
# environment.  Needs passwordless ssh from here to DEPLOY_HOST (it checks, and
# says how to set it up once).  Arguments after -- go to deploy.sh (e.g. -- --settings).
# Never pushes, never mpremote, never prints settings.json.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PROJECT="sandswing"
USER_CONF="$HOME/.config/sandpico/deploy-remote.conf"
# shellcheck disable=SC1090
[[ -f "$USER_CONF" ]] && source "$USER_CONF"
# shellcheck source=deploy-remote.conf
source "$ROOT/tools/deploy-remote.conf"

DRY=0
ALLOW_DIRTY=0
READBACK=1
DEPLOY_ARGS=()
usage() {
  echo "usage: tools/deploy-remote.sh [--dry-run] [--allow-dirty] [--no-readback] [-- deploy.sh args]" >&2
}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run|-n) DRY=1 ;;
    --allow-dirty) ALLOW_DIRTY=1 ;;
    --no-readback) READBACK=0 ;;
    --) shift; DEPLOY_ARGS=("$@"); break ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage; exit 2 ;;
  esac
  shift
done

TARGET="${DEPLOY_HOST#*@}"                 # raspberrypi
HERE="$(hostname -s 2>/dev/null || hostname)"
RDIR="${DEPLOY_DIR#\~/}"                    # relative to the remote home
SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout="$DEPLOY_SSH_TIMEOUT_S")
q() { printf '%q' "$1"; }
REMOTE_ENV="PICO_USB_ID=$(q "$PICO_USB_ID")${PICO_UID:+ PICO_UID=$(q "$PICO_UID")}"
REMOTE_CD="cd $(q "$RDIR")"
DEPLOY_CMD="./tools/deploy.sh"
for a in ${DEPLOY_ARGS[@]+"${DEPLOY_ARGS[@]}"}; do DEPLOY_CMD+=" $(q "$a")"; done

step() { echo; echo "== $*"; }
run() {                                     # print, and run unless --dry-run
  echo "   \$ $*"
  [[ "$DRY" -eq 1 ]] || "$@"
}
ask() {
  if [[ "$DRY" -eq 1 ]]; then echo "   (asks) $1"; return; fi
  read -r -p "$1 " _
}

# ---- what to do if it stops part-way --------------------------------------
STAGE=start
on_exit() {
  local rc=$?
  [[ "$rc" -eq 0 || "$DRY" -eq 1 || "$STAGE" == finished ]] && return
  echo >&2
  echo "Stopped (stage: $STAGE). To put things back by hand:" >&2
  case "$STAGE" in
    logstopped|onremote|deployed)
      echo "  - press RUN on the concentrator, move its USB back to $HERE" >&2
      echo "  - on $TARGET: systemctl --user start $DEPLOY_LOG_UNIT" >&2
      echo "  - on $HERE: sudo systemctl restart $DEPLOY_INGEST_UNITS" >&2 ;;
    back)
      echo "  - on $TARGET: systemctl --user start $DEPLOY_LOG_UNIT" >&2
      echo "  - on $HERE: sudo systemctl restart $DEPLOY_INGEST_UNITS" >&2 ;;
    *) echo "  - nothing was changed on the Pico" >&2 ;;
  esac
}
trap on_exit EXIT

# ---- 1. clean tree ----------------------------------------------------------
step "1. check $ROOT has no uncommitted changes"
DIRTY="$(git -C "$ROOT" status --porcelain --untracked-files=no)"
if [[ -n "$DIRTY" ]]; then
  echo "uncommitted changes to tracked files:"
  printf '%s\n' "$DIRTY" | sed 's/^/   /'
  if [[ "$ALLOW_DIRTY" -eq 1 ]]; then
    echo "   --allow-dirty: deploying them anyway (the build is stamped +)"
  elif [[ "$DRY" -eq 1 ]]; then
    echo "   (a real run stops here: commit them, or run with --allow-dirty)"
  else
    echo "Stopped: commit them first (or run with --allow-dirty). Nothing was done." >&2
    exit 1
  fi
else
  echo "   clean: $(git -C "$ROOT" --no-pager log --oneline -1)"
fi

if [[ "$DRY" -eq 0 && ! -t 0 ]]; then
  echo "run this in a terminal: it asks you to move the USB and press Enter" >&2
  exit 2
fi

# ---- 2. stamp ---------------------------------------------------------------
step "2. write build_stamp.txt (the build raspberrypi's copy will report)"
if [[ "$DRY" -eq 1 ]]; then
  echo "   would stamp $(python3 "$ROOT/tools/deploy_stamp.py" hash "$ROOT" 2>/dev/null)"
else
  BUILD="$(python3 "$ROOT/tools/deploy_stamp.py" write "$ROOT")"
  echo "   build $BUILD ($(git -C "$ROOT" describe --tags --always --dirty))"
fi

# ---- 3. ssh + rsync -----------------------------------------------------------
step "3. copy to $DEPLOY_HOST:$RDIR (not src/settings.json, not .git)"
echo "   \$ ssh ${SSH_OPTS[*]} $DEPLOY_HOST true"
if [[ "$DRY" -eq 0 ]] && ! ssh "${SSH_OPTS[@]}" "$DEPLOY_HOST" true; then
  echo >&2
  echo "Stopped: cannot ssh to $DEPLOY_HOST without a password." >&2
  echo "One-time setup, on $HERE:" >&2
  if ! ls "$HOME"/.ssh/id_*.pub >/dev/null 2>&1; then
    echo "  ssh-keygen -t ed25519        (press Enter at each question)" >&2
  fi
  echo "  ssh-copy-id $DEPLOY_HOST     (asks for $DEPLOY_HOST's password once)" >&2
  echo "then run this again." >&2
  exit 1
fi
run rsync -a --exclude src/settings.json --exclude .git -e "ssh ${SSH_OPTS[*]}" \
  "$ROOT/" "$DEPLOY_HOST:$RDIR/"

if [[ -z "$PICO_UID" ]]; then
  PIN="$HOME/.config/sandpico/$PROJECT.uid"
  if [[ -f "$PIN" ]]; then
    PICO_UID="$(grep -v '^[[:space:]]*#' "$PIN" | awk 'NF{print $1; exit}')"
  elif [[ "$DRY" -eq 0 ]]; then
    PICO_UID="$(ssh "${SSH_OPTS[@]}" "$DEPLOY_HOST" "grep -v '^[[:space:]]*#' .config/sandpico/$PROJECT.uid 2>/dev/null | awk 'NF{print \$1; exit}'" || true)"
  fi
fi
if [[ -n "$PICO_UID" ]]; then
  echo "   the Pico: UID $PICO_UID, USB $PICO_USB_ID"
elif [[ "$DRY" -eq 1 ]]; then
  echo "   (the Pico's UID: from $TARGET's ~/.config/sandpico/$PROJECT.uid)"
else
  echo "   warning: no pinned UID here or on $TARGET; waiting for any $PICO_USB_ID"
fi

# ---- 4. pico-log off, USB over -----------------------------------------------
step "4. stop $DEPLOY_LOG_UNIT on $TARGET, move the USB"
run ssh "${SSH_OPTS[@]}" "$DEPLOY_HOST" "systemctl --user stop $(q "$DEPLOY_LOG_UNIT")"
STAGE=logstopped
ask "Move the Pico USB to $TARGET, then press Enter"
run ssh "${SSH_OPTS[@]}" "$DEPLOY_HOST" "$REMOTE_CD && $REMOTE_ENV python3 tools/pico_usb.py wait --project $PROJECT --timeout $(q "$DEPLOY_WAIT_S")"
STAGE=onremote

# ---- 5. deploy -----------------------------------------------------------------
step "5. deploy on $TARGET"
run ssh -t "${SSH_OPTS[@]}" "$DEPLOY_HOST" "$REMOTE_CD && $REMOTE_ENV $DEPLOY_CMD"
STAGE=deployed

# ---- 6. back -------------------------------------------------------------------
step "6. back to $HERE"
ask "Press RUN, move the USB back to $HERE, then press Enter"
PICO_SEEN=1
echo "   \$ python3 tools/pico_usb.py wait --timeout $DEPLOY_WAIT_S"
if [[ "$DRY" -eq 0 ]]; then
  PICO_UID="$PICO_UID" PICO_USB_ID="$PICO_USB_ID" \
    python3 "$ROOT/tools/pico_usb.py" wait --project "$PROJECT" --timeout "$DEPLOY_WAIT_S" || PICO_SEEN=0
fi
STAGE=back
run ssh "${SSH_OPTS[@]}" "$DEPLOY_HOST" "systemctl --user start $(q "$DEPLOY_LOG_UNIT")"

READ=""
if [[ "$READBACK" -eq 1 && "$PICO_SEEN" -eq 1 ]]; then
  echo "   sudo: stopping $DEPLOY_READ_UNIT for a moment to read the build from the Pico (may ask for your password)"
  run sudo systemctl stop "$DEPLOY_READ_UNIT"
  echo "   \$ python3 tools/pico_usb.py readback --timeout $DEPLOY_READBACK_S"
  if [[ "$DRY" -eq 0 ]]; then
    READ="$(PICO_UID="$PICO_UID" python3 "$ROOT/tools/pico_usb.py" readback \
              --project "$PROJECT" --timeout "$DEPLOY_READBACK_S" || true)"
  fi
fi
echo "   sudo: restarting $DEPLOY_INGEST_UNITS"
# shellcheck disable=SC2086
run sudo systemctl restart $DEPLOY_INGEST_UNITS
STAGE=finished

step "result"
if [[ "$DRY" -eq 1 ]]; then
  echo "   (dry run: nothing was done)"
  exit 0
fi
GOT="$(sed -n 's/^build=\([^ ]*\).*/\1/p' <<<"$READ")"
if [[ "$PICO_SEEN" -eq 0 ]]; then
  echo "NOT CONFIRMED: the Pico did not come back on USB here. Check its cable, then the status page's build."
elif [[ -z "$GOT" ]]; then
  echo "NOT CONFIRMED: no heartbeat with a build came from the Pico. Deployed $BUILD; check the status page's build."
elif [[ "$GOT" == "$BUILD" ]]; then
  echo "confirmed: the Pico is running $GOT ($READ)"
else
  echo "MISMATCH: the Pico reports $GOT, but $BUILD was deployed. Was RUN pressed after the copy?"
  exit 1
fi
