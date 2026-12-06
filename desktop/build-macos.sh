#!/bin/sh
set -eu

cd "$(dirname "$0")/.."
if [ "$(uname -s)" != Darwin ] || [ "$(uname -m)" != arm64 ]; then
    echo "请在 Apple Silicon Mac 上构建。" >&2
    exit 1
fi

make_dmg=0
include_local_assets=0
for arg in "$@"; do
    case "$arg" in
        --dmg) make_dmg=1 ;;
        --include-local-assets) include_local_assets=1 ;;
        *) echo "用法 $0 [--dmg] [--include-local-assets]" >&2; exit 2 ;;
    esac
done

app_name="UGC Studio"
build_dir="$PWD/storage/desktop"
media_dir="${MPT_MEDIA_TOOLS_DIRECTORY:-$build_dir/media-tools}"
if [ ! -x "$media_dir/ffprobe" ]; then
    echo "请将独立的 macOS arm64 ffprobe 放入 storage/desktop/media-tools，或指定 MPT_MEDIA_TOOLS_DIRECTORY。" >&2
    exit 2
fi
lipo "$media_dir/ffprobe" -verify_arch arm64
# 拒绝依赖构建机 Homebrew 或其他外部动态库的二进制。
probe_libraries="$(otool -L "$media_dir/ffprobe")"
if printf '%s\n' "$probe_libraries" | awk 'NR > 1 && $1 !~ /^\/(usr\/lib|System\/Library)\// { invalid = 1 } END { exit !invalid }'; then
    echo "ffprobe 依赖包外动态库，请提供独立二进制。" >&2
    exit 2
fi

# 自动发现独立原生 arm64 小云雀 CLI 二进制（跳过 node 包装脚本，零 Node 依赖）。
xyq_cli_bin="${MPT_XYQ_CLI_BINARY:-}"
if [ -z "$xyq_cli_bin" ]; then
    for candidate in \
        "$media_dir/pippit-tool-cli" \
        "/opt/homebrew/lib/node_modules/@pippit-dev/cli/bin/pippit-tool-cli" \
        "/usr/local/lib/node_modules/@pippit-dev/cli/bin/pippit-tool-cli"; do
        if [ -x "$candidate" ]; then
            xyq_cli_bin="$candidate"
            break
        fi
    done
fi
if [ -n "$xyq_cli_bin" ]; then
    lipo "$xyq_cli_bin" -verify_arch arm64
    xyq_libraries="$(otool -L "$xyq_cli_bin")"
    if printf '%s\n' "$xyq_libraries" | awk 'NR > 1 && $1 !~ /^\/(usr\/lib|System\/Library)\// { invalid = 1 } END { exit !invalid }'; then
        echo "pippit-tool-cli 依赖包外动态库，请提供独立 arm64 二进制。" >&2
        exit 2
    fi
fi

if [ "${MPT_BUILD_LOCAL_TOOLS:-}" = 1 ]; then
    tools="$build_dir/toolchain"
    export CARGO_HOME="$tools/cargo"
    export RUSTUP_HOME="$tools/rustup"
    export PATH="$CARGO_HOME/bin:$tools/js/node_modules/.bin:$tools/py/bin:$PATH"
fi
if [ -z "${CARGO:-}" ] && command -v rustup >/dev/null && toolchain_cargo="$(rustup which cargo 2>/dev/null)"; then
    export PATH="${toolchain_cargo%/*}:$PATH"
fi

python_version="${MPT_BUILD_PYTHON_VERSION:-3.11.17}"
# The Rust launcher and the installation paths below expect CPython 3.11.
patch="${python_version#3.11.}"
if [ "$patch" = "$python_version" ]; then
    echo "MPT_BUILD_PYTHON_VERSION 必须是 3.11.x。" >&2
    exit 2
fi
case "$patch" in
    ""|*[!0-9]*) echo "MPT_BUILD_PYTHON_VERSION 必须是 3.11.x。" >&2; exit 2 ;;
esac
export UV_PYTHON_INSTALL_DIR="$build_dir/managed-python"
export UV_PROJECT_ENVIRONMENT="$build_dir/build-venv"
export CARGO_TARGET_DIR="$build_dir/target"
mkdir -p "$build_dir"

uv python install "$python_version" --no-bin
uv sync --frozen --no-dev --no-editable --reinstall-package mpt --managed-python --python "$python_version"
venv_python="$UV_PROJECT_ENVIRONMENT/bin/python"
runtime="$("$venv_python" -c 'import sys; print(sys.base_prefix)')"
packages="$("$venv_python" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"
ffmpeg="$(env -u IMAGEIO_FFMPEG_EXE "$venv_python" -c 'from imageio_ffmpeg import get_ffmpeg_exe; print(get_ffmpeg_exe())')"
for file in webui/Main.py webui/ugc_studio.py webui/desktop.css \
    app/_assets/resource/ugc_actors/README.txt app/_assets/resource/ugc_hooks/README.txt; do
    if [ ! -f "$packages/$file" ]; then
        echo "安装包缺少 $file。" >&2
        exit 2
    fi
done

(
    cd desktop
    if cargo tauri --version >/dev/null 2>&1; then
        cargo tauri build --bundles app --no-sign --ci
    elif command -v tauri >/dev/null 2>&1; then
        tauri build --bundles app --no-sign --ci
    else
        echo "请安装 Tauri CLI 2（cargo-tauri 或 @tauri-apps/cli）。" >&2
        exit 2
    fi
)

app="$CARGO_TARGET_DIR/release/bundle/macos/${app_name}.app"
resources="$app/Contents/Resources"
# 保留 Python 发行版中的符号链接和可执行权限。业务代码来自已安装的 wheel。
ditto "$runtime" "$resources/python"
ditto "$packages" "$resources/python/lib/python3.11/site-packages"
install -m 644 desktop/backend.py "$resources/backend.py"
mkdir -p "$resources/tools"
install -m 755 "$ffmpeg" "$resources/tools/ffmpeg"
install -m 755 "$media_dir/ffprobe" "$resources/tools/ffprobe"
if [ -n "$xyq_cli_bin" ]; then
    install -m 755 "$xyq_cli_bin" "$resources/tools/pippit-tool-cli"
fi
if [ -f "$media_dir/LICENSE" ]; then
    install -m 644 "$media_dir/LICENSE" "$resources/tools/FFmpeg-LICENSE.txt"
fi
if [ "$include_local_assets" = 1 ]; then
    preset_root="$resources/python/lib/python3.11/site-packages/app/_assets/resource/ugc_presets"
    mkdir -p "$preset_root/actors" "$preset_root/hooks"
    if [ -d resource/ugc_actors ]; then
        find resource/ugc_actors -mindepth 1 -maxdepth 1 -type d | while IFS= read -r actor_dir; do
            ditto "$actor_dir" "$preset_root/actors/$(basename "$actor_dir")"
        done
    fi
    if [ -d resource/ugc_hooks ]; then
        ditto resource/ugc_hooks "$preset_root/hooks"
        rm -f "$preset_root/hooks/README.txt" "$preset_root/hooks/.gitkeep"
    fi
fi
find "$resources/python" -type f -name '*.pyc' -delete
# 去除本地安装元数据中的源码路径。
find "$resources/python/lib/python3.11/site-packages" -path '*/mpt-*.dist-info/direct_url.json' -delete

codesign --force --sign - "$resources/tools/ffmpeg" "$resources/tools/ffprobe"
if [ -x "$resources/tools/pippit-tool-cli" ]; then
    codesign --force --sign - "$resources/tools/pippit-tool-cli"
fi
codesign --force --sign - "$app"
codesign --verify --deep --strict "$app"
printf '%s\n' "$app"

if [ "$make_dmg" = 1 ]; then
    staging="$(mktemp -d "$build_dir/dmg.XXXXXX")"
    trap 'rm -rf "$staging"' EXIT
    ditto "$app" "$staging/${app_name}.app"
    ln -s /Applications "$staging/Applications"
    dmg="$build_dir/UGC-Studio-macos-arm64.dmg"
    hdiutil create -ov -format UDZO -volname "$app_name" -srcfolder "$staging" "$dmg"
    printf '%s\n' "$dmg"
fi
