# AI UGC Studio 技术规格说明书（SPEC）

## 1. 业务定位与核心工作流：“3+12” 痛点混剪流

本系统面向海外出海工具 App、AI 应用及跨境商品的社媒自然流（TikTok / Shorts / Reels）与信息流买量（Meta / TikTok Ads），解决通用 AI 视频工具（如小云雀等）**单条算力贵、无法拼自家产品录屏、无法批量去重裂变**的三大痛点。

核心成片结构（目标时长 14~22 秒，9:16 竖屏 1080x1920）：
1. **前段（Hook，0~4 秒）**：AI 生成写实素人自拍吐槽图 + FFmpeg 手持微晃动效（或本地预置真人 Hook 短片 / 外部 3 秒 I2V 接口），配合强情绪痛点口播迅速留人。
2. **后段（Body + CTA，4~18 秒）**：通过自然转场无缝切入用户上传的 **1~3 段产品/App 实操录屏 MP4**，配合口播画外音演示痛点解决过程与结尾下载引导。
3. **TikTok 原生字幕**：居中偏下安全区、大号粗体无衬线、黑厚描边、当前朗读词高亮变色、每屏 2~4 词快节奏短句。
4. **矩阵去重裂变**：单次提交支持批量产出 `batch_count`（1~5）条差异化防重变体。

---

## 2. 核心数据契约（`app/models/ugc_schema.py`）

全部使用 Pydantic v2 定义并做严格字段校验：

### 2.1 `UGCTaskRequest`
```python
class UGCTaskRequest(BaseModel):
    product_name: str = Field(..., min_length=1, max_length=80)
    pain_point: str = Field(..., min_length=2, max_length=300)
    selling_points: list[str] = Field(default_factory=list, max_length=5)
    target_audience: str = Field(default="general mobile users")
    language: Literal["en", "es", "pt", "de", "fr", "ja"] = "en"
    voice_name: Optional[str] = None
    hook_mode: Literal["local_clips", "ai_image_handheld", "external_i2v"] = "ai_image_handheld"
    product_clips: list[str] = Field(..., min_length=1, max_length=5)
    batch_count: int = Field(default=1, ge=1, le=5)
    bgm_enabled: bool = True
    bgm_volume: float = Field(default=0.12, ge=0.0, le=0.5)
    subtitle_enabled: bool = True
    keep_temp: bool = False
    dry_run: bool = False
```

### 2.2 `UGCScript`
```python
class UGCScript(BaseModel):
    hook_text: str             # 0~4s 痛点钩子台词
    body_text: str             # 4~14s 演示口播台词
    cta_text: str              # 结尾行动号召台词
    hook_visual_prompt: str    # 英文写实摄影提示词（前 3s 素人自拍/POV 吐槽画面）
```

### 2.3 `WordTimestamp`
```python
class WordTimestamp(BaseModel):
    word: str
    start_ms: int
    end_ms: int
```

### 2.4 `DedupRecipe`
```python
class DedupRecipe(BaseModel):
    variant_index: int
    tts_rate_multiplier: float       # e.g. 0.98 ~ 1.08
    hook_motion_direction: Literal["zoom_in", "zoom_out", "pan_left", "pan_right"]
    crop_offset_pct: float           # 0.005 ~ 0.02（1%~2% 安全微裁）
    brightness_delta: float          # -0.015 ~ +0.015
    contrast_delta: float            # 0.98 ~ 1.02
    bgm_file: Optional[str] = None
    product_speed: float             # 1.10 ~ 1.25
    unique_seed: str
```

### 2.5 `UGCVariantResult` & `UGCTaskResult`
- `UGCVariantResult`：包含 `variant_index`, `video_path`, `file_md5`, `total_duration_sec`, `hook_duration_sec`, `body_cta_duration_sec`, `dedup_recipe`, `cost_usd_est`, `stage_timings_sec`。
- `UGCTaskResult`：包含 `task_id`, `status`, `script`, `variants: list[UGCVariantResult]`, `total_cost_usd_est`, `total_elapsed_sec`, `cost_report_path`, `error`。

---

## 3. 7 步核心 Pipeline 规格

### Stage 1：结构化 UGC 脚本生成 + Guardrail 护栏（`script_gen.py`）
- **Prompt 风格要求**：
  - 模拟真实海外 TikTok 素人第一人称口语吐槽（短句、自然停顿、强反差开头）。
  - 严禁官腔与典型 AI 味套话（如 `"In today's digital age"`, `"Are you tired of..."`, `"Discover the ultimate..."`）。
  - 强制输出合法 JSON，严格匹配 `UGCScript`。
- **Guardrail 物理护栏校验（`validate_ugc_script`）**：
  - 英文（`en`）及拉丁语系（`es/pt/de/fr`）：
    - `hook_text` 词数必须在 **6 ~ 15 词**（约 2.5~4.5 秒）；
    - `body_text` 词数必须在 **16 ~ 42 词**；
    - `cta_text` 词数必须在 **4 ~ 14 词**。
  - 日语（`ja`）：按字符数折算等效时长约束（Hook `12 ~ 36` 字，Body `35 ~ 110` 字，CTA `8 ~ 32` 字）。
  - 违禁/高危广告词黑名单校验（如 `"100% guaranteed"`, `"miracle cure"`, `"make $10000 overnight"`），防止海外投流过审被拒。
  - `hook_visual_prompt` 必须非空且长度 >= 20 字符。
- **自动反思重试**：若 JSON 解析失败或 Guardrail 校验不通过，将**具体违例原因列表**拼入纠错消息反馈给 LLM，自动重试最多 **2 次**；超过仍失败则抛出带详细诊断信息的 `ScriptValidationError`。
- **Dry-run 行为**：`dry_run=True` 时不调用真实 LLM，根据 `product_name`、`pain_point`、`language` 直接生成符合全部护栏规则的确定性英文/目标语言 UGC 样例脚本。

### Stage 2：分段 TTS 合成与精确时间轴对齐（`tts_align.py`）
- **默认发音人映射**：按 `language` 自动提供默认的高自然度口语发音人（优先兼容 `edge-tts` 或上游已有 TTS 服务，如英文默认美式自然口语音色 `en-US-AriaNeural` / `en-US-AndrewNeural`）。
- **两段式合成铁律**：
  1. 单独合成 `hook.mp3`（应用变体语速 `tts_rate_multiplier`），用 `ffprobe` 测得 `hook_duration_ms`；
  2. 单独合成 `body_cta.mp3`（应用相同语速），用 `ffprobe` 测得 `body_cta_duration_ms`；
  3. 用 FFmpeg 生成 `120ms` 静音片段 `pause.mp3`，顺序拼接：`hook.mp3 + pause.mp3 + body_cta.mp3 -> full_voice.mp3`；
  4. 记录精确视觉切点：`visual_switch_ms = hook_duration_ms + 120`。
- **词级时间戳提取**：
  - 优先捕获 TTS 返回的词边界事件（如 `edge-tts` 的 `WordBoundary`）或调用 Whisper/faster-whisper 对 `hook.mp3` 与 `body_cta.mp3` 分别对齐并加上 `visual_switch_ms` 偏移量。
  - **兜底机制**：若环境离线或无 Whisper 模型，按词长权重在对应音频段精确时长内均匀插值生成 `list[WordTimestamp]`，确保永不崩溃且与两段边界精准对齐。
- **Dry-run 行为**：`dry_run=True` 时使用 FFmpeg `lavfi` `sine` 滤镜生成两段真实可用的测试音频（例如 `hook=3.2s`，`body_cta=6.8s`），走完全相同的 `ffprobe` 测时、拼接与时间轴偏移逻辑。

### Stage 3：Hook 画面策略引擎（`hook_provider.py`）
定义抽象接口 `BaseHookProvider.render_hook(prompt, duration_sec, recipe, output_path, dry_run) -> Path`：
1. **`LocalClipsHookProvider`**：扫描 `resource/ugc_hooks/` 下支持格式（`.mp4/.mov/.mkv`），按 `variant_index` 轮换挑选片段，裁切/循环并归一化至 `1080x1920@30fps`、精确时长 `duration_sec`。若目录为空，自动优雅降级为 `AIImageHandheldHookProvider`。
2. **`AIImageHandheldHookProvider`**（默认低成本推荐）：
   - 调兼容 OpenAI Images / 自定义 HTTP 生图接口生成 9:16 写实照片（`dry_run=True` 或未配置生图 Key 时，用 Pillow 或 FFmpeg 动态生成 1080x1920 带模拟构图与文字标签的测试图，不报错）。
   - 用 FFmpeg 将静态图渲染为 `duration_sec` 秒动态视频：
     - 依据 `recipe.hook_motion_direction` 施加缓慢平滑缩放（如 `1.0x -> 1.08x`）+ 极轻微正弦手持微晃动效（振幅 <= 6px），避免生硬 PPT 感；
     - 严格输出 `1080x1920`, `30fps`, `yuv420p`, `duration_sec`。
3. **`ExternalI2VHookProvider`**：预留外部 3 秒图生视频/对口型 Adapter 接口（从 `[ugc.i2v]` 读取 endpoint/key），未配置时打印明确 warning 日志并优雅降级至 `AIImageHandheldHookProvider`。

### Stage 4：产品录屏归一化与“3+12”混剪（`clip_composer.py`）
- **单段录屏归一化（`normalize_clip_to_portrait`）**：
  - 通过 `ffprobe` 读取输入宽高。
  - 无论输入是竖屏、方形还是横屏录屏，统一构建 FFmpeg 滤镜链：
    - 若本身接近 9:16（`width < height` 且比例接近 9:16）：按比例缩放填满 `1080x1920`（居中裁剪多余边缘，绝不拉伸）。
    - 若为横屏或明显非 9:16：底层放大裁剪至 `1080x1920` 并施加高斯模糊（`boxblur=20:5`），前景按原宽高比等比缩放至宽不超过 `1040`、高不超过 `1760` 居中叠加（`overlay=(W-w)/2:(H-h)/2`）。
  - 强制统一输出 `30fps`, `yuv420p`, `setsar=1`, `libx264`。
- **产品演示段编排（对齐 `body_cta_duration_sec`）**：
  - 对用户提供的 `1~5` 段录屏依次归一化并施加轻度提速 `setpts=PTS/<product_speed>`（默认 `1.15x`）；
  - 按总需求时长平均/顺序切分拼接；若素材总时长仍不足 `body_cta_duration_sec`，自动循环尾部或整体补足并精确 `trim` 截断到目标时长。
- **Hook + Body 拼接与转场**：
  - 使用 FFmpeg 将 `hook_video`（长度 `visual_switch_sec`）与 `body_video`（长度 `body_cta_duration_sec`）拼接。
  - 支持短促顺滑转场（`xfade=transition=fade:duration=0.18`，注意预留 `0.18s` 重叠缓冲保证最终视频总时长与 `full_voice.mp3` 误差 `< 0.25s`；若需极致稳定，亦支持精确零误差硬切）。

### Stage 5：TikTok 原生高亮 `.ass` 字幕（`subtitle_tiktok.py`）
- 分组算法：将 `list[WordTimestamp]` 切分为每屏 **2 ~ 4 词**（且单行字符 <= 18，保证手机大字不折行爆框）。
- 视觉样式（1080x1920 PlayRes）：
  - 字体：粗体无衬线（优先 `resource/fonts/` 下字体，回退 `Arial`/`DejaVu Sans`），字号 `78 ~ 86`；
  - 定位：`Alignment=2`（底部居中），`MarginV=460`（底部向上约 24% 安全区），`MarginL=110`，`MarginR=150`（避开右侧 TikTok 点赞栏）；
  - 描边与阴影：纯黑粗描边 `Outline=5`，`Shadow=2`；
  - **逐词高亮效果**：当前词发声时间段内，该词高亮为亮黄 `{\c&H00E6FF&}`（ASS 为 BGR 顺序，对应 RGB `#FFE600`）+ 轻微放大 `{\fscx108\fscy108}`，同屏其余词保持纯白 `{\c&HFFFFFF&}`。
- 烧录：通过 FFmpeg `ass=` 滤镜（注意对文件路径做规范转义）烧录到画面中。

### Stage 6：矩阵去重裂变与最终混音（`dedup.py` + `clip_composer.py`）
- `generate_dedup_recipes(batch_count, bgm_dir)` 为每个变体生成互不相同的 `DedupRecipe`：
  - 差异化 `tts_rate_multiplier`（如变体 1 用 `1.00`，变体 2 用 `1.05`，变体 3 用 `0.98`...）；
  - 差异化 `hook_motion_direction`；
  - 差异化画面安全微裁（1%~2%）与微弱 `eq` 亮度/对比度扰动；
  - 轮换 `resource/songs/` 下的 BGM（存在则以 `bgm_volume` 低音量循环混音并做结尾 0.5s 淡出）；
  - 清除源 metadata（`-map_metadata -1`）并写入唯一 `-metadata comment="ugc_<unique_seed>"`，保证每个变体文件哈希完全不同。

### Stage 7：成本与耗时账本（`cost_tracker.py`）
- 内置可配置单价表（默认参考：LLM 按 token、生图按张、TTS 按千字/免费 Edge-TTS 记 0）。
- 记录每个 Stage 的实际耗时（`perf_counter`）和费用明细，落盘 `storage/ugc_tasks/<task_id>/cost_report.json`。

---

## 4. 轻量级 Harness 验证与评测规范

### 4.1 黄金测试集（`tests/harness/golden_cases.json`）
至少内置 5 个典型海外出海产品用例：
1. `CleanBoost`（手机空间清理 App，英文）
2. `LeafSnap AI`（AI 植物拍照识别 App，英文）
3. `StreakFlow`（极简习惯打卡订阅 App，英文）
4. `SwiftPDF`（移动端 PDF 扫描转换工具，西班牙语 `es`）
5. `MagGrip Pro`（跨境磁吸车载手机支架，英文）

### 4.2 自动化测试套件
1. **`tests/test_ugc_guardrails.py`**：
   - 合法 `UGCScript` 一次通过；
   - `hook_text` 超出 15 词被拦截并触发重试，第 2 次返回合法 JSON 时成功恢复；
   - 包含违禁夸大词被拦截；
   - 超过最大重试次数抛出明确 `ScriptValidationError`。
2. **`tests/test_ugc_tts_subtitle.py`**：
   - 验证分段时长计算与 `visual_switch_ms` 偏移准确性；
   - 验证 `.ass` 文件包含合法的 `[Script Info]`、`PlayResX: 1080`、`PlayResY: 1920`、安全区边距与逐词高亮覆写标签。
3. **`tests/test_ugc_pipeline_dryrun.py`**（核心端到端干跑验收）：
   - 自动用 FFmpeg 在临时目录合成 2 段测试录屏（**一段竖屏 720x1280，一段横屏 1280x720**，刻意检验横竖屏混合归一化能力）；
   - 运行完整 `UGCPipeline`（`batch_count=2, dry_run=True`）；
   - 使用 `ffprobe` 自动断言：
     - 产出 2 个非空 MP4 文件且 `md5(v1) != md5(v2)`；
     - 两者视频流均为 `1080x1920`、`h264`、`yuv420p`、帧率约为 `30fps`；
     - 两者均包含 `aac` 音频流；
     - 视频总时长与对应音频时长误差 `< 0.35s`；
     - `cost_report.json` 存在且结构完整。
4. **`tests/harness/run_eval.py`**：
   - 支持 `--dry-run`（离线跑通 5 个黄金用例校验流程）与 `--live`（调用配置的真实 LLM 跑 5 个黄金用例），在终端打印 Markdown 格式的评测汇总表（一次性通过率、平均 Hook 词数、重试次数、平均耗时）。

---

## 5. 极简 WebUI 规格（`webui/ugc_studio.py`）
基于 Streamlit（与 `MoneyPrinterTurbo` 技术栈一致）提供开箱即用的极简演示控制台：
- 左侧/顶部核心输入区：
  - 产品名称、一句话核心痛点、卖点（多行输入，每行 1 条）
  - 上传 1~3 个产品/App 录屏 MP4（支持拖拽与本地临时保存）
  - 目标语言下拉、Hook 模式下拉、裂变数量滑块（1~5）、BGM 开关、Dry-run 离线演示开关
- 一键“生成 AI UGC 视频”按钮 + 7 步阶段状态进度条
- 结果展示区：
  - 展示生成的 `Hook / Body / CTA` 文案卡片（支持折叠/查看）
  - 并排展示所有变体视频的在线播放器 + 下载按钮 + **时长 / MD5 前 8 位 / 耗时 / 预估单条成本标签**
  - 一键展开查看原始 `cost_report.json`
