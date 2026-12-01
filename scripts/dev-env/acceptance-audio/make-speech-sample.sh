#!/usr/bin/env bash
# 生成验收用的真实语音样本（macOS 内置 TTS）。
#
# 为什么必须有这个脚本：合成正弦音/静音会被 Silero VAD 判成「无语音」，执行产生空转写
# （{"text":""}）且**不发出引擎调用**；拿它做「文本非空」的验收或引擎故障演练会假绿。
# 见 docs/validation/2026-12-01-cluster-fault-drills.md §2.2 与 #1344。
#
# 产物：speech-sample-en.wav（16 kHz 单声道 16-bit，约 7.3 s）。
# 来源：Apple `say` 的 Samantha 语音，文本是本仓库自己写的一句话；属**合成语音**，
# 不含任何真人录音，只用于本仓库的验收与演练。
#
# 用法：scripts/dev-env/acceptance-audio/make-speech-sample.sh [目标路径]
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
target=${1:-"$here/speech-sample-en.wav"}
text="The first paragraph describes how the system admits a job, and the second paragraph explains what happens when the engine is unreachable."

if [[ $(uname -s) != Darwin ]]; then
  echo "this generator uses macOS say; on other hosts supply a 16 kHz mono speech wav" >&2
  exit 1
fi

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
say -v Samantha -o "$tmp/sample.aiff" "$text"
afconvert -f WAVE -d LEI16@16000 -c 1 "$tmp/sample.aiff" "$target"
python3 - "$target" <<'PY'
import sys, wave
with wave.open(sys.argv[1]) as handle:
    seconds = handle.getnframes() / handle.getframerate()
    print(f"{sys.argv[1]}: {handle.getnchannels()}ch {handle.getframerate()}Hz "
          f"{handle.getsampwidth() * 8}bit {seconds:.2f}s")
PY
