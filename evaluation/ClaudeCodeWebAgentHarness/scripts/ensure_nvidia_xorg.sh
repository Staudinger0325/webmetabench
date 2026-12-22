#!/usr/bin/env bash
set -euo pipefail

DISPLAY_VALUE="${WEB_EVAL_NVIDIA_DISPLAY:-:99}"
DISPLAY_NUMBER="${DISPLAY_VALUE#:}"
DISPLAY_NUMBER="${DISPLAY_NUMBER%%.*}"
RUNTIME_DIR="${WEB_EVAL_NVIDIA_XORG_RUNTIME:-/run/web-meta-eval}"
CONFIG_PATH="${RUNTIME_DIR}/nvidia-xorg-${DISPLAY_NUMBER}.conf"
LOG_PATH="${RUNTIME_DIR}/nvidia-xorg-${DISPLAY_NUMBER}.log"
PID_PATH="${RUNTIME_DIR}/nvidia-xorg-${DISPLAY_NUMBER}.pid"
SOCKET_PATH="/tmp/.X11-unix/X${DISPLAY_NUMBER}"

if DISPLAY="$DISPLAY_VALUE" xdpyinfo >/dev/null 2>&1; then
  exit 0
fi

if [[ "$EUID" -ne 0 ]]; then
  echo "NVIDIA Xorg ${DISPLAY_VALUE} is not running; start it as root with $0." >&2
  exit 1
fi
if ! command -v nvidia-smi >/dev/null 2>&1; then
  echo "nvidia-smi is unavailable; NVIDIA browser mode cannot start." >&2
  exit 1
fi
if [[ ! -x /usr/lib/xorg/Xorg ]]; then
  echo "Xorg is unavailable; install xserver-xorg-core first." >&2
  exit 1
fi

install -d -m 0755 "$RUNTIME_DIR"
install -d -m 1777 /tmp/.X11-unix

mapfile -t GPU_BUSES < <(nvidia-smi --query-gpu=pci.bus_id --format=csv,noheader)
if [[ "${#GPU_BUSES[@]}" -eq 0 ]]; then
  echo "No NVIDIA GPU is visible." >&2
  exit 1
fi

PCI_BUS="$(printf '%s' "${GPU_BUSES[0]}" | tr '[:upper:]' '[:lower:]')"
PCI_PARTS="$(sed -E 's/^[0-9a-f]+:([0-9a-f]+):([0-9a-f]+)\.([0-9]+)$/\1 \2 \3/' <<<"$PCI_BUS")"
read -r BUS_HEX DEVICE_HEX FUNCTION <<<"$PCI_PARTS"
BUS_DECIMAL=$((16#$BUS_HEX))
DEVICE_DECIMAL=$((16#$DEVICE_HEX))

cat >"$CONFIG_PATH" <<EOF
Section "ServerFlags"
    Option "AutoAddGPU" "false"
EndSection
Section "ServerLayout"
    Identifier "Layout0"
    Screen 0 "Screen0"
EndSection
Section "Device"
    Identifier "Device0"
    Driver "nvidia"
    BusID "PCI:${BUS_DECIMAL}:${DEVICE_DECIMAL}:${FUNCTION}"
    Option "AllowEmptyInitialConfiguration" "True"
    Option "UseDisplayDevice" "None"
EndSection
Section "Screen"
    Identifier "Screen0"
    Device "Device0"
    DefaultDepth 24
    SubSection "Display"
        Depth 24
        Virtual 1920 1080
    EndSubSection
EndSection
EOF

if [[ -f "$PID_PATH" ]]; then
  OLD_PID="$(cat "$PID_PATH" 2>/dev/null || true)"
  if [[ -n "$OLD_PID" ]] && kill -0 "$OLD_PID" 2>/dev/null; then
    kill "$OLD_PID" 2>/dev/null || true
    sleep 1
  fi
fi
rm -f "/tmp/.X${DISPLAY_NUMBER}-lock" "$SOCKET_PATH"

nohup /usr/lib/xorg/Xorg "$DISPLAY_VALUE" \
  -noreset \
  -nolisten tcp \
  -config "$CONFIG_PATH" \
  -logfile "$LOG_PATH" \
  </dev/null >"${LOG_PATH}.stdout" 2>&1 &
XORG_PID=$!
echo "$XORG_PID" >"$PID_PATH"

for _ in $(seq 1 40); do
  if DISPLAY="$DISPLAY_VALUE" xdpyinfo >/dev/null 2>&1; then
    exit 0
  fi
  if ! kill -0 "$XORG_PID" 2>/dev/null; then
    break
  fi
  sleep 0.25
done

tail -n 80 "$LOG_PATH" >&2 || true
echo "NVIDIA Xorg ${DISPLAY_VALUE} failed to start." >&2
exit 1
