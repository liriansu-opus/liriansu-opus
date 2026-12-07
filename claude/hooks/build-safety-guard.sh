#!/bin/sh
set -eu
source_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
dest=${1:-"$HOME/.local/bin/lki-safety-guard"}
mkdir -p "$(dirname "$dest")"
tmp=$(mktemp -d "$(dirname "$dest")/.safety-guard.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
if command -v zig >/dev/null && [ "$(zig version)" = 0.14.1 ]; then
    set -- zig
else
    set -- uv run --no-project --with ziglang==0.14.1 python -m ziglang
fi
case "$(uname -s)-$(uname -m)" in
    Darwin-arm64) set -- "$@" build-exe -target aarch64-macos.13.0 ;;
    Darwin-x86_64) set -- "$@" build-exe -target x86_64-macos.13.0 ;;
    *) set -- "$@" build-exe ;;
esac
"$@" "$source_dir/safety-guard.zig" -O ReleaseFast -fstrip "-femit-bin=$tmp/hook"
mv -f "$tmp/hook" "$dest"
