# Media Downloader

插件化多引擎 NAS 媒体下载、在线观看与有声书归档中心（FastAPI + 响应式前端，PC / 手机自适应）。

当前版本：**`v2.19`**（Sunytshine fork，基于上游 blusky0/media-downloader v2.12）

> 本 fork 由 GitHub Actions 自动构建多架构镜像（linux/amd64、linux/arm64）并推送到 GHCR，推送到 `main` 即触发。更新记录见 [CHANGELOG.md](CHANGELOG.md)。

## v2.19 更新说明（2027-01-02）

- 统一下载队列失败/已取消任务的「换源 / 刷新源」升级为独立图文弹窗：集中展示每个候选源的封面图（自动走封面代理兜底）、来源组件标签、剧名、集数/备注、两行简介与「用这个源重试」按钮，支持按来源筛选与手动「刷新源」重搜，不再撑爆队列任务卡片。

## v2.18 更新说明（2027-01-02）

- 打开统一下载队列时，失败/已取消任务自动刷新其他源候选并直接展示，不用先点按钮；「刷新源」可强制重新搜索，候选结果有缓存，轮询不重复搜。

## v2.17 更新说明（2027-01-02）

- 统一下载队列失败/已取消的 Happy Capy 任务新增「换源」按钮：自动在其他组件里按剧名搜索同名条目，选一个源即可换源重试（沿用原任务合并设置，已下载集自动跳过），某个组件源挂了不用再手动去别的组件重新找剧。

## v2.16 更新说明（2027-01-02）

- 统一下载队列里失败/已取消的任务新增「重试」按钮（Happy Capy / 通用下载），不用再调接口手动重试；Happy Capy 重试会自动跳过已下载集，只补缺集。

## v2.15 更新说明（2026-12-29）

- Happy Capy 剧集改用 Emby 标准多集命名：单集 `<剧名> - S01E008.mp4`，合并卷 `<剧名> - S01E001-E007.mp4`，Emby 可按季/集范围正确识别。解析兼容旧 `E001-E007` 命名，存量目录追更计数、合并、nfo 生成不受影响；合并时保留的单集会自动改名为新格式。

## v2.14 更新说明（2026-12-29）

- nfo 字段完善（参考 Kodi/Emby 标准 nfo 结构）：tvshow/movie 新增 sorttitle、uniqueid（happycapy 组件:item）、releasedate、tag、poster/thumb/fanart 引用；单集 nfo 新增 originaltitle、plot/outline、runtime（ffprobe 实测分钟数）、premiered/releasedate、thumb，合并卷带 displayseason/displayepisode；season.nfo 新增 showtitle、plot/outline、海报引用。已有旧 nfo 会自动补齐缺失字段，单集/季 nfo 每次刷新为新格式。
- 通用单视频 nfo（抖音/Telegram/微博等）同步补齐 sorttitle、releasedate、runtime、outline、actor、tag。
- 合并后不再生成 `.merge_manifest.json`：追更集数改为直接解析合并卷文件名范围（E001-E007 = 7 集），旧目录遗留的 manifest 会在下次合并时自动清理。

## v2.13 更新说明（2026-12-29）

- 修复 Happy Capy 整剧只下载第 1 集：剔除推荐视频时改用集名判断，不再把长剧第 2 集起误判为推荐（实测 121 集短剧此前只下 1 集）。
- 修复 nfo 没有简介：详情接口的 `description` 写入 `tvshow.nfo` 的 plot/outline，已有占位简介的 nfo 会自动刷新。
- 全集下载复用单集模式已下载的 E01.mp4（自动改名为 E001.mp4），避免重复下载与按季合并重复。
- 抖音 nfo 把作品描述作为简介写入，不再用源链接占位。
- 新增回归测试 `tests/test_happy_capy_regressions.py`（含分类页 token 参数保留，上游 v2.12 已修复 422）。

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

支持 `linux/amd64` 与 `linux/arm64`，镜像地址：**`ghcr.io/sunytshine/media-downloader:latest`**（上游原版：`ghcr.io/blusky0/media-downloader:latest`）。

将以下内容保存为 `docker-compose.yml`（按需修改挂载目录与可选环境变量）：

```yaml
services:
  media-downloader:
    image: ghcr.io/sunytshine/media-downloader:latest
    container_name: media-downloader
    restart: always
    ports:
      - "8791:8791"
    environment:
      - TZ=Asia/Shanghai
      - CONFIG_ROOT=/config
      - DOWNLOAD_ROOT=/downloads
      - AUDIOBOOK_ROOT=/audiobooks
      # 可选：局域网代理（无需代理留空即可）
      - DEFAULT_PROXY_URL=
      - DEFAULT_SOCKS5_PROXY=
      # 可选：外部服务默认地址（均可在网页设置中修改）
      - DEFAULT_WIDGETS_URL=
      - DEFAULT_COOKIECLOUD_URL=
      - DEFAULT_COOKIECLOUD_UUID=
      - TIKTOK_DOWNLOADER_URL=http://tiktok-downloader:5555
    volumes:
      - ./config/media_downloader:/config/media_downloader
      - ./config/happy_capy:/config/happy_capy
      - ./config/gallery_dl:/config/gallery_dl
      - ./downloads:/downloads
      - ./audiobooks:/audiobooks
    depends_on:
      - tiktok-downloader

  # 可选：抖音 / TikTok 伴生解析服务（不需要时可连同上方 depends_on 一并删除）
  tiktok-downloader:
    image: joeanamier/tiktok-downloader:latest
    container_name: tiktok-downloader
    restart: always
    ports:
      - "5555:5555"
    environment:
      - TZ=Asia/Shanghai
    volumes:
      - ./config/tiktok_downloader:/app/Volume
```

启动服务：

```bash
docker compose up -d
```

启动后访问：**`http://<你的NAS或服务器IP>:8791`**，在「设置」页按需配置代理、CookieCloud、磁盘红线与下载目录。

## 添加 Happy Capy 详细步骤

`Media Downloader` 本身不包含视频源，需对接已部署的 **Happy Capy** 后端服务（默认端口 `8789`）：

1. **确认后端地址**：先确认 Happy Capy 服务已运行，且浏览器可正常访问订阅清单地址：
   `http://<你的HappyCapy服务IP>:8789/widgets.json`
2. **页面内一键添加（推荐）**：
   - 打开 `Media Downloader` 网页端，切换到 **Happy Capy** 页面；
   - 在顶部订阅地址输入框中填入 `http://<你的HappyCapy服务IP>:8789/widgets.json`；
   - 点击右侧 **「同步」** 按钮，自动拉取全部组件与分类列表。
3. **环境变量预设（可选）**：也可在 `docker-compose.yml` 中直接填写以下变量，启动时自动作为默认地址：
   ```yaml
   - DEFAULT_WIDGETS_URL=http://<你的HappyCapy服务IP>:8789/widgets.json
   ```
4. **同步后建议操作**：
   - 点击 **「刷新缓存」** 或 **「检测状态」** 预加载各组件分类并刷新可用状态；
   - 需要走代理的组件可在对应设置中启用局域网代理；
   - 如需 Emby 刮削，可在「设置」页开启 `.nfo` 与封面生成；
   - 支持跨组件同名检测：下载时如检测到其他组件已下载同名剧集，会自动弹出时长 / 分辨率 / 画面相似度对比窗。

## 配套工具（`tools/`）

- `tools/启动_PC语音合成节点.pyw`：PC 端局域网语音合成节点。
- `tools/注册_外部播放器协议.py`：Windows 外部播放器（PotPlayer / VLC）协议注册与续播桥接。

## 本地构建

```bash
docker build -t media-downloader:latest .
```
