"""Start the local Studio and the upstream FastAPI app as a pair."""

import os
import shutil
import signal
import subprocess
import sys
import time

from app import paths

from .media import ffmpeg_binary


def main() -> int:
    if not shutil.which("ffprobe"):
        raise SystemExit("缺少 ffprobe，请安装 FFmpeg 并将 ffprobe 加入 PATH。")
    ffmpeg_binary()
    host = "127.0.0.1"
    api_port = os.getenv("UGC_API_PORT", "8801")
    ui_port = os.getenv("UGC_UI_PORT", "8501")
    commands = [
        ["uvicorn", "app.asgi:app", "--host", host, "--port", api_port],
        [
            "streamlit",
            "run",
            "webui/ugc_studio.py",
            "--server.address",
            host,
            "--server.port",
            ui_port,
            "--server.headless",
            "true",
            "--browser.gatherUsageStats",
            "false",
            "--theme.base",
            "dark",
            "--theme.primaryColor",
            "#8B5CF6",
            "--theme.backgroundColor",
            "#0B0F19",
            "--theme.secondaryBackgroundColor",
            "#121826",
            "--theme.textColor",
            "#F1F5F9",
        ],
    ]
    print(
        f"UGC Studio  http://{host}:{ui_port}\nAPI         http://{host}:{api_port}/docs",
        flush=True,
    )
    print("按 Ctrl+C 同时停止两个服务。", flush=True)
    children = []

    def stop(_sig, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        for args in commands:
            children.append(
                subprocess.Popen([sys.executable, "-m", *args], cwd=paths.SOURCE_ROOT)
            )
        while True:
            for child in children:
                if child.poll() is not None:
                    return child.returncode
            time.sleep(0.5)
    except KeyboardInterrupt:
        return 0
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            child.wait()


if __name__ == "__main__":
    raise SystemExit(main())
