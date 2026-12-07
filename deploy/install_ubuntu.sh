#!/usr/bin/env bash
set -euo pipefail

# One-shot dependency installer for Ubuntu 22.04/24.04 x64 (UGC Studio Server Mode).
# Run from the repository root, e.g.:
#   cd /opt/ugc-studio && sudo bash deploy/install_ubuntu.sh

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
XYQ_VERSION="${XYQ_CLI_VERSION:-1.0.58}"
RUN_USER="${SUDO_USER:-$USER}"

echo "==> [1/4] Installing system packages (ffmpeg, curl, ca-certificates)..."
apt-get update -y
apt-get install -y ffmpeg curl ca-certificates tar

echo "==> [2/4] Installing standalone Linux x64 pippit-tool-cli v${XYQ_VERSION}..."
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
XYQ_URL="https://github.com/Pippit-dev/cli/releases/download/v${XYQ_VERSION}/pippit-tool-cli-${XYQ_VERSION}-linux-amd64.tar.gz"
curl -fsSL --retry 3 -o "$TMP_DIR/xyq.tar.gz" "$XYQ_URL"
tar -xzf "$TMP_DIR/xyq.tar.gz" -C "$TMP_DIR"
XYQ_BIN="$(find "$TMP_DIR" -type f -name 'pippit-tool-cli' | head -n 1)"
if [ -z "$XYQ_BIN" ]; then
    echo "ERROR: pippit-tool-cli binary not found in archive." >&2
    exit 1
fi
install -m 0755 "$XYQ_BIN" /usr/local/bin/pippit-tool-cli
echo "Installed /usr/local/bin/pippit-tool-cli ($(cd /tmp && /usr/local/bin/pippit-tool-cli --version))"

echo "==> [3/4] Installing uv and syncing Python 3.11 environment for ${RUN_USER}..."
if ! command -v uv >/dev/null 2>&1; then
    su - "$RUN_USER" -c 'curl -LsSf https://astral.sh/uv/install.sh | sh'
fi
UV_BIN="$(su - "$RUN_USER" -c 'export PATH="$HOME/.local/bin:$PATH"; command -v uv')"
su - "$RUN_USER" -c "cd '$APP_DIR' && '$UV_BIN' python install 3.11 && '$UV_BIN' sync --frozen --no-dev --python 3.11"

echo "==> [4/4] Verifying runtime tools..."
ffmpeg -version | head -n 1
ffprobe -version | head -n 1
su - "$RUN_USER" -c "cd '$APP_DIR' && .venv/bin/python -c 'import streamlit, fastapi; print(\"Python deps OK\")'"

echo ""
echo "✅ Ubuntu runtime setup complete!"
echo "Next steps:"
echo "  1. Copy deploy/ugc-studio.env.example to /etc/ugc-studio.env and set passwords:"
echo "       sudo cp '$APP_DIR/deploy/ugc-studio.env.example' /etc/ugc-studio.env"
echo "       sudo chmod 600 /etc/ugc-studio.env"
echo "       sudo nano /etc/ugc-studio.env"
echo "  2. Install and start systemd service:"
echo "       sudo cp '$APP_DIR/deploy/ugc-studio.service' /etc/systemd/system/ugc-studio.service"
echo "       sudo systemctl daemon-reload && sudo systemctl enable --now ugc-studio"
echo "  3. Configure Nginx or Caddy for ugc.stormstudio.top (see deploy/DEPLOY_UBUNTU.md)."
