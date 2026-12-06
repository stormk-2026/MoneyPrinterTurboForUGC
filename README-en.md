<p align="center"><img src="resource/public/ugc_studio_icon.png" width="80" alt="UGC Studio"></p>

# UGC Studio

**Turn app recordings into UGC-style video ads for apps that earn revenue from in-app advertising (IAA).**

[简体中文](README.md) · English · [日本語](README-ja.md) · [User guide in Chinese](README_UGC.md)

Describe one problem your users face and upload 1–3 screen recordings. Studio writes a voiceover script, pairs a creator’s opening with the app demo, and adds word-by-word captions. Export 1–5 vertical MP4s per batch for TikTok, Reels or Shorts.

## Build an ad around one real interaction

For a photo cleanup app, open with a creator asking “Out of storage again?” Cut to a recording of the app finding duplicates. Show how to choose which photo to keep, then end on the actual cleanup result and an invitation to try the app.

The classic layout cuts to the full-screen demo when the opening narration ends. Split screen and picture-in-picture keep the creator on screen throughout. Output is **1080 × 1920 at 30 fps, H.264/AAC**.

## Test an idea, then refine it

- **Quick test (极速测款)** reuses local reaction clips and rotates caption styles across three versions by default. **Each batch shares one script.** To compare two problems, create separate jobs with the same recordings.
- **Polished version (爆款精修)** creates one video with a lip-synced opening. Use an actor whose likeness you have permission to use. Save the opening to your clip library for future edits.

Run campaigns and measure results in your ad and attribution tools. For IAA apps, look beyond opening retention and cost per install. Check whether users return the next day and whether their ad revenue covers acquisition costs.

## Run locally

On macOS with Homebrew, run these commands from the repository root.

```sh
brew install uv ffmpeg
uv sync --frozen --python 3.11
./start_ugc.command
```

Open the [local workspace](http://127.0.0.1:8501), configure the script and voice services in the sidebar, and upload your recordings. Each job saves the videos, script and estimated cost.

**The web and desktop apps use live services that may charge you.** Reusing footage saves the video generation fee for that clip. To preview the editing workflow without API keys, run the [offline sample](README_UGC.md#离线样例).

[Service setup](README_UGC.md#配置脚本配音和生图) · [Lip sync](README_UGC.md#接入真人对口型服务) · [FastAPI](README_UGC.md#api) · [Desktop builds](README_UGC.md#自己构建桌面版)

[MIT license](LICENSE)
