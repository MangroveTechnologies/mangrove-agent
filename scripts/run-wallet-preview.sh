#!/bin/sh
# Local, synthetic-only Tauri UI. Never installs or restarts custody.
set -eu
repo_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
if ! command -v cargo >/dev/null 2>&1; then
    tools_dir=$(dirname -- "$repo_dir")/.mangrove-build-tools
    if [ ! -x "$tools_dir/cargo/bin/cargo" ]; then
        echo 'Rust is required. Install the official Rust toolchain before running this local preview.' >&2
        exit 1
    fi
    export CARGO_HOME="$tools_dir/cargo"
    export RUSTUP_HOME="$tools_dir/rustup"
    export PATH="$CARGO_HOME/bin:$PATH"
fi
cd "$repo_dir/desktop"
if [ ! -d node_modules ]; then
    echo 'Run npm ci in the desktop directory first.' >&2
    exit 1
fi
exec npm run desktop:dev
