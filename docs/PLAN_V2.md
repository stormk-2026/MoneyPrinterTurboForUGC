# AI UGC Studio V2 增量实施计划（PLAN_V2）

本计划仅在 V1（`docs/PLAN.md` Phase 0–5 全部完成）基础上进行增量开发。
Codex 必须严格按 **V2-Phase 0 → V2-Phase 4** 顺序执行，每完成一个 Phase 必须实测通过并勾选复选框后再进入下一阶段。

---

- [x] **V2-Phase 0：基线检查与兼容性确认（只读）**
  - 运行现有 `pytest tests -q` 确认 V1 基线全部 PASS。
  - 检查 `test/services/test_packaging.py`（如存在）及 `desktop/` 下打包脚本对 `pyproject.toml`、`desktop/backend.py` 的具体校验规则，避免改动破坏上游打包测试。

- [x] **V2-Phase 1：数据契约扩展 + 真人演员库 + 分段音频透传**
  - 更新 `app/models/ugc_schema.py`（新增 `ai_talking_actor`、`LayoutMode`、`actor_id`、`actor_image_path`、`UGCActorProfile`）。
  - 更新 `app/services/ugc/tts_align.py`（在 `VoiceTrack` 中暴露 `hook_audio` 与 `body_cta_audio`）。
  - 实现 `app/services/ugc/actors.py`（演员库扫描、轮换选择、安全上传入库）并创建 `resource/ugc_actors/README.txt` 与 `resource/ugc_hooks/README.txt`。
  - 更新 `app/services/ugc/settings.py`、`app/services/ugc/cost_tracker.py`、`config.example.toml`（新增 `[ugc.talking_actor]` 与单价统计，并实现安全的配置持久化读写函数 `save_ugc_settings()`）。

- [x] **V2-Phase 2：AI 真人开口对口型引擎（Arcads 核心能力）**
  - 实现 `app/services/ugc/talking_actor.py`（支持 `gateway` 同步上传与 `async_poll` 提交轮询双协议，严格校验返回 MP4 魔数、不跟随未授权跳转、支持缺 Key 优雅降级）。
  - 更新 `app/services/ugc/hook_provider.py` 与 `app/services/ugc/pipeline.py`，将 `voice.hook_audio` / 演员底图与底视频透传给 `ai_talking_actor` 和 `external_i2v`。
  - 编写并运行 `tests/test_ugc_v2_talking_actor.py`，全部测试 PASS。

- [x] **V2-Phase 3：海外爆款排版模式（`split_screen` 上下分屏 + `pip_reaction` 画中画）**
  - 更新 `app/services/ugc/clip_composer.py`、`app/services/ugc/subtitle_tiktok.py`、`app/services/ugc/pipeline.py`，支持 `hook_then_demo`、`split_screen`、`pip_reaction` 三种布局模式，均严格遵守 1080x1920@30fps CFR、安全区字幕与去重裂变规则。
  - 编写并运行 `tests/test_ugc_v2_layouts.py`，用 `ffprobe` 校验两种新排版的多变体输出全部 PASS。

- [x] **V2-Phase 4：Tauri 2 桌面端打通 + 零命令行 WebUI + 全量回归**
  - 更新 `desktop/backend.py`（默认启动 `webui/ugc_studio.py`，支持 `MPT_DESKTOP_UI=classic` 回退原版 `Main.py`）、`pyproject.toml` 与 `desktop/build-windows.ps1`。
  - 升级 `webui/ugc_studio.py` 与 `app/controllers/v1/ugc.py`：
    - 新增「排版模式（经典 3+12 / 上下分屏 / 画中画）」与「真人演员选择」控件；
    - 新增侧边栏/折叠区「API Key 与模型设置（可视化保存至 `config.toml`）」、「真人演员上传入库」、「一键打开本地素材/成品目录」；
    - 桌面模式自动加载 `webui/desktop.css` 并保证无源码路径依赖。
  - 编写并运行 `tests/test_ugc_desktop_compat.py`。
  - 运行全量测试（`python -m pytest tests -q` 以及上游打包/核心测试），验证零回归。
  - 更新 `README_UGC.md`，补充“真人对口型 API 配置方法（含 Arcads 替代方案说明）”与“打 macOS `.app/.dmg` 及 Windows `.exe` 桌面包的分步操作指南”。
