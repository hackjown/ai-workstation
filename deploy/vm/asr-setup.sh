#!/usr/bin/env bash
# Local Chinese call transcription (通话录音转文字 ›「云电脑本地（FunASR）」) on an AI Workstation computer — made for the
# InstaBox cloud machine (Debian, 4 vCPU / 8 GiB, 20 GB disk, no GPU). FunASR on a CPU-only torch, models
# paraformer-zh + fsmn-vad + ct-punc + cam++ (speakers) from ModelScope (~2.3 GB: paraformer 0.95 + ct-punc large 1.1 + vad/cam++ small; torch CPU + funasr venv ~1.2 GB), served by deploy/vm/asr-server.py
# as ONE resident process on 127.0.0.1 (models loaded once; it exits after 30 idle minutes and comes back on demand).
#
#   asr-setup.sh install [--update]  start the install in the background (marks it wanted); see `status`
#   asr-setup.sh status              one line: READY v<n> | INSTALLING <step> | FAILED <reason> | NONE
#   asr-setup.sh info                JSON: status, disk free, memory, model sizes, server health
#   asr-setup.sh auto                what aiw-cloud.sh ensure / vm-agent call: install only when wanted and the
#                                    marker of this version is missing and no install runs and it did not fail
#   asr-setup.sh start|stop          the resident server
#   asr-setup.sh submit <file> <job> [speakers]  (speakers -1 = one channel / one person, no cam++)
#                                    queue one recording (inside ~/workspace/.aiw-callrec) -> {"ok":true,...}
#   asr-setup.sh result <job>        {"state":"queued|loading|running|done|error",...}
#   asr-setup.sh clean [<job>]       remove a job's files (or every file of the jobs folder)
#
# The AIW API copies this script and asr-server.py to ~/.config/aiw/ before it calls them, so a machine set up from an
# older checkout still runs the API's version. Nothing is installed until someone asks for it (the 设置 button, or the
# first local transcription), because the models are big. pip index: AIW_PIP_INDEX (else PyPI, then the Tsinghua mirror);
# torch CPU wheels: download.pytorch.org/whl/cpu, then the Aliyun mirror.
set -u
VER=1
S=$HOME/.config/aiw
ST=$S/asr.status
LOG=$S/asr.log
MARK=$S/asr-ready-v$VER
WANT=$S/asr-wanted
V=${AIW_ASR_VENV:-$HOME/.aiw-asr-venv}
JOBS=$HOME/workspace/.aiw-callrec
PORT=${AIW_ASR_PORT:-17861}
NEED_GB=${AIW_ASR_NEED_GB:-6}
HERE=$(cd "$(dirname "$0")" && pwd)
SRV=$HERE/asr-server.py
[ -f "$SRV" ] || SRV=$HOME/ai-workstation/deploy/vm/asr-server.py
mkdir -p "$S" "$JOBS"; chmod 700 "$JOBS" 2>/dev/null

step() { echo "INSTALLING $1" > "$ST"; echo "== $(date '+%F %T') $1" >> "$LOG"; }
fail() { echo "FAILED $1" > "$ST"; echo "!! $(date '+%F %T') FAILED $1" >> "$LOG"; return 1; }
free_gb() { df -Pk "$HOME" | awk 'NR==2{printf "%.1f", $4/1048576}'; }
mem_gb() { awk '/MemTotal/{printf "%.1f", $2/1048576}' /proc/meminfo; }

status() {
  if [ -f "$MARK" ]; then echo "READY v$VER"; elif [ -s "$ST" ]; then head -1 "$ST"; else echo NONE; fi
}

pip_i() {  # pip_i <args...>: PyPI (or AIW_PIP_INDEX), then the Tsinghua mirror
  if [ -n "${AIW_PIP_INDEX:-}" ]; then "$V/bin/pip" install --no-cache-dir -q -i "$AIW_PIP_INDEX" "$@" >>"$LOG" 2>&1; return; fi
  "$V/bin/pip" install --no-cache-dir -q --timeout 60 "$@" >>"$LOG" 2>&1 && return 0
  echo "-- PyPI failed, retrying with the Tsinghua mirror" >>"$LOG"
  "$V/bin/pip" install --no-cache-dir -q --timeout 60 -i https://pypi.tuna.tsinghua.edu.cn/simple "$@" >>"$LOG" 2>&1
}

do_install() {
  : > "$LOG"
  echo "aiw asr-setup v$VER on $(hostname) $(nproc) cpu, $(mem_gb) GB RAM, $(free_gb) GB free" >> "$LOG"
  step "检查磁盘和内存"
  fg=$(free_gb)
  if [ ! -x "$V/bin/python" ] && awk -v f="$fg" -v n="$NEED_GB" 'BEGIN{exit !(f < n)}'; then
    fail "磁盘空间不足：剩余 ${fg} GB，本地转写（torch CPU + 4 个模型）需要至少 ${NEED_GB} GB"; return 1
  fi
  awk -v m="$(mem_gb)" 'BEGIN{exit !(m < 5.5)}' && echo "warning: only $(mem_gb) GB RAM; FunASR needs ~2-3 GB while it runs" >> "$LOG"
  step "ffmpeg"
  if ! command -v ffmpeg >/dev/null; then
    if [ "$(id -u)" = 0 ]; then SUDO=""; elif sudo -n true 2>/dev/null; then SUDO="sudo -n"; else SUDO=none; fi
    if [ "$SUDO" != none ]; then
      $SUDO env DEBIAN_FRONTEND=noninteractive apt-get update -qq >>"$LOG" 2>&1
      $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends ffmpeg >>"$LOG" 2>&1 \
        || echo "ffmpeg install failed: m4a recordings cannot be decoded" >> "$LOG"
    else
      echo "no password-less sudo: ffmpeg not installed (m4a recordings cannot be decoded)" >> "$LOG"
    fi
  fi
  step "Python 环境"
  [ -x "$V/bin/python" ] || python3 -m venv "$V" >>"$LOG" 2>&1 || { fail "建 Python venv 失败（python3-venv 没装？）"; return 1; }
  "$V/bin/pip" install -q -U pip wheel >>"$LOG" 2>&1
  step "torch（CPU 版，约 200 MB）"
  if ! "$V/bin/python" -c "import torch, torchaudio" 2>/dev/null || [ "${UPDATE:-0}" = 1 ]; then
    "$V/bin/pip" install --no-cache-dir -q --timeout 60 ${UPDATE:+-U} torch torchaudio --index-url https://download.pytorch.org/whl/cpu >>"$LOG" 2>&1 \
      || { echo "-- download.pytorch.org failed, retrying with the Aliyun mirror" >>"$LOG";
           "$V/bin/pip" install --no-cache-dir -q --timeout 60 torch torchaudio -f https://mirrors.aliyun.com/pytorch-wheels/cpu/ \
             -i https://mirrors.aliyun.com/pypi/simple >>"$LOG" 2>&1; } \
      || { fail "安装 torch（CPU）失败：$(grep -iE 'error|no space' "$LOG" | tail -1 | cut -c1-160)"; return 1; }
  fi
  step "FunASR + ModelScope"
  pip_i ${UPDATE:+-U} funasr modelscope || { fail "安装 funasr/modelscope 失败：$(grep -iE 'error|no space' "$LOG" | tail -1 | cut -c1-160)"; return 1; }
  step "连接 ModelScope"
  code=$(curl -sS -m 20 -o /dev/null -w '%{http_code}' https://www.modelscope.cn/api/v1/models/iic/speech_fsmn_vad_zh-cn-16k-common-pytorch 2>>"$LOG")
  case "$code" in
    2*|3*) ;;
    000|"") fail "连不上 ModelScope（www.modelscope.cn）：$(tail -1 "$LOG" | cut -c1-160)"; return 1 ;;
    *) fail "ModelScope 返回 HTTP $code（www.modelscope.cn），模型下载不了"; return 1 ;;
  esac
  fg=$(free_gb)
  awk -v f="$fg" 'BEGIN{exit !(f < 2.5)}' && { fail "磁盘空间不足：剩余 ${fg} GB，模型约 2.3 GB"; return 1; }
  step "模型 0/4"
  out=$(TQDM_DISABLE=1 "$V/bin/python" "$SRV" download 2>>"$LOG")
  [ $? = 0 ] || { fail "模型下载失败：$(echo "$out" | tail -1 | cut -c1-200)"; return 1; }
  step "自检（加载模型并转写 1 秒静音）"
  stop_srv
  out=$(timeout 900 "$V/bin/python" "$SRV" selftest 2>>"$LOG" | tail -1)
  echo "selftest: $out" >> "$LOG"
  echo "$out" > "$S/asr-selftest.json"
  echo "$out" | grep -q '"ok": true' || { fail "自检失败：$(echo "$out" | sed -n 's/.*"error": "\([^"]*\)".*/\1/p' | cut -c1-200)"; return 1; }
  rm -f "$S"/asr-ready-v*; touch "$MARK"
  echo "READY v$VER" > "$ST"
  start_srv >/dev/null
}

running() { curl -s -m 3 "http://127.0.0.1:$PORT/health" 2>/dev/null; }

srv_ver() { sed -n 's/^VER = \([0-9]*\).*/\1/p' "$SRV" | head -1; }

start_srv() {
  h=$(running)
  # a resident server older than the asr-server.py the API just copied (and idle): restart it so new options apply
  if [ -n "$h" ] && ! echo "$h" | grep -q "\"ver\": $(srv_ver)[,}]" && echo "$h" | grep -q '"busy": false' \
     && echo "$h" | grep -q '"queued": 0[,}]'; then
    stop_srv; h=""
  fi
  [ -n "$h" ] && { echo "$h"; return 0; }
  [ -f "$MARK" ] || { echo '{"ok":false,"state":"not_installed","error":"本地转写还没安装"}'; return 1; }
  ( cd "$JOBS" && setsid nohup "$V/bin/python" "$SRV" serve >"$S/asr-server.log" 2>&1 </dev/null & ) >/dev/null 2>&1 </dev/null
  for _ in $(seq 1 20); do h=$(running); [ -n "$h" ] && { echo "$h"; return 0; }; sleep 0.5; done
  echo "{\"ok\":false,\"state\":\"error\",\"error\":\"本地转写服务没起来：$(tail -2 "$S/asr-server.log" 2>/dev/null | tr '\n"' '  ' | cut -c1-160)\"}"
  return 1
}

stop_srv() { pkill -f "asr-server.py serve" 2>/dev/null; sleep 0.5; }

submit() {  # submit <file> <job> [speakers]
  f=$1; job=$2; spk=$(echo "${3:-}" | tr -cd '0-9-')
  start_srv >/dev/null || { start_srv; return 1; }
  extra=""; [ -n "$spk" ] && extra=",\"speakers\":$spk"
  curl -s -m 15 -X POST -H 'Content-Type: application/json' \
    --data "{\"path\":\"$f\",\"job\":\"$job\"$extra}" "http://127.0.0.1:$PORT/submit" \
    || echo '{"ok":false,"error":"本地转写服务没有响应"}'
}

result() {
  r=$(curl -s -m 10 "http://127.0.0.1:$PORT/result?job=$1")
  if [ -z "$r" ]; then
    if [ -f "$JOBS/$1.json" ]; then echo '{"state":"done"}'; else echo '{"state":"error","error":"本地转写服务已退出（可能内存不足被系统结束），请重试"}'; fi
  else echo "$r"; fi
}

clean() {
  if [ -n "${1:-}" ]; then j=$(echo "$1" | tr -cd 'A-Za-z0-9_-'); [ -n "$j" ] && rm -f "$JOBS/$j".* "$JOBS/.$j".*
  else find "$JOBS" -maxdepth 1 -type f -delete 2>/dev/null; fi
  echo '{"ok":true}'
}

info() {
  models=$(du -sm "${MODELSCOPE_CACHE:-$HOME/.cache/modelscope}" 2>/dev/null | cut -f1)
  venv=$(du -sm "$V" 2>/dev/null | cut -f1)
  h=$(running); [ -n "$h" ] || h=null
  st=$(status | sed 's/"/\\"/g')
  printf '{"status":"%s","ver":%s,"free_gb":%s,"mem_gb":%s,"models_mb":%s,"venv_mb":%s,"wanted":%s,"installing":%s,"server":%s,"selftest":%s}\n' \
    "$st" "$VER" "$(free_gb)" "$(mem_gb)" "${models:-0}" "${venv:-0}" "$([ -f "$WANT" ] && echo true || echo false)" \
    "$(pgrep -f 'asr-setup.sh install-run' >/dev/null && echo true || echo false)" "$h" "$(cat "$S/asr-selftest.json" 2>/dev/null || echo null)"
}

case "${1:-status}" in
  install)
    touch "$WANT"
    if pgrep -f "asr-setup.sh install-run" >/dev/null; then status; exit 0; fi
    [ "${2:-}" = "--update" ] && rm -f "$MARK"
    echo "INSTALLING 开始" > "$ST"
    UPDATE=$([ "${2:-}" = "--update" ] && echo 1 || echo "") setsid nohup bash "$0" install-run >/dev/null 2>&1 </dev/null &
    echo "INSTALLING 开始" ;;
  install-run) do_install ;;
  auto)
    [ -f "$WANT" ] || exit 0
    [ -f "$MARK" ] && exit 0
    pgrep -f "asr-setup.sh install-run" >/dev/null && exit 0
    grep -q '^FAILED' "$ST" 2>/dev/null && exit 0   # a failed install waits for the 设置 button (no retry loop)
    echo "INSTALLING 开始" > "$ST"
    setsid nohup bash "$0" install-run >/dev/null 2>&1 </dev/null & ;;
  status) status ;;
  info) info ;;
  start) start_srv ;;
  stop) stop_srv; echo '{"ok":true}' ;;
  submit) submit "${2:?file}" "${3:?job}" "${4:-}" ;;
  result) result "${2:?job}" ;;
  clean) clean "${2:-}" ;;
  *) sed -n '2,20p' "$0"; exit 1 ;;
esac
