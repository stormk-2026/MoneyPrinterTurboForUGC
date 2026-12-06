# AI UGC Studio V2 增量规格说明书：真人对口型工作流 + 桌面端产品化

本规格建立在已完成并验证通过的 V1（`docs/UGC_SPEC.md`）基础之上，严禁破坏任何 V1 既有测试与能力。

V2 的两大核心目标（精准对标海外爆款 **Arcads** 模式并实现“开箱即用桌面软件交付”）：
1. **升级为真正的“真人工作流”**：支持固定/可切换的**真人演员形象库（Actor Library）**、基于分段 `hook.mp3` 驱动的**AI 真人开口对口型（Talking Actor / Lip-Sync）**，以及海外 IAA/工具类转化率最高的 **3 种视频排版模式**（经典 3+12 前后切、上下分屏 Split Screen、画中画实况解说 PiP）。
2. **打通 Tauri 2 桌面端交付闭环**：复用上游 `desktop/` 打包体系，让桌面端默认启动干净专业的 `AI UGC Studio`，内置可视化 API Key / 模型配置面板与一键打开本地素材/成片文件夹功能，确保非技术人员（老板/运营）双击即用、无需敲任何命令行。

---

## 一、 核心数据契约升级（`app/models/ugc_schema.py`）

保持所有 V1 请求字段完全向后兼容（新增字段均提供安全默认值）：

### 1.1 扩展枚举类型
```python
HookMode = Literal[
    "local_clips",
    "ai_image_handheld",
    "ai_talking_actor",   # 新增：基于演员底图/底视频 + hook.mp3 的真人开口对口型
    "external_i2v",
]

LayoutMode = Literal[
    "hook_then_demo",     # V1 经典：前 3~4s 真人 Hook -> 硬切后段全屏 App 录屏
    "split_screen",       # 新增：上下分屏（上 40% 真人口播/反应，下 60% App 录屏同步播放）
    "pip_reaction",       # 新增：全屏 App 录屏 + 左上/右下安全区圆角真人画中画小窗
]
```

### 1.2 扩展 `UGCTaskRequest`
在现有字段基础上新增：
- `layout_mode: LayoutMode = "hook_then_demo"`
- `actor_id: NonEmpty | None = None`（指定 `resource/ugc_actors/` 中的某位真人演员 ID；为空时按模式自动轮换或生成）
- `actor_image_path: NonEmpty | None = None`（支持单次任务临时上传自定义真人照片路径，遵循与 `product_clips` 同等级的安全令牌/本地路径白名单校验）

### 1.3 新增演员模型 `UGCActorProfile`
用于描述 `resource/ugc_actors/<actor_id>/actor.json`：
```python
class UGCActorProfile(_Model):
    actor_id: NonEmpty
    display_name: NonEmpty
    gender: Literal["female", "male", "neutral"] = "female"
    language_tags: list[Language] = Field(default_factory=lambda: ["en"])
    default_voice: NonEmpty | None = None      # 绑定专属口语音色（如 en-US-AriaNeural）
    style_note: str = ""                       # e.g. "25yo US creator, casual car selfie"
    portrait_image: NonEmpty | None = None     # 相对演员目录的写实正面人像图（jpg/png/webp）
    reference_video: NonEmpty | None = None    # 相对演员目录的 3~8s 真人反应/说话底视频（mp4/mov）
```

### 1.4 扩展 `VoiceTrack`（`app/services/ugc/tts_align.py`）
在 `VoiceTrack` dataclass 中显式保留分段音频路径，严禁丢弃：
- `hook_audio: Path`
- `body_cta_audio: Path`
- `full_voice: Path`
- `hook_duration_ms: int`
- `body_cta_duration_ms: int`
- `visual_switch_ms: int`
- `words: list[WordTimestamp]`

---

## 二、 真人演员库与对口型引擎设计

### 2.1 真人演员库管理（`app/services/ugc/actors.py`）
- 演员目录统一通过 `paths.resource_directory("ugc_actors")` 读取，保证源码运行与桌面版打包运行路径一致。
- 目录结构：
  ```text
  resource/ugc_actors/
    README.txt
    <actor_id>/
      actor.json
      portrait.jpg        # 可选：用于对口型/写实自拍
      reaction.mp4        # 可选：用于本地真人反应/分屏底片
  ```
- 提供接口：
  - `list_actors() -> list[ResolvedActor]`：扫描合法演员目录（忽略隐藏文件与非法目录穿越），返回包含绝对路径与元数据的演员列表。
  - `resolve_actor(actor_id, variant_index) -> ResolvedActor | None`：支持指定演员；若未指定且存在多名演员，在 `batch_count > 1` 裂变时按 `variant_index` 自动轮换不同演员（真正实现 Arcads 风格“一套脚本换多个老外测 CTR”）。
  - `save_custom_actor(...)`：支持用户在桌面版 WebUI 直接上传 1 张真人照片（或 1 段真人短视频）+ 填名字和音色，一键入库成为可复用的个人演员资产。

### 2.2 AI 真人开口对口型引擎（`app/services/ugc/talking_actor.py` + `hook_provider.py`）
新增 `[ugc.talking_actor]` 配置节（在 `app/services/ugc/settings.py` 与 `config.example.toml` 中声明，支持环境变量覆盖 `UGC_TALKING_ACTOR_*`）：
```toml
[ugc.talking_actor]
provider = "gateway"          # 可选: "gateway" (通用同步/异步对口型网关) | "async_poll" (标准提交+轮询模式)
endpoint = ""                 # 提交对口型任务的 HTTPS/HTTP 网关地址
status_endpoint = ""          # async_poll 模式下的状态查询模板（含 {job_id}）
api_key = ""
model = ""                    # 可选：透传给上游（如 musetalk / liveportrait / hedra / kling / heygen）
timeout_sec = 240
```
同时在 `[ugc.prices]` 新增 `talking_actor_per_call: Price = 0.0`（并在 `Usage` / `CostTracker` 中增加 `talking_actor` 计数项）。

#### 核心驱动协议与渲染规则：
1. **输入精准对齐**：
   - `ai_talking_actor` 模式在 `pipeline.py` 的 `hook` 阶段被调用时，必须同时收到：
     - `voice.hook_audio`（当 `layout_mode == "hook_then_demo"`，只对前 3–4 秒做对口型，成本最低！）或 `voice.full_voice`（当 `layout_mode in ("split_screen", "pip_reaction")` 且用户选择持续出镜时，限制最大时长或循环反应视频）；
     - 演员源素材优先级：`request.actor_image_path` > `actor.portrait_image` > `actor.reference_video` > 调用 `AIImageHandheldHookProvider._image(prompt)` 实时生成的写实老外自拍图 > 离线占位图。
2. **网关协议（`gateway` 与 `async_poll`）**：
   - **安全铁律不变**：只向运营配置的 `endpoint` 发请求（`follow_redirects=False`），严格校验返回体为合法 MP4（检查 `ftyp` 魔数），严禁无校验跟随模型返回的任意外链。
   - `gateway` 模式：通过 `multipart/form-data` 提交 `audio`（MP3 文件）、`image` 或 `video`（演员底图/底视频）、`prompt`、`duration_sec`、`model`，接收 MP4 字节流。
   - `async_poll` 模式：提交后拿到 `job_id`，按间隔轮询 `status_endpoint.format(job_id=job_id)` 直到 `completed`，再下载或读取内联 base64 MP4。
   - **优雅降级**：当 `dry_run=True` 或未配置 `talking_actor.endpoint` / `api_key` 时，不中断任务，记录明确 warning 并按以下优先级自动降级：
     - 若选中的演员有 `reference_video`，裁剪归一化该真人视频；
     - 否则对演员 `portrait_image`（或生图/演示图）施加自然手持微晃运镜（并在 `cost_report.json` 中记录 `talking_actor_fallback=true` 方便用户排查配置）。
3. **兼容增强 `ExternalI2VHookProvider`**：
   - 保持 V1 `external_i2v` 调用向后兼容；同时支持将可选 `audio_base64`（来自 `voice.hook_audio`）和 `image_base64`（若指定了演员照片）一并透传给兼容网关，方便直接对接音画同出视频模型（如 Seedance / Kling / OmniHuman）。

---

## 三、 海外爆款 3 种排版混剪引擎升级（`app/services/ugc/clip_composer.py`）

保持 `hook_then_demo`（V1 默认）行为 100% 稳定不变，新增 2 种海外 IAA / 工具类高转化排版：

### 3.1 `split_screen`（上下分屏，1080x1920）
- **上半屏（`1080x768`，占 40%）**：渲染真人演员口播 / 反应视频（时长 = 总帧数 `frames`；若演员 Hook 视频较短，前段为对口型/反应画面，后段循环自然反应镜头或无缝缓动延续）。
- **下半屏（`1080x1152`，占 60%）**：渲染归一化后的产品/App 录屏（时长 = 总帧数 `frames`；宽屏录屏同样用高斯模糊填充下半屏，不拉伸）。
- **视觉细节**：中间绘制 4px 干净暗色分隔条；TikTok 高亮字幕垂直位置调整到**上下分屏交界偏下安全区**（约 `MarginV=960` 或避开核心 UI 的居中偏下安全区），保证既不挡演员脸也不挡底部 TikTok 文案栏。

### 3.2 `pip_reaction`（圆角画中画实况解说，1080x1920）
- **底层全屏（`1080x1920`）**：全屏播放归一化后的 App 录屏（时长 = 总帧数 `frames`）。
- **前景画中画小窗（`340x540`，9:16 比例缩小）**：叠放在画面**左上角安全区**（`x=48, y=150`，彻底避开右侧 TikTok 按钮和底部字幕区），带简洁描边边框，内部播放真人出镜/对口型视频。
- **复用去重滤镜**：3 种 `layout_mode` 在最终阶段均统一接入现有的 `dedup` 安全微裁、轻微色温亮度扰动、BGM 混音与唯一 metadata，保证 `batch_count > 1` 时每条变体 MD5 均不相同。

---

## 四、 Tauri 2 桌面端完整产品化改造

目标：让用户可以直接运行 `desktop/build-macos.sh` 或 `desktop/build-windows.ps1`，打出**开箱即用、双击直接进入 AI UGC Studio** 的桌面软件，同时不破坏上游测试和经典版回退能力。

### 4.1 桌面端默认入口切换（`desktop/backend.py`）
- 修改 [desktop/backend.py](../desktop/backend.py)：
  - 新增环境变量控制 `MPT_DESKTOP_UI`（**默认值改为 `"ugc"`**，指向 `paths.SOURCE_ROOT / "webui" / "ugc_studio.py"`；设为 `"classic"` 时启动原版 `webui/Main.py`）。
  - 抽取辅助函数 `resolve_desktop_entry(env=None) -> Path` 方便单元测试直接验证。
- 确保 `webui/ugc_studio.py` 在桌面模式下（`os.environ.get("MPT_DESKTOP") == "1"`）：
  - 自动加载 `webui/desktop.css`（若存在）适配桌面窗口紧凑排版；
  - 严格使用 `app.paths.runtime_root()`、`app.paths.storage_root()`、`app.paths.resource_directory(...)`，严禁假设当前工作目录是源码仓库根目录。

### 4.2 桌面版“零命令行”配置与资产管理体验（`webui/ugc_studio.py`）
面向老板与运营人员，在 `AI UGC Studio` 侧边栏或顶部折叠面板新增 **3 个桌面级实用能力**：
1. **可视化「模型与 API Key 设置」面板**：
   - 可直接在页面中配置并保存 `[ugc.llm]`、`[ugc.image]`、`[ugc.talking_actor]`、`[ugc.i2v]` 的 `base_url / endpoint / model / api_key`（密钥输入使用 `type="password"`，永不明文回显日志）。
   - 点击“保存配置”时，原子写入 `paths.runtime_root() / "config.toml"`（仅更新 `[ugc]` 节，完整保留文件里其他既有配置节；若 `config.toml` 不存在先从 `paths.config_template()` 拷贝初始化）。
   - 同时保留“环境变量优先”规则，并在界面清晰提示哪些项正由环境变量覆盖。
2. **「真人演员库」管理抽屉**：
   - 可视化预览 `resource/ugc_actors/` 里已有的真人演员头像卡片；
   - 支持直接上传 1 张真人照片（或 1 段真人短视频）+ 填写演员名与默认音色，一键保存到演员库，立刻能在生成表单中选用。
3. **「一键打开本地目录」快捷按钮**（桌面/本机可用）：
   - 一键在系统访达（macOS `open`）或资源管理器（Windows `explorer`）中打开：`成品输出目录（storage/ugc_tasks）`、`真人演员目录（resource/ugc_actors）`、`本地 Hook 素材目录（resource/ugc_hooks）`。

### 4.3 打包清单与脚本补全（`pyproject.toml` & `desktop/`）
- 在 `pyproject.toml` 的 `[tool.hatch.build.targets.wheel.force-include]` 和 `[tool.hatch.build.targets.sdist].include` 中纳入：
  - `resource/ugc_hooks/README.txt`
  - `resource/ugc_actors/README.txt`
  - 确保打包版首次启动时，`paths.resource_directory("ugc_hooks")` 与 `paths.resource_directory("ugc_actors")` 会自动在用户运行目录创建并带上简明投放素材放置指南。
- 在 `desktop/build-windows.ps1` 中同步增加对 `webui\ugc_studio.py` 存在性的打包校验（保留原有 `webui\Main.py` 检查不删）。
- **重要：保持上游已有测试（`test/`）100% 兼容**，尤其是 `test/services/test_packaging.py` 等打包校验测试，若上游打包测试校验了白名单，必须同步检查并确保全量 `pytest` 全部 PASS。

---

## 五、 V2 自动化 Harness 与验收标准

新增以下测试文件，且全部必须与现有 V1 及上游测试一起 100% PASS：

1. **`tests/test_ugc_v2_talking_actor.py`**：
   - 验证 `VoiceTrack` 保留 `hook_audio` 与 `body_cta_audio` 且文件存在；
   - 验证 `list_actors()` / `save_custom_actor()` 目录隔离与安全校验（拒绝 `../` 路径穿越）；
   - 使用 Mock HTTP / 本地测试桩验证 `ai_talking_actor` 的 `gateway` 模式（multipart 收到真实 `hook.mp3` + 演员图片 -> 返回合法 MP4）与 `async_poll` 模式（提交 -> 轮询 -> 获取 MP4）；
   - 验证缺 Key 时的优雅降级逻辑与 `cost_report.json` 计费记录。
2. **`tests/test_ugc_v2_layouts.py`**（真实 FFmpeg 端到端断言）：
   - 分别以 `layout_mode="split_screen"` 和 `layout_mode="pip_reaction"` 跑完 `batch_count=2, dry_run=True`（混合横竖屏录屏输入）；
   - 用 `ffprobe` 断言输出均为 `1080x1920`、`30fps`、`h264`、`aac`、时长误差 `< 0.35s` 且多变体 MD5 互异。
3. **`tests/test_ugc_desktop_compat.py`**：
   - 验证 `desktop/backend.py` 默认解析到 `webui/ugc_studio.py`，`MPT_DESKTOP_UI=classic` 时解析回 `webui/Main.py`；
   - 使用临时 `MPT_HOME` + `MPT_DESKTOP=1` 模拟安装版/桌面版环境：验证配置保存仅修改 `[ugc]` 且保留原 TOML 其他字段、`paths.resource_directory("ugc_actors")` 与 `"ugc_hooks"` 自动可用、以及在非源码目录下可正常跑通一次 `dry_run=True` 合成。
