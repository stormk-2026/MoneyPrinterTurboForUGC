# AGENTS.md — AI UGC Studio 工程宪章与不可违背约束

本仓库旨在构建面向海外社媒（TikTok / YouTube Shorts / Reels）与买量投流（Meta / TikTok Ads）的 **AI UGC 爆款混剪工作台（AI UGC Studio）**，基于 `MoneyPrinterTurbo` 进行非破坏性增量二次开发（若当前环境无法拉取上游仓库，则按同一目录规范构建精简兼容底座）。

所有代码与改动必须严格遵守以下工程红线，**严禁跳过、降级或敷衍验证**。

---

## 1. 架构隔离红线（非破坏性增量改造）
- **严禁破坏原有功能**：若基于 `MoneyPrinterTurbo` 上游代码，严禁大规模删除或重构原版核心链路与既有 API。
- **独立命名空间**：所有 UGC 专属逻辑必须收敛在清晰的独立模块中：
  - 数据契约：`app/models/ugc_schema.py`
  - 核心服务包：`app/services/ugc/`
    - `script_gen.py`（结构化 UGC 脚本生成 + Guardrail 护栏）
    - `tts_align.py`（分段 TTS 合成 + 精确毫秒时长测量 + 词级时间轴提取）
    - `hook_provider.py`（前 3~4 秒 Hook 画面策略引擎）
    - `clip_composer.py`（产品录屏归一化 + 时长编排 + FFmpeg 混剪）
    - `subtitle_tiktok.py`（TikTok 安全区逐词高亮 `.ass` 字幕生成）
    - `dedup.py`（矩阵批量去重裂变配方与扰动滤镜）
    - `cost_tracker.py`（单任务与单变体耗时与成本账本）
    - `pipeline.py`（完整 7 步编排状态机）
  - 后端接口：`app/controllers/v1/ugc.py`（在 FastAPI 入口做最小化路由挂载）
  - 工作台前端：`webui/ugc_studio.py`（独立运行入口，或以独立主页面挂载到现有 WebUI）
- **配置兼容**：保持原 `config.toml` 向后兼容（若无则创建 `config.example.toml` 及默认加载逻辑），新增配置统一收纳在 `[ugc]` 节点下并提供开箱可用的安全默认值。

---

## 2. 音视频工程铁律（防线上翻车的核心红线）

### 铁律 A：分段 TTS 精准音画对齐（严禁整段瞎猜切点）
- 严禁把 `hook_text + body_text + cta_text` 拼成一整段字符串做一次 TTS 后再按字数比例猜切换时间点。
- **必须分别合成两段独立语音文件**：`hook_audio`（对应 `hook_text`）与 `body_cta_audio`（对应 `body_text + cta_text`）。
- 必须使用 `ffprobe` 读取两段音频的精确毫秒时长（`hook_duration_ms`、`body_cta_duration_ms`），再拼接为总音轨（中间保留 `120ms` 自然换气静音，避免语气生硬）。
- 前段 Hook 视频渲染时长必须严格对齐 `hook_duration_ms`（含静音衔接补偿），后段产品录屏总时长必须严格对齐 `body_cta_duration_ms`，确保“前 3 秒钩子话音刚落，画面毫秒级切入产品/App 实操录屏”。

### 铁律 B：纯 FFmpeg 列表传参管线（拒绝 MoviePy 逐帧瓶颈）
- 严禁使用 MoviePy 对整条 1080x1920 视频做逐帧像素级渲染（极慢且极易 OOM）。
- 所有归一化、运镜、转场、字幕烧录、BGM 混音、去重微扰动操作，必须通过 Python `subprocess.run(cmd_list, check=True, capture_output=True, text=True)` 以**参数列表**方式调用原生 `ffmpeg` / `ffprobe`。
- 严禁使用 `shell=True` 拼接外部路径（防止路径含空格、特殊字符或命令注入）。

### 铁律 C：素材强制归一化（防 FFmpeg concat 崩溃与画面拉伸）
- 任何进入拼接阶段的 Hook 素材与用户上传的录屏素材，必须先归一化为严格统一的中间规格：
  - 分辨率：`1080x1920`（9:16 竖屏）
  - 帧率：`30fps`（CFR 恒定帧率）
  - 视频编码：`libx264`，像素格式：`yuv420p`，`setsar=1`
  - 音频编码：`aac`，采样率 `44100Hz`，双声道（若原录屏无音轨，生成静音轨或仅使用最终混音轨）
- **横屏/非 9:16 录屏兼容**：严禁直接拉伸变形！必须采用“背景放大 + 高斯模糊（boxblur/gblur）垫底 + 前景按原宽高比居中完整适配”的标准化滤镜链。

### 铁律 D：TikTok / Shorts 安全区字幕约束
- 生成 `.ass` 字幕时必须严格避开海外短视频平台的原生 UI 遮挡区域（底部标题/操作栏、右侧点赞评论栏）：
  - 垂直位置位于底部向上 **22% ~ 28%** 安全区（1920 高度下 `MarginV` 约在 `420 ~ 520` 之间）；
  - 左右留出安全边距（`MarginL >= 110`, `MarginR >= 140`），防止右侧头像/点赞按钮遮挡文字；
  - 字体优先加载仓库 `resource/fonts/` 内置字体并做跨平台回退，严禁硬编码某台机器的绝对字体路径。

---

## 3. 代码规范、Mock 能力与资源清理
- 严禁硬编码任何 API Key 或本机绝对路径，敏感密钥统一从环境变量或 `config.toml` 读取。
- 所有外部付费依赖（LLM、生图 API、外部图生视频/对口型 I2V API）必须通过抽象基类/Adapter 封装，并提供 **100% 离线可运行的 `dry_run=True` Mock 实现**。
- 每个任务的中间临时文件必须隔离在 `storage/ugc_tasks/<task_id>/tmp/` 中，任务结束后默认清理中间碎片文件（可通过 `keep_temp=True` 保留以便排错），仅保留最终成片、脚本 JSON 与成本报告。

---

## 4. 强制验证与反偷懒条款
- **绝不跳过验证**：严格遵循 `docs/PLAN.md` 逐 Phase 执行，每完成一个 Phase 必须实际运行对应 `pytest` / 验收脚本，并把真实命令行输出汇报给用户。
- **禁止伪造输出**：若本地缺少 `ffmpeg`、`ffprobe` 或某些 Python 依赖，优先检查虚拟环境/系统路径并安装；如遇环境阻断，如实报告错误和位置，禁止口头宣称“已通过”。
- **产物客观校验**：最终视频必须通过 `ffprobe` 自动脚本断言（分辨率、编码、时长对齐误差、多变体 MD5 差异），不接受“肉眼看起来代码没问题”。

---

## 5. V2 增量红线（真人对口型与桌面端打包）
- **向后兼容铁律**：V2 所有新增字段（`layout_mode`、`actor_id`、`actor_image_path`、`ai_talking_actor`、`[ugc.talking_actor]`）必须有安全默认值，严禁破坏任何 V1 测试（`tests/test_ugc_*.py`）及上游打包/核心测试（`test/`）。
- **演员库与上传安全**：所有用户上传的演员头像/底视频和 `actor_id` 必须严格校验文件名与路径，禁止任何路径穿越（`..`）、软链接逃逸或未校验外链下载；第三方对口型接口返回的响应必须校验 MP4 文件头（`ftyp`）。
- **配置原子写入与密钥脱敏**：桌面版 UI 保存配置到 `config.toml` 时，必须只更新 `[ugc]` 节并完整保留原有非 UGC 配置，采用临时文件原子替换写入；严禁将 `api_key` 打印到日志、报错信息或 `cost_report.json`。
- **桌面运行路径无关性**：桌面版打包后代码位于 `site-packages`（`is_source_checkout() == False`），任何 UGC 模块严禁通过相对当前目录寻找 `config.toml`、`storage/` 或 `resource/`，必须 100% 通过 `app.paths` 获取运行时路径。

