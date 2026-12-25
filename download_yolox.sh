#!/bin/sh
# Download official public YOLOX artifacts, never send snapshots.
set -eu
cd "$(dirname "$0")"
umask 022
mkdir -p models
variant=${1:-l}
case "$variant" in
    s) expected=c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063 ;;
    m) expected=21ff6cfdeb53b013bac2249599e55f00bff3cfdfdab37ed7a4620818c1d15b3f ;;
    l) expected=7860ae79de6c89a3c1eb72ae9a2756c0ccfbe04b7791bb5880afabd97855a411 ;;
    *) echo "Usage: $0 [s|m|l]" >&2; exit 2 ;;
esac
model="models/yolox_${variant}.onnx"
if [ -f "$model" ]; then
    printf '%s  %s\n' "$expected" "$model" | sha256sum -c -
    exit
fi
tmp=$(mktemp "models/.yolox_${variant}.XXXXXX")
trap 'rm -f "$tmp"' EXIT HUP INT TERM
curl -fL --retry 3 --connect-timeout 10 --max-time 180 \
    "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_${variant}.onnx" -o "$tmp"
printf '%s  %s\n' "$expected" "$tmp" | sha256sum -c -
chmod 644 "$tmp"
mv "$tmp" "$model"
