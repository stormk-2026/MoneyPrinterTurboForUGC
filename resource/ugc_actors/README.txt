AI UGC Studio · 真人演员库

在工作台「真人演员库」中上传一张清晰的正面照，或一段 3–8 秒的真人反应视频。
仅使用已获本人授权的素材。启用线上对口型时，素材与配音会发送给你配置的服务。

也可手动新建子目录，例如 creator_01，并在其中放入 actor.json 和素材。
actor.json 示例

{
  "actor_id": "creator_01",
  "display_name": "Alex",
  "language_tags": ["en"],
  "default_voice": "en-US-AriaNeural",
  "portrait_image": "portrait.jpg",
  "reference_video": "reaction.mp4"
}

actor_id 必须与目录名一致。使用 1–64 个英文字母、数字、下划线或短横线，
首位为字母或数字。照片和视频可任选一种，删除未提供素材对应的字段。
照片支持 JPG、PNG、WebP（≤20 MiB，≤2400 万像素），视频支持 MP4、MOV（≤200 MiB）。
素材必须放在 actor.json 旁边，字段只填文件名。不要填路径、链接或使用软链接。
