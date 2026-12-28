# Media Downloader

插件化多引擎 NAS 媒体下载、在线观看与有声书归档中心（FastAPI + 响应式前端，PC / 手机自适应）。

当前版本：**`v1.50`**

## 主要功能

- **多引擎下载**：统一管理 8 大下载引擎（`happy_capy`、B站 / YouTube、有声书 / 播客、Telegram、微博、X / Gallery-DL、抖音 / TikTok、通用下载）。
- **Happy Capy 聚合与在线观看**：组件订阅与分类浏览、跨组件搜索、在线选集与多季连播、外部播放器唤起、多季打包与备份导出。
- **B站 / YouTube 追更与搜索**：关键词搜索视频 / 频道，支持字幕下载、去重与定时追更。
- **有声书 / 播客**：多源搜索订阅，支持本地文件 / 文件夹（TXT、EPUB、PDF 等）转有声书、多节点 TTS 与自动回退。
- **Telegram / 微博 / X / 抖音**：频道/消息搜索归档、图文视频下载、定时增量追更与防风控队列。
- **文件浏览与播放**：支持视频、音频、PDF、TXT 等多格式浏览、在线预览与外部播放器唤起。
- **统一配置与同步**：集中管理代理、CookieCloud 自动同步、磁盘剩余空间红线、Emby `.nfo` 刮削及跨端偏好/进度同步。
- **智能投递**：提供 `POST /api/ingest` 接口，支持快捷指令一键分流下载。

## 快速开始

支持 `linux/amd64` 与 `linux/arm64`，镜像地址：**`ghcr.io/blusky0/media-downloader:latest`**。

```bash
mkdir -p media-downloader && cd media-downloader
# 准备 docker-compose.yml（按需修改挂载路径）
docker compose up -d
```

启动后访问：**`http://<你的NAS或服务器IP>:8791`**，在「设置」页按需配置代理、CookieCloud、磁盘红线与下载目录。

## 配套工具（`tools/`）

- `tools/启动_PC语音合成节点.pyw`：PC 端局域网语音合成节点。
- `tools/注册_外部播放器协议.py`：Windows 外部播放器（PotPlayer / VLC）协议注册与续播桥接。

## 本地构建

```bash
docker build -t media-downloader:latest .
```
