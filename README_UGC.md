# UGC Studio

将开场画面与产品录屏剪成 9:16 视频。工作台支持英语、西班牙语、葡萄牙语、德语、法语和日语，可一次导出 1–5 条变体。

**桌面版和 WebUI 的生成按钮会调用真实服务，可能收费。** 界面没有离线开关。无 Key 试用请用下文的[离线样例](#离线样例)，或在 API 请求中明确指定 `"dry_run": true`。

## 桌面版第一次使用

1. Mac 打开 DMG，把 `UGC Studio.app` 拖到“应用程序”后双击。Windows 解压整个 ZIP，打开其中的 `UGC Studio.exe`。更新 Mac 版前先按 ⌘Q 退出旧进程，关闭窗口只会隐藏它。
2. 在侧栏“模型与 API Key 设置”保存文案 LLM 的地址、模型和 Key，选择配音引擎。也可在“团队一键配置”导入可信管理员提供的口令。口令和导出的 TXT 包含可还原的密钥，请按密码保管，勿提交到 Git。
3. 在“真人演员库”上传已获授权的正面照片（JPEG、PNG、WebP）或 3–8 秒反应视频（MP4、MOV），填写名字，可填默认音色后保存。也可只为本次任务上传照片。自动轮换按演员 ID 排序，每条变体选一人。
4. 填产品名、痛点和卖点，按讲解顺序上传 1–3 个 MP4。选目标语言、排版和开场模式。需要开口讲解时先配置对口型服务，再勾选“真人对口型”并选择演员。点击“生成 AI UGC 视频”，先用 1 条核对口播、字幕和产品操作。
5. 页面可预览、下载成片。侧栏“本地目录”可打开成品、演员和本地 Hook 文件夹。桌面端只启动本机工作台，使用随机端口。需要 FastAPI 时使用下面的源码启动器。

| 画面排版 | 对口型传给网关的音频 | 适用画面 |
| --- | --- | --- |
| 经典 3+12 · `hook_then_demo` | `hook.mp3` | 开场说完，停顿 120 ms 后硬切到全屏录屏 |
| 上下分屏 · `split_screen` | 完整口播 | 上 40% 演员，下 60% 产品，4 px 分隔线 |
| 画中画 · `pip_reaction` | 完整口播 | 全屏录屏，左上角 340×540 圆角演员窗 |

“极速测款”使用本地情绪母片，默认生成 3 条并轮换字幕风格。命中本地素材可省去视频生成费，文案和配音仍会联网。缺少素材时可能调用生图服务。“爆款精修”使用经典排版和真人对口型。生成痛点和卖点、试听配音、制作新母片也可能产生独立费用。

## 本机启动

已安装依赖的 Mac 可双击根目录的 `start_ugc.command`，或在项目目录运行以下命令。

```sh
./start_ugc.command
```

打开 [工作台](http://127.0.0.1:8501) 或 [FastAPI 接口文档](http://127.0.0.1:8801/docs)。按 Ctrl+C 同时停止。端口被占用时可用 `UGC_API_PORT=8802 UGC_UI_PORT=8502 ./start_ugc.command` 切换。两个服务只监听本机。

### 新环境安装

需要 Python 3.11、uv 和可执行的 `ffprobe`。使用上游锁文件安装，保留上游对 Pillow 的版本覆盖。macOS 已装 Homebrew 时可在项目目录执行以下命令。

```sh
brew install uv ffmpeg
uv sync --frozen --python 3.11 --extra twelvelabs
.venv/bin/python -c "from app.services.ugc.media import ffmpeg_binary; print(ffmpeg_binary())"
ffprobe -version
./start_ugc.command
```

`--extra twelvelabs` 用于运行上游可选 SDK 测试，UGC 本身不需要它。程序优先用 PATH 中的 FFmpeg。若缺少 libass、libx264、libmp3lame 或 AAC 编码器，会尝试项目依赖 imageio-ffmpeg 自带的原生二进制。仍需单独安装 ffprobe。

也可在两个终端分别启动，WebUI 直接调用本地流水线。

```sh
.venv/bin/python -m uvicorn app.asgi:app --host 127.0.0.1 --port 8801
.venv/bin/python -m streamlit run webui/ugc_studio.py --server.address 127.0.0.1 --server.port 8501 --server.headless true --browser.gatherUsageStats false
```

### 离线样例

在装好依赖的仓库根目录运行。第一条命令评测脚本，第二条生成并校验两条 CleanBoost 示例视频，保存在 `storage/ugc_tasks/<task_id>/`。离线模式使用模板文案、示意画面和测试音，无真实口播或对口型。

```sh
.venv/bin/python tests/harness/run_eval.py --dry-run
UGC_SAVE_TEST_OUTPUT=1 .venv/bin/python -m pytest tests/test_ugc_pipeline_dryrun.py -q -s
```

## 配置脚本、配音和生图

1. 在服务商后台创建有相应模型访问权限的 API Key。使用 OpenAI 时可以在 [API Keys](https://platform.openai.com/api-keys) 创建。确保 API 账户有额度。
2. 停止正在运行的 Studio。在同一个 macOS zsh 终端中执行以下命令。输入 Key 时不会回显，也不会把 Key 写进命令历史。
   ```zsh
   read -rs 'UGC_LLM_API_KEY?LLM Key: ' && echo
   read -rs 'UGC_IMAGE_API_KEY?Image Key: ' && echo
   export UGC_LLM_API_KEY UGC_IMAGE_API_KEY
   ./start_ugc.command
   ```
   两个服务若共用同一 Key，可用 `export UGC_IMAGE_API_KEY="$UGC_LLM_API_KEY"` 代替第二次输入。双击 Finder 脚本不会继承另一个终端里的临时变量。
3. 打开工作台，选“AI 自拍图 · 手持运镜”，上传录屏后生成。默认 Edge TTS 需联网，无需语音 Key。缺少自拍图和生图 Key 时，程序使用标有 DEMO 的插画。

### 持久化配置或更换服务商

在“模型与 API Key 设置”逐项保存文案、配音和真人对口型服务。勾选“显示高级服务”后可配置自拍图和外部图生视频。配音支持 Edge、火山豆包、Fish Audio、OpenAI 和 ElevenLabs。

文案、生图及 OpenAI / ElevenLabs 配音可点击“拉取可用模型列表”。该操作使用面板中输入或本机保存的 Key，请先核对 Base URL。不支持列表接口时，可选择预设或手填模型 ID。列表和预设不代表账户有调用权限。

Key 留空会保留已保存值，清空需显式选择。生成时环境变量优先，面板列出覆盖项的变量名。保存会原子更新 `config.toml` 的 `[ugc]`，保留其他节点和注释。文件中的 Key 为明文，勿分享或提交到 Git。

源码默认在项目根目录读取配置。桌面版 Mac 默认在 `~/Library/Application Support/com.ugcstudio.desktop/`，Windows 在 `%APPDATA%\com.ugcstudio.desktop\`。可在启动前用绝对路径 `MPT_HOME` 指定配置和素材目录。桌面成品默认在用户“文稿/文档”下的 `UGC Studio/storage/ugc_tasks/`。旧 MoneyPrinterTurbo 目录与新目录独立，实际位置以侧栏“本地目录”为准。

手动配置时，编辑已有同名表，缺少时再追加。以下是源码的默认模型示例，以实际账户可调用的模型为准。

```toml
[ugc.llm]
base_url = "https://api.openai.com/v1"
model = "gpt-6-luna"
api_key = ""

[ugc.image]
base_url = "https://api.openai.com/v1"
model = "gpt-image-2.6-flare"
size = "1152x2048"
api_key = ""

[ugc.i2v]
endpoint = ""
api_key = ""
```

- LLM 请求 `base_url + /chat/completions`。生图请求 `base_url + /images/generations`，读取 `data[0].b64_json`，不下载响应中的链接。自定义平台请换成账户支持的模型与尺寸。目标构图为 9:16。可分别用 `UGC_LLM_BASE_URL`、`UGC_LLM_MODEL`、`UGC_IMAGE_BASE_URL`、`UGC_IMAGE_MODEL`、`UGC_IMAGE_SIZE` 覆盖。
- 本地真人开场将已获授权的 `.mp4`、`.mov` 或 `.mkv` 放入 `resource/ugc_hooks/`，选择“本地真人片段”。也可通过侧栏“本地情绪母片库”入库，按情绪分类和轮换。暂无可用母片时改用自拍图。背景音乐从 `resource/songs/` 轮换。
- 外部图生视频是同步网关接口。设置 `UGC_I2V_ENDPOINT` 和 `UGC_I2V_API_KEY`。网关接收带 Bearer 凭证的 POST JSON，字段为 `prompt`、`duration_sec`、`aspect_ratio`，需直接返回 MP4 字节。配置不全时改用自拍图。指定演员照片时同时发送 `image_base64` 和开场的 `audio_base64`。无照片时仅在 `UGC_I2V_SEND_AUDIO=true` 时发送开场音频。可选 `UGC_I2V_MODEL`。
- 在 `[ugc.prices]` 设置美元估算单价。LLM 按百万输入和输出 token、图片和 I2V 按次、语音按千字符计费。LLM 无用量信息时按文本长度估算。全批共用一个脚本，包括纠错重试的费用，平均分摊到每条变体。配音和对口型默认单价为零，启用收费服务请自行调整。账本只估算本次生成，最终费用以服务商账单为准。离线任务计零。

## 接入真人对口型服务

工作台支持类似 Arcads 的演员轮换和配音驱动，可选小云雀 CLI 或 HTTP 网关。演员授权需自行取得。接入只提供专有 SDK 或下载链接的其他厂商时，需由你控制的网关转换协议并返回视频内容。

1. 在侧栏保存 LLM 的 Base URL、模型和 Key。选好配音引擎和音色。已有演员照片或视频时，无需生图 Key。
2. 选择真人对口型服务。
   - **小云雀 CLI**。选 `xyq_cli`，确认已检测到 `pippit-tool-cli`，或填写可信的可执行文件路径。填写 Access Key，也可使用 `XYQ_ACCESS_KEY` 或本机 CLI 登录凭证。“检测本机小云雀可用模型”合并本机 CLI 与预设列表，请按账户权限选择。经典排版可选保留开场原声，缺少音轨时使用原配音。
   - **HTTP 网关**。同步接口选 `gateway`，填完整的 HTTPS 提交地址、Key、可选模型和超时。异步选 `async_poll`，再填同源查询模板（须含一个 `{job_id}`）。
3. 按“桌面版第一次使用”生成。提交给服务的素材依次选本次照片、演员照片、演员底视频、在线生成的自拍图。单次对口型配音最长 30 秒。只能上传有权交给该服务处理的素材。
4. 查 `cost_report.json`。单条成功应为 `usage.talking_actor=1`、`talking_actor_fallback=false`，并人工核对嘴型。离线、服务未就绪或缺少演员且无法生图时，使用反应视频或照片运镜，标记 `talking_actor_fallback=true`。其他已启用的线上服务仍可能计费。网关返回错误或无效视频会报错。

手动配置示例（请替换示例域名）。也可使用变量 `UGC_TALKING_ACTOR_PROVIDER`、`UGC_TALKING_ACTOR_ENDPOINT`、`UGC_TALKING_ACTOR_STATUS_ENDPOINT`、`UGC_TALKING_ACTOR_API_KEY`、`UGC_TALKING_ACTOR_MODEL`、`UGC_TALKING_ACTOR_TIMEOUT_SEC` 和 `UGC_PRICES_TALKING_ACTOR_PER_CALL`。

```toml
[ugc.talking_actor]
provider = "gateway"
endpoint = "https://gateway.example.com/lipsync"
status_endpoint = ""  # async_poll 可填 https://gateway.example.com/jobs/{job_id}
api_key = ""          # 在密码框或通过环境变量配置
model = ""
timeout_sec = 240

[ugc.prices]
talking_actor_per_call = 0.0
```

- 两种 HTTP 网关均用 Bearer 认证。POST 为 multipart，文件字段 `audio`（MP3）及 `image` 或 `video`，文本字段 `prompt`、`duration_sec`、`model`。时长由实际音轨测得。
- `gateway` 直接返回 MP4 字节。`async_poll` 先返回 `{"job_id":"job_123"}`。客户端 GET 查询模板，可返回 `{"status":"processing"}`，完成后返回 MP4 字节或 `{"status":"completed","video_base64":"…"}`。失败返回 `{"status":"failed"}`。
- HTTP 网关客户端拒绝重定向和结果 URL，校验 `ftyp` 文件头并解码视频。单次未压缩响应上限 64 MiB，异步总超时包括上传和轮询。提交被接受（HTTP 2xx）计一次，轮询不重复计数。后续失败仍可能产生费用。

## API

在 Swagger 的 UGC 分组按顺序调用。若原版 `[app].api_key` 非空，每次请求包括下载均需带 `x-api-key`。该值与上游生成服务的 Key 独立。

| 方法和路径 | 用法 |
| --- | --- |
| `GET /api/v1/ugc/actors` | 列出合法演员 ID、名称、语言、默认音色及可用素材类型。 |
| `POST /api/v1/ugc/uploads` | multipart 的 `files` 一次上传 1–5 个 MP4，每个最多 200 MiB。返回按顺序排列的 `product_clips`。同批可附一张 `actor_image`，返回 `actor_image_path` 令牌。 |
| `POST /api/v1/ugc/tasks` | 将同次上传的令牌填入下方 JSON。返回 202 和 `task_id`。录屏令牌只用一次，禁止直接传服务器文件路径。 |
| `GET /api/v1/ugc/tasks/{task_id}` | 查询 `queued`、`running`、`completed` 或 `failed`，进度在 `progress`，失败原因在 `error`。 |
| `GET /api/v1/ugc/tasks/{task_id}/videos/{variant_index}` | 下载成片，编号从 1 开始。 |
| `GET /api/v1/ugc/tasks/{task_id}/report` | 查看用量、阶段耗时、成本和结果，下载路径为相对 URL。 |

```json
{
  "product_name": "CleanBoost",
  "pain_point": "Out of space again?",
  "product_clips": ["<上传响应中返回的令牌>"],
  "batch_count": 2,
  "dry_run": true
}
```

V2 可增加 `"hook_mode":"ai_talking_actor"`、`"layout_mode":"split_screen"`、`"actor_id":"creator_01"`，或把本次上传的 `actor_image_path` 令牌原样传回。禁止跨任务复用照片、传文件路径或链接。省略 V2 字段可沿用 V1 流程。

API 按契约默认 `dry_run=false`，离线测试务必显式传 `true`。队列为本机单进程，最多 2 个任务同时执行，含等待任务共 8 个。重启后可读完成记录，中断任务需重新上传提交。未提交的上传保留在任务的 `tmp/`，可手动清理废弃任务。工作台只适合可信本机环境。对外部署需另加入口鉴权和请求体大小限制，尤其是 multipart 请求。

## 自己构建桌面版

构建机需联网安装依赖。默认不打包本机 `config.toml`、任务或私人素材库。**`resource/ugc_presets/` 的内容会随包分发**，请只放获准分发的素材。Mac 的 `--include-local-assets` 和 Windows 的 `-IncludeLocalAssets` 会额外打包源码目录下的演员与 Hook。公开发行前检查预设目录和成品，不要启用私人素材选项。

小云雀 CLI 为可选组件。Mac 构建会检测媒体工具目录及常用 npm 安装路径中的原生 arm64 程序，也可用 `MPT_XYQ_CLI_BINARY` 指定。Windows 会打包媒体工具目录内的 `pippit-tool-cli.exe`。发行前核对随包工具的分发权限。

### macOS 14+ · Apple Silicon

已有本地构建工具和独立 ffprobe 时，从仓库根目录执行以下命令。全新克隆请从下方“在另一台 Mac 从头构建”开始。去掉 `--dmg` 可只构建 APP。构建会覆盖同名旧包，请先退出旧版。

```sh
MPT_BUILD_LOCAL_TOOLS=1 ./desktop/build-macos.sh --dmg
codesign --verify --deep --strict "storage/desktop/target/release/bundle/macos/UGC Studio.app"
hdiutil verify storage/desktop/UGC-Studio-macos-arm64.dmg
```

其中 `MPT_BUILD_LOCAL_TOOLS=1` 仅用于本机已准备的 `storage/desktop/toolchain/`，不要对来源不明的工具目录启用。构建结果为上面验证命令中的 APP 目录和 DMG 文件。本机使用临时签名。向其他用户分发前需另做 Developer ID 签名和公证。

**在另一台 Mac 从头构建**

1. 安装 Xcode 命令行工具（`xcode-select --install`）、uv 和 Rust stable 1.90+。在终端确认 `xcode-select -p`、`uv --version`、`rustc -V`、`cargo -V` 均能运行。执行 `cargo install tauri-cli --version '^2' --locked`。也支持安装在 PATH 中的 npm 版 Tauri CLI 2。
2. 准备一个仅依赖系统动态库的 arm64 `ffprobe`。构建脚本会用 `lipo` 和 `otool` 检查，动态链接 Homebrew 库的程序无法随包移机。若没有独立二进制，可在仓库根目录按下面的步骤编译。FFmpeg 本体由锁文件中的 imageio-ffmpeg 提供。
   ```sh
   mkdir -p storage/desktop/media-tools
   git clone --depth 1 --branch n9.0.1 https://github.com/FFmpeg/FFmpeg.git storage/desktop/ffmpeg-src
   (
     set -e
     cd storage/desktop/ffmpeg-src
     ./configure --disable-autodetect --disable-ffmpeg --disable-ffplay --disable-doc \
       --disable-debug --disable-shared --enable-static --disable-network \
       --disable-encoders --disable-muxers --disable-indevs --disable-outdevs \
       --disable-filters --extra-cflags=-mmacosx-version-min=14.0 \
       --extra-ldflags=-mmacosx-version-min=14.0
     make -j4 ffprobe
     install -m 755 ffprobe ../media-tools/ffprobe
     cp COPYING.LGPLv2.1 ../media-tools/LICENSE
   )
   ```
3. 执行 `./desktop/build-macos.sh --dmg`。现成的独立 `ffprobe` 可通过 `MPT_MEDIA_TOOLS_DIRECTORY` 指定其所在目录。默认下载 Python 3.11.17。若旧 uv 找不到该版本，先升级 uv，也可通过 `MPT_BUILD_PYTHON_VERSION` 指定可用的 3.11.x 补丁版本。

### Windows x64

1. 在 Windows 上安装 Visual Studio 2022 Build Tools，勾选“使用 C++ 的桌面开发”，包含 x64 MSVC v143、可再发行运行库及 Windows SDK。安装 uv、Rust stable MSVC 1.90+ 和 WebView2 Runtime。
2. 准备独立的 Windows x64 `ffmpeg.exe`、`ffprobe.exe`，例如放入 `C:\ffmpeg\bin`。FFmpeg 要有 libass、libx264、libmp3lame 和 AAC。若有许可证文件，将其放在 `C:\ffmpeg\LICENSE`。
3. 从 VS 2022 的 x64 开发者终端进入仓库根目录执行以下命令。Windows 脚本直接调用 Cargo，不用另装 Tauri CLI。
   ```powershell
   rustup target add x86_64-pc-windows-msvc
   powershell -NoProfile -File .\desktop\build-windows.ps1 -MediaToolsDirectory 'C:\ffmpeg\bin'
   ```
4. 在 `storage\desktop\windows-x64\dist\` 下找到最新的带时间戳目录。脚本打印 `APP=` 和 `ZIP=` 的绝对路径。把 `UGC-Studio-windows-x64.zip` 整个解压到目标电脑，双击目录内的 `UGC Studio.exe`。需保留相邻的 Python 和 tools 目录。目标电脑需有 WebView2 Runtime。

### 临时回到原版工作台

先退出正在运行的桌面版。Mac 在仓库根目录运行下列命令。Windows 在 EXE 所在目录用 PowerShell 执行 `$env:MPT_DESKTOP_UI = "classic"` 后运行 `& '.\UGC Studio.exe'`。关闭该终端，重新双击应用会恢复默认入口。

```sh
MPT_DESKTOP_UI=classic "storage/desktop/target/release/bundle/macos/UGC Studio.app/Contents/MacOS/mpt-desktop"
```

## 输出与验收

每个任务输出到 `storage/ugc_tasks/<task_id>/`，包含 `variant_1.mp4` 等成片、`script.json` 和 `cost_report.json`。默认结束时删除 `tmp/`。API 传 `keep_temp=true` 可保留分段音轨、字幕和归一化素材。桌面版可从侧栏定位成品目录。

录屏原声被替换。画面按两次配音实测时长编排，经典模式在 Hook 结束后 120 ms 处取最近的 30 fps 帧硬切。14–22 秒为目标，真实时长取决于台词、发音人与语速。字幕优先使用词边界，缺失时按各段词长插值。单屏通常 2–4 词，过宽的词可能单独显示或拆开。不同 MD5 能确认文件有差异，不能保证平台判重或广告审核结果。

```sh
source .venv/bin/activate
python -m pytest -q -rs
python -m pytest tests -q
UGC_SAVE_TEST_OUTPUT=1 python -m pytest tests/test_ugc_pipeline_dryrun.py -q -s
UGC_SAVE_TEST_OUTPUT=1 python -m pytest tests/test_ugc_v2_layouts.py -q -s
python -m pytest tests/test_ugc_v2_talking_actor.py tests/test_ugc_desktop_compat.py test/services/test_packaging.py -q
python tests/harness/run_eval.py --dry-run
```

上游的 WebUI 回归会写入配置。已有个人设置时，请在测试前备份本地 config.toml，或使用单独的测试目录。全量 pytest 同时收集上游 `test/` 和新增 `tests/`。`-rs` 列出上游针对不同平台或真实服务的条件跳过原因。可用 `MPT_TEST_REDIS_HOST` 和 `MPT_TEST_REDIS_PORT` 指定专用测试 Redis，勿使用生产实例。双变体测试独立验证横竖混剪、相邻切点帧、编码、音画时差、MD5 和账本。只有设置 `UGC_SAVE_TEST_OUTPUT=1` 才把验收样片留在项目存储目录。

`python tests/harness/run_eval.py --live` 会请求真实 LLM，评测五组脚本，每组最多重试两次，可能产生费用。它不调用生图和 TTS。
