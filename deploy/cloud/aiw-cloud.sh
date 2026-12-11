#!/usr/bin/env bash
# Turns a cloud machine (InstaBox agent-browser: Debian, sudo, Xvnc desktop on :1) into an AI Workstation
# computer: the same vm-agent, LibreCAD + Chinese font and tools as the Proxmox VM (deploy/vm/setup-vm.sh).
# The AIW API runs it through the provider's exec API; nothing here needs systemd.
#   aiw-cloud.sh install   long: apt, repo, venv, LibreCAD font; runs in the background, see `status`
#   aiw-cloud.sh ensure    fast, idempotent: screen size + vm-agent running (after a stop/start or a reboot)
#   aiw-cloud.sh status    one line: INSTALLING <step> | INSTALLED | FAILED <step> | NONE
# env: VM_AGENT_TOKEN (required for ensure), AIW_REPO_URL, AIW_SCREEN (default 1600x900), AIW_DISPLAY (:1)
set -u
REPO_URL=${AIW_REPO_URL:-https://github.com/hackjown/ai-workstation.git}
R=$HOME/ai-workstation
V=$HOME/.aiw-venv
S=$HOME/.config/aiw
ST=$S/cloud-install.status
LOG=$S/cloud-install.log
DISP=${AIW_DISPLAY:-:1}
# Leave empty by default so InstaBox VMs keep their native Xvnc preferred mode (e.g. 1280x720, matching XFCE panel/workarea 100% edge-to-edge with zero black borders)
SCREEN=${AIW_SCREEN:-}
mkdir -p "$S" "$HOME/workspace/downloads"

step() { echo "INSTALLING $1" > "$ST"; echo "== $1" >> "$LOG"; }

do_install() {
  : > "$LOG"
  step apt
  if ! command -v librecad >/dev/null || ! command -v xclip >/dev/null; then
    sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq >>"$LOG" 2>&1
    sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv git curl xdotool x11-utils x11-xserver-utils \
      wmctrl scrot fonts-noto-cjk librecad xclip at-spi2-core gir1.2-atspi-2.0 python3-gi >>"$LOG" 2>&1 || { echo "FAILED apt" > "$ST"; return 1; }
  fi
  step office
  if ! command -v soffice >/dev/null && [ -z "${AIW_NO_OFFICE:-}" ]; then
    sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq >>"$LOG" 2>&1
    sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends libreoffice-writer libreoffice-calc \
      libreoffice-impress libreoffice-gtk3 libreoffice-l10n-zh-cn python3-openpyxl python3-docx python3-matplotlib \
      python3-ezdxf poppler-utils imagemagick >>"$LOG" 2>&1 || echo "office install failed (non-fatal)" >>"$LOG"
  fi
  step repo
  if [ -d "$R/.git" ]; then git -C "$R" pull -q --ff-only >>"$LOG" 2>&1 || true
  else git clone -q --depth 1 "$REPO_URL" "$R" >>"$LOG" 2>&1 || { echo "FAILED repo" > "$ST"; return 1; }; fi
  step venv
  [ -x "$V/bin/python" ] || python3 -m venv "$V" >>"$LOG" 2>&1
  "$V/bin/pip" install -q -U pip >>"$LOG" 2>&1
  "$V/bin/pip" install -q -r "$R/vm-agent/requirements.txt" fonttools >>"$LOG" 2>&1 || { echo "FAILED venv" > "$ST"; return 1; }
  step librecad
  DISPLAY=$DISP bash "$R/deploy/vm/librecad-setup.sh" >>"$LOG" 2>&1 || true
  step browser
  "$V/bin/python" -m playwright install chromium >>"$LOG" 2>&1 || true
  step motion   # huashu-motion videos: node 22, chrome, ffmpeg, uv (task-247)
  bash "$R/deploy/vm/motion-setup.sh" >>"$LOG" 2>&1 || true
  if [ "${AIW_BROWSEROS:-0}" = 1 ]; then   # optional: BrowserOS neo (amd64 only); also 设置 › 电脑 › BrowserOS › 安装
    step browseros
    DISPLAY=$DISP bash "$R/deploy/vm/browseros-setup.sh" install >>"$LOG" 2>&1 || true
  fi
  DISPLAY=$DISP desktop_icons >>"$LOG" 2>&1 || true
  echo INSTALLED > "$ST"
  toolbox_bg
}

desktop_icons() {  # "打开桌面上的 LibreCAD": put launchers on the XFCE desktop
  D=$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop"); mkdir -p "$D"
  for a in librecad libreoffice-writer libreoffice-calc; do
    f=/usr/share/applications/$a.desktop; [ -f "$f" ] || continue
    cp -f "$f" "$D/"; chmod +x "$D/$a.desktop"
    gio set "$D/$a.desktop" metadata::trusted true 2>/dev/null || true
  done
}

screen_size() {
  export DISPLAY=$DISP
  xdpyinfo >/dev/null 2>&1 || return 0
  xr=$(xrandr --current 2>/dev/null) || return 0
  out=$(printf '%s\n' "$xr" | awk '/ connected/{print $1; exit}')
  [ -n "$out" ] || return 0
  act=$(printf '%s\n' "$xr" | awk -v o="$out" '$1==o { for (i=2;i<=NF;i++) if ($i ~ /^[0-9]+x[0-9]+\+[0-9]+\+[0-9]+$/) { split($i,a,"+"); print a[1]; exit } }')
  # Preferred native mode of the Xvnc output (line with `+`, e.g. 1280x720) — matches XFCE's boot workarea edge-to-edge
  pref=$(printf '%s\n' "$xr" | awk -v o="$out" '$1==o{in_o=1;next} /^[^ ]/{in_o=0} in_o && /\+/{print $1; exit}')
  cur=$(xdpyinfo | awk '/dimensions:/{print $2}')

  if [ -n "$SCREEN" ]; then
    if [ "$act" != "$SCREEN" ]; then
      w=${SCREEN%x*}; h=${SCREEN#*x}
      if ! printf '%s\n' "$xr" | grep -q "^ *$SCREEN "; then
        ml=$(cvt "$w" "$h" 60 2>/dev/null | sed -n 's/^Modeline "[^"]*" *//p')
        [ -n "$ml" ] && xrandr --newmode "$SCREEN" $ml 2>/dev/null || true
        xrandr --addmode "$out" "$SCREEN" 2>/dev/null || true
      fi
      xrandr --output "$out" --mode "$SCREEN" 2>/dev/null || true
      xr=$(xrandr --current 2>/dev/null) || return 0
      act=$(printf '%s\n' "$xr" | awk -v o="$out" '$1==o { for (i=2;i<=NF;i++) if ($i ~ /^[0-9]+x[0-9]+\+[0-9]+\+[0-9]+$/) { split($i,a,"+"); print a[1]; exit } }')
      cur=$(xdpyinfo | awk '/dimensions:/{print $2}')
    fi
    if [ -n "$act" ] && [ -n "$cur" ] && [ "$cur" != "$act" ]; then
      xrandr --fb "$act" 2>/dev/null || true
    fi
    return 0
  fi

  # Default (no AIW_SCREEN override): keep native preferred mode and heal VMs previously stretched to 1600x900
  # (where XFCE panel/workarea stayed 1280x720 inside a 1600x900 screen, leaving 20% black right & bottom borders).
  target=${pref:-$act}
  if [ -n "$target" ] && { [ "$act" != "$target" ] || [ "$cur" != "$target" ]; }; then
    xrandr --output "$out" --mode "$target" --fb "$target" 2>/dev/null || xrandr --fb "$target" 2>/dev/null || true
    # Refresh XFCE panel & desktop so workarea fills 100% of the healed screen
    xfce4-panel -r >/dev/null 2>&1 || true
    xfdesktop --reload >/dev/null 2>&1 || true
  fi
}

toolbox_bg() {  # everyday conversion tools (deploy/vm/toolbox-setup.sh), installed once in the background
  ls "$S"/toolbox-ready-v* >/dev/null 2>&1 && return 0
  pgrep -f "toolbox-setup.sh" >/dev/null && return 0
  ( setsid nohup bash -c "git -C '$R' pull -q --ff-only >>'$S/toolbox.log' 2>&1; \
      [ -f '$R/deploy/vm/toolbox-setup.sh' ] && bash '$R/deploy/vm/toolbox-setup.sh' install" \
      >/dev/null 2>&1 </dev/null & )
}

asr_bg() {  # local call transcription (deploy/vm/asr-setup.sh): only once someone asked for it (asr-wanted), in the
  # background; a new script version (marker asr-ready-v<n>) updates it. The API keeps its own copy in $S.
  [ -f "$S/asr-wanted" ] || return 0
  A=$S/asr-setup.sh; [ -f "$A" ] || A=$R/deploy/vm/asr-setup.sh; [ -f "$A" ] || return 0
  ( setsid nohup bash "$A" auto >/dev/null 2>&1 </dev/null & )
}

do_ensure() {
  : "${VM_AGENT_TOKEN:?VM_AGENT_TOKEN missing}"
  [ "$(cat "$ST" 2>/dev/null)" = INSTALLED ] || { echo "NOT_INSTALLED $(cat "$ST" 2>/dev/null)"; return 2; }
  # newest code from main; AIW_REV in the env makes the check below restart an agent still running older code
  # (an agent started before the BrowserOS release never reports BrowserOS, so 设置 showed 未检测)
  [ -d "$R/.git" ] && timeout 25 git -C "$R" pull -q --ff-only >/dev/null 2>&1
  REV=$(git -C "$R" rev-parse --short HEAD 2>/dev/null || echo unknown)
  umask 077
  cat > "$S/vm-agent.env" <<ENV
VM_AGENT_TOKEN=$VM_AGENT_TOKEN
AIW_REV=$REV
VM_AGENT_BACKEND=x11
VM_AGENT_FILES_ROOT=$HOME/workspace
VM_AGENT_WORKDIR=$HOME/workspace
PYTHONPATH=$R/protocols:$R/vm-agent
DISPLAY=$DISP
GTK_MODULES=gail:atk-bridge
QT_ACCESSIBILITY=1
ACCESSIBILITY_ENABLED=1
NO_AT_BRIDGE=0
ENV
  umask 022
  screen_size
  toolbox_bg
  asr_bg
  [ -x /usr/bin/browserclaw ] && DISPLAY=$DISP bash "$R/deploy/vm/browseros-setup.sh" start >/dev/null 2>&1 &
  [ -f "$(xdg-user-dir DESKTOP 2>/dev/null || echo $HOME/Desktop)/librecad.desktop" ] || DISPLAY=$DISP desktop_icons >/dev/null 2>&1 || true
  # restart when the token or the code changed (a new API host, a git pull) or the agent died
  if pgrep -f "vm_agent.server.websocket" >/dev/null && cmp -s "$S/vm-agent.env" "$S/vm-agent.env.running"; then
    echo AGENT_UP; return 0
  fi
  pkill -f "vm_agent.server.websocket" 2>/dev/null; sleep 1
  cp "$S/vm-agent.env" "$S/vm-agent.env.running"
  ( set -a; . "$S/vm-agent.env"; set +a; cd "$HOME/workspace" &&
    setsid nohup "$V/bin/python" -m vm_agent.server.websocket --host 0.0.0.0 --port 8765 >"$S/vm-agent.log" 2>&1 </dev/null & ) \
    >/dev/null 2>&1 </dev/null   # detach fully: a caller reading our output to EOF (`| tail`, a shell exec) must not wait on the agent
  for _ in $(seq 1 20); do
    ss -ltn 2>/dev/null | grep -q ':8765 ' && { echo AGENT_STARTED; return 0; }
    sleep 0.5
  done
  echo "AGENT_FAILED $(tail -3 "$S/vm-agent.log" 2>/dev/null | tr '\n' ' ')"; return 1
}

case "${1:-status}" in
  install)
    if grep -q '^INSTALLING' "$ST" 2>/dev/null && pgrep -f "aiw-cloud.sh install-run" >/dev/null; then cat "$ST"; exit 0; fi
    echo "INSTALLING start" > "$ST"
    setsid nohup bash "$0" install-run >/dev/null 2>&1 </dev/null &
    echo "INSTALLING start" ;;
  install-run) do_install ;;
  ensure) do_ensure ;;
  status) cat "$ST" 2>/dev/null || echo NONE; [ -f "$LOG" ] && grep -q FAILED "$ST" 2>/dev/null && tail -5 "$LOG" ;;
  *) echo "usage: $0 install|ensure|status"; exit 1 ;;
esac
