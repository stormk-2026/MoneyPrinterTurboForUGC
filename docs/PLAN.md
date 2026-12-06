# AI UGC Studio 分阶段实施计划（PLAN）

Codex 必须严格按 **Phase 0 -> Phase 5** 顺序执行。
**每完成一个 Phase，必须实际运行该阶段的验证命令并全部通过后，勾选对应复选框，再进入下一个 Phase。**

---

- [x] **Phase 0：环境探查与底座初始化**
  - 检查当前仓库根目录是否已包含 `MoneyPrinterTurbo` 源码（判断 `app/services/` 是否存在）。
  - **若尚未拉取上游源码**：
    - 尝试浅克隆 `https://github.com/harry0703/MoneyPrinterTurbo.git` 到临时目录 `_upstream_mpt`，将其内容（排除 `.git`，且严禁覆盖已有的 `AGENTS.md` 与 `docs/`）同步到当前目录并删除 `_upstream_mpt`。
    - 若因网络受限无法克隆上游仓库，则直接按 `AGENTS.md` 与 `docs/UGC_SPEC.md` 规定的完全一致目录规范（`app/models/`、`app/services/ugc/`、`app/controllers/v1/`、`webui/`、`resource/ugc_hooks/`、`resource/fonts/`、`resource/songs/`、`tests/`、`config.example.toml`、`requirements.txt`）初始化精简兼容的 FastAPI + Streamlit 底座。
  - 检查本机环境：`python3` 版本、`pytest`、`ffmpeg`、`ffprobe` 可用性，如缺少运行必须的基础 Python 依赖（如 `pydantic`, `fastapi`, `uvicorn`, `streamlit`, `pillow`, `pytest`, `httpx` 等），优先在项目 `.venv` 中配置并记录。
  - 输出简洁的 Phase 0 探查报告。

- [x] **Phase 1：数据契约 + 结构化 UGC 脚本引擎 + Guardrail + 成本账本**
  - 实现 `app/models/ugc_schema.py`。
  - 实现 `app/services/ugc/script_gen.py`（含多语言 Prompt 模板、JSON 提取与修复、Guardrail 物理护栏、最多 2 次自动重试、Dry-run Mock）。
  - 实现 `app/services/ugc/cost_tracker.py`。
  - 编写并运行 `tests/test_ugc_guardrails.py`，全部测试 PASS。

- [x] **Phase 2：分段 TTS 精准对齐 + TikTok 安全区 `.ass` 字幕引擎**
  - 实现 `app/services/ugc/tts_align.py`（分段合成 `hook` 与 `body_cta`、`ffprobe` 精准测时、120ms 换气拼接、词级时间轴提取与兜底、Dry-run FFmpeg 测试音生成）。
  - 实现 `app/services/ugc/subtitle_tiktok.py`（2~4 词分组、TikTok 安全区坐标、当前朗读词亮黄高亮 `.ass` 渲染）。
  - 编写并运行 `tests/test_ugc_tts_subtitle.py`，全部测试 PASS。

- [x] **Phase 3：FFmpeg “3+12” 混剪核心引擎 + 去重裂变 + 全链路干跑验收**
  - 实现 `app/services/ugc/hook_provider.py`（`LocalClipsHookProvider`、`AIImageHandheldHookProvider`、`ExternalI2VHookProvider` 抽象与优雅降级）。
  - 实现 `app/services/ugc/clip_composer.py`（横竖屏自动归一化高斯模糊垫底、多段录屏变速/裁剪/循环对齐、Hook+Body 精准拼接、`.ass` 字幕烧录、BGM 混音）。
  - 实现 `app/services/ugc/dedup.py` 与 `app/services/ugc/pipeline.py`（串联 7 步流程、异步/同步执行支持、临时目录管理与清理）。
  - 编写并运行 `tests/test_ugc_pipeline_dryrun.py`（含横屏+竖屏混合录屏输入、`batch_count=2`、`ffprobe` 全项断言 + MD5 去重断言），贴出真实通过日志。

- [x] **Phase 4：FastAPI 路由挂载 + 极简 AI UGC Studio 前端页面**
  - 实现 `app/controllers/v1/ugc.py`（支持录屏文件上传、提交 UGC 生成任务、查询任务状态与结果、下载成片），并挂载到 FastAPI 应用入口。
  - 实现 `webui/ugc_studio.py`（极简面向老板演示的 Streamlit 控制台，支持 Dry-run 与真实模式切换、视频并排预览与单条成本卡片）。
  - 编写基础 API 冒烟测试或验证 FastAPI App 与 `webui/ugc_studio.py` 无导入错误、语法错误，接口可正常响应。

- [x] **Phase 5：轻量级 Harness 评测脚本 + 使用与部署文档**
  - 创建 `tests/harness/golden_cases.json`（5 个出海典型案例）与 `tests/harness/run_eval.py`，实际运行 `python tests/harness/run_eval.py --dry-run` 验证 Markdown 评测表正常输出。
  - 运行全量 `pytest` 回归测试，确保所有测试 100% PASS。
  - 创建根目录 `README_UGC.md`（清晰列出依赖安装、`config.toml` 配置、运行全量测试、启动 FastAPI 与 `webui/ugc_studio.py` 命令，以及如何往 `resource/ugc_hooks/` 放入真人 Hook 素材）。
