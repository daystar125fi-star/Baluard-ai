#!/bin/sh
# Download only the official public YOLOX-S artifact, never send snapshots.
set -eu
cd "$(dirname "$0")"
umask 022
mkdir -p models
model=models/yolox_s.onnx
expected=c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063
if [ -f "$model" ]; then
    printf '%s  %s\n' "$expected" "$model" | sha256sum -c -
    exit
fi
tmp=$(mktemp models/.yolox_s.XXXXXX)
trap 'rm -f "$tmp"' EXIT HUP INT TERM
curl -fL --retry 3 --connect-timeout 10 --max-time 180 \
    https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_s.onnx -o "$tmp"
printf '%s  %s\n' "$expected" "$tmp" | sha256sum -c -
chmod 644 "$tmp"
mv "$tmp" "$model"
