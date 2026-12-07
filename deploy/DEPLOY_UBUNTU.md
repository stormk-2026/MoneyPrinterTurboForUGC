# UGC Studio 服务器部署指南（Ubuntu 22.04 · `ugc.stormstudio.top`）

适用配置：阿里云杭州轻量应用服务器（Ubuntu 22.04，2 vCPU / 4 GiB 内存 / 200 Mbps 带宽）。

## 1. 添加 DNS 解析
在域名控制台添加一条 A 记录：
- 主机记录：`ugc`
- 记录值：你的服务器公网 IP（如 `47.114.112.184`）

## 2. 拉取代码并一键安装依赖
SSH 登录服务器后执行：
```bash
sudo mkdir -p /opt/ugc-studio
sudo git clone https://github.com/stormk-2026/MoneyPrinterTurboForUGC.git /opt/ugc-studio
cd /opt/ugc-studio
sudo bash deploy/install_ubuntu.sh
```
> 注：脚本会自动安装 `ffmpeg`/`ffprobe`、独立原生 Linux 版 `pippit-tool-cli`（无需 Node.js）以及 Python 3.11 依赖环境。如果服务器访问 GitHub 较慢，可把 `pippit-tool-cli-1.0.58-linux-amd64.tar.gz` 上传后放到 `/usr/local/bin/pippit-tool-cli`。

## 3. 配置所有者账号（三级权限：所有者 / 管理员 / 团队成员）
```bash
sudo cp /opt/ugc-studio/deploy/ugc-studio.env.example /etc/ugc-studio.env
sudo chmod 600 /etc/ugc-studio.env
sudo nano /etc/ugc-studio.env
```
只需配置所有者登录信息（默认账号 `stormg`）：
- `UGC_OWNER_USERNAME=stormg`
- `UGC_OWNER_PASSWORD=...`（强密码）

**三级权限隔离说明**：
- **所有者（`owner`，你自己）**：唯一可以配置和查看 LLM / 豆包 / 小云雀 API Key 的账号；可在网页侧栏添加/修改/删除**所有管理员（老板）与团队成员**以及**所有工作组**。
- **管理员（`admin`，发给老板）**：**看不到你的底层 API Key**；可在网页侧栏自由**新建/改名/删除自己的工作组**，以及**增删改查自己名下工作组的团队成员**，互不干扰其他管理员。
- **团队成员（`member`，运营员工）**：登录即用 AI 对话模式与专业表单生成下载视频，仅可见所属工作组的产品知识卡与可用演员形象。

## 4. 启动后台服务（开机自启 + 2G 内存上限保护）
```bash
sudo cp /opt/ugc-studio/deploy/ugc-studio.service /etc/systemd/system/ugc-studio.service
sudo systemctl daemon-reload
sudo systemctl enable --now ugc-studio
sudo systemctl status ugc-studio
```

## 5. 配置子域名反向代理 + HTTPS
- **若使用 Nginx**：
  ```bash
  sudo cp /opt/ugc-studio/deploy/nginx-ugc.stormstudio.top.conf /etc/nginx/sites-available/ugc.stormstudio.top
  sudo ln -s /etc/nginx/sites-available/ugc.stormstudio.top /etc/nginx/sites-enabled/
  sudo nginx -t && sudo systemctl reload nginx
  sudo certbot --nginx -d ugc.stormstudio.top
  ```
- **若使用 Caddy**：将 `deploy/caddy-ugc.stormstudio.top.Caddyfile` 追加到 `/etc/caddy/Caddyfile` 后执行 `sudo systemctl reload caddy`（自动签发 HTTPS 证书）。

## 6. 首次配置 API 与开老板账号
1. 打开 `https://ugc.stormstudio.top`，用所有者账号（`stormg`）登录。
2. 在左侧「模型与 API Key 设置」填入 LLM、豆包 TTS 与小云雀 Key（或直接从本机 `scp` 同步已整理的演员、母片和配置）：
   ```bash
   scp -r resource/ugc_actors resource/ugc_hooks config.toml root@47.114.112.184:/opt/ugc-studio/
   ```
3. 在左侧 **「人员与工作组管理（所有者）」** 里给老板新建一个 `admin` 账号（顺手勾填「为新管理员自动创建工作组」），把网址和该管理员账号发给老板——老板登录后就能自己建组、给员工开/删账号了！
