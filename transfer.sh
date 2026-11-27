#!/bin/bash
# transfer.sh PAYLOAD [--keep] -- type $HOME/PAYLOAD via HID, then Ctrl+S (save on dev),
# then power off the Pi. Run detached, it must survive the SSH link dropping:
#   setsid nohup bash ~/transfer.sh p2-p3-full.txt >/dev/null 2>&1 &
# --keep: skip the poweroff (e.g. when more patch files will be typed afterwards).
# If typing fails or is killed, NOTHING is saved and the Pi stays up for resume.
# Abort mid-run:  sudo kill $(cat ~/transfer-<name>.pid)   (trap releases keys)
set -u
PAY="$1"
KEEP=0
[ "${2:-}" = "--keep" ] && KEEP=1
BASE="${PAY%.txt}"
LOG="$HOME/transfer-$BASE.log"
PIDF="$HOME/transfer-$BASE.pid"
echo $$ > "$PIDF"
{
  echo "=== start $(date -Is) payload=$PAY ==="
  echo "chars: $(wc -m < "$HOME/$PAY")  lines: $(wc -l < "$HOME/$PAY")"
  echo "=== ud state: $(cat /sys/class/udc/*/state 2>/dev/null) ==="
} > "$LOG"

release() { sudo -n ~/hid-release.sh; }
trap 'release; echo "=== aborted: keys released $(date -Is) ===" >> "$LOG"; exit 143' TERM INT

cd "$HOME" || exit 1
sudo -n "$HOME/.venv/bin/python" -u "$HOME/main.py" "$HOME/$PAY" \
  --key-press-sleep 0.006 --key-release-sleep 0.010 >> "$LOG" 2>&1
rc=$?
echo "=== typing exit $rc $(date -Is) ===" >> "$LOG"
if [ "$rc" -ne 0 ]; then
  release
  echo "=== FAILED: nothing saved, pi left UP for resume (see transfer-$BASE.log) ===" >> "$LOG"
  exit "$rc"
fi

# step 2: Ctrl+S in the target editor to save the file (left Ctrl modifier 0x01, keycode s 0x16)
sleep 2
sudo -n bash -c "printf \"\\x01\\x00\\x00\\x16\\x00\\x00\\x00\\x00\" > /dev/hidg0"
sleep 0.3
release
sleep 2
echo "=== Ctrl+S sent $(date -Is) ===" >> "$LOG"

# step 3: power off (unless --keep)
if [ "$KEEP" = "1" ]; then
  echo "=== done, keeping pi up (--keep) $(date -Is) ===" >> "$LOG"
  exit 0
fi
sleep 3
sync
echo "=== powering off $(date -Is) ===" >> "$LOG"
sudo -n poweroff
