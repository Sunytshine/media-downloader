# Media Downloader 统一媒体下载中心

插件化多引擎 NAS 统一媒体下载、在线观看与有声书归档中心（FastAPI + 原生响应式前端，PC / 手机自适应），统一整合代理设置、CookieCloud 全平台自动同步、定时增量追更、跨端进度/偏好同步、Emby `.nfo` 刮削及 iOS 快捷指令一键投递入口。

当前版本：**`v1.41`**

---

## 核心引擎与能力（8 大引擎）

1. **Happy Capy 引擎（`happy_capy`）**
   - 自定义 `widgets.json` 组件订阅展开、分类浏览、跨组件并发搜索与下载去重。
   - **在线选集与多季连播**：点击卡片封面/剧名即可弹窗观看（内置本地 `hls.min.js` + `Range` 流式透传 + `.m3u8` 实时重写），自动异步探测多季并支持分段选集、自动连播、跨端断点续播、本地已下载集数优先秒开、音量/倍速/静音持久化、手机端横竖屏切换。
   - **外部播放器无缝连播**：支持一键唤起 **PotPlayer / VLC / Infuse / nPlayer / MX Player**，通过懒解析 `GET /api/engines/happy_capy/playlist.m3u` 与 `/ep_stream` 实现整季自动连播并携带当前播放进度续播（唤起时自动暂停网页端）。
   - **多季全季与批量追更**：支持多季勾选、按时长/按集数/按季无损打包（校验后自动删原分集）、组件分类批量扫描订阅、每日定时缓存刷新与追更/新季缺季巡检。
   - **健康状态与导出备份**：支持全量组件检测、`正常 / 无数据 / 异常` 状态徽章及自动沉底；一键 **`导出Capy备份`**（现场拉取 `widgets.json` 生成 `AES-256-GCM` 加密全量备份并自动将异常/无数据页签排在末尾）。
2. **B站 / YouTube 专线追更（`video_subs`）**
   - 基于 `yt-dlp` + `ffmpeg`，自动识别 `b23.tv` / UP 主主页 / YouTube `@频道` / 播放列表；支持自动代理策略、中英 `.srt` 字幕、画质限制、`--download-archive` 永久去重与 22~27h 随机定时追更。
   - **双平台关键词搜索**：支持搜索 `视频` / `UP主(频道)`、排序筛选、分页加载更多、30s 缓存、搜索历史跨端同步，并内置**轻量封面中转**（防 B站 403 防盗链及免代理加载 YouTube 缩略图）。
3. **有声书 / 播客引擎（`podcast`）**
   - **多源有声搜索**：集成 **Apple Podcasts (RSS)**、**B站有声**、**YouTube 有声** 与 **Internet Archive 公版有声书**，一键订阅或转换。
   - **文件 / 文件夹转有声书**：支持从 NAS 文件浏览器选择（含**选此文件夹**）或浏览器直接上传 **`.txt` / `.md` / `.epub` / `.pdf` / 音视频**；支持**多章节自然序合为同一本**、**多本书依次入队**、**合并单文件并按体积上限自动分卷（默认 `200 MB/卷`）**、**音质/码率控制（`64k/96k/128k/192k`）**、**章数上限（`0=全部章节`）**及断点续转。
   - **多节点 TTS 与低优先级让路**：默认支持 **PC / 远程 OpenAI 兼容 `/v1/audio/speech` 节点**（附 **`tools/启动_PC语音合成节点.pyw`**），离线/出错自动回退 **NAS 内置 `edge-tts`**；支持**音色切换自动试听**与节点连通状态徽章；默认开启**其他下载优先（章节间隙自动让路）**与手动暂停/继续。
4. **Telegram 归档引擎（`telegram`）**
   - 集成 `Telethon` 客户端，支持网页端手机号验证码与两步验证登录、已加入频道/群组下拉选择、媒体类型筛选、单线程限速防风控及按消息 ID 断点增量续抓。
   - **内置搜索**：支持模糊搜索已加入的频道/群组（一键填入/订阅），以及搜索指定频道内消息/文件关键词并一键下载单条附件。
5. **微博引擎（`weibo`）**：支持博主主页、单条帖子、视频号及图片直链；支持图文/图片/视频筛选与定时追更。
6. **X / Gallery-DL 引擎（`gallery_dl`）**：严格单线程串行防风控队列、X 列表自动展开、22~27h 随机定时追更、首次全量与增量 `-A 10` 中止。
7. **抖音 / TikTok 引擎（`douyin`）**：联动伴生容器 `tiktok-downloader:5555`，支持整段分享口令提取、无水印免 Cookie 兜底、博主追更与去重。
8. **通用下载 & 智能投递（`generic` + `/api/ingest`）**：自动识别 `.m3u8` / 直链 / `yt-dlp`；提供 `POST /api/ingest` 供 iOS 快捷指令一键分流投递。

### 通用能力
- **文件浏览与预览**：支持视频、音频、PDF、TXT 等多格式浏览与在线播放，提供**外部播放器唤起**、**复制直链**、**新窗口/下载**及 **`复制 SMB`**（PC 一键映射 `\\<NAS_IP>\downloads\...` / `audiobooks\...`）。
- **全局磁盘红线保护**：统一设置剩余空间红线（默认 `100 GB`，`0` 为不限制），低于红线时自动暂停全部引擎派发。
- **PC / 手机跨端同步**：组件排序、筛选偏好、搜索历史、在线播放进度、音量/倍速/自动连播设置统一通过 `/api/ui-prefs` 实时同步。

---

## 配套桌面小工具（`tools/`）

- `tools/启动_PC语音合成节点.pyw`：Windows PC 端双击运行，提供局域网 OpenAI 兼容 `/v1/audio/speech` 语音合成节点（默认端口 `8880`，直连 `edge-tts`）。
- `tools/注册_外部播放器协议.py` + `tools/player_bridge.py`：免管理员权限一键注册 Windows `potplayer://` 与 `vlc://` 协议，自动剥离前缀、修复转义字符并支持 `/seek=` / `--start-time=` 带进度续播。

---

## 快速开始（Docker Compose）

支持 `linux/amd64`（x86_64 群晖/PC）与 `linux/arm64`（ARM NAS/树莓派/Mac）双架构，镜像托管于 GitHub Container Registry：**`ghcr.io/blusky0/media-downloader:latest`**。

```bash
mkdir -p media-downloader && cd media-downloader
# 下载本仓库 docker-compose.yml（或按需修改挂载路径）
docker compose up -d
```
启动后浏览器访问：**`http://<你的NAS或服务器IP>:8791`**。

### 初始配置指引
- **设置页**：按需填写局域网代理地址、CookieCloud 地址/UUID/端对端密码（自动同步抖音、X、B站、YouTube、微博 Cookie）、全局磁盘红线、Emby `.nfo` 开关及 Telegram `API ID` / `API Hash`。
- **目录结构**：所有下载文件统一归集在 `/downloads/MediaDownloader/` 下；有声书直出 `/audiobooks/`。

---

## 本地构建（可选）

```bash
docker build -t media-downloader:latest .

# 国内网络加速示例
docker build \
  --build-arg APT_MIRROR=mirrors.tuna.tsinghua.edu.cn \
  --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
  --build-arg PROXY_URL=http://127.0.0.1:7890 \
  -t media-downloader:latest .
```

## 扩展新引擎
在 `app/engines/<新引擎名>/` 实现 `EngineDescriptor`，并在 `app/main.py` 调用 `register_engine(...)` 即可自动挂载路由、统一队列与健康汇总。
