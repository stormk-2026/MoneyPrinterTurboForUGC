UGC Studio 随包内置素材目录（用于公司内部分发安装包）
========================================================

- `actors/`：放入要随安装包默认内置的真人演员文件夹（每个子目录包含 `actor.json` + 正面照片或参考视频，可直接从本机 `resource/ugc_actors/` 复制已整理好的子目录进来）。
- `hooks/`：放入要随安装包默认内置的 4 秒情绪母片（按 `frustrated/`、`surprised/`、`casual/`、`general/` 子目录放置 MP4）。

打包时会自动随安装包分发；同事首次启动 UGC Studio 时会自动补齐到本机演员库和母片库，且绝不会覆盖同事自己新增的素材。
提示：打包 macOS 安装包时也可以直接运行 `./desktop/build-macos.sh --dmg --include-local-assets`，把本机当前演员库和母片库一键打进公司版安装包。
