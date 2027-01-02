# 更新记录

本仓库为 [blusky0/media-downloader](https://github.com/blusky0/media-downloader) 的 fork，镜像由 GitHub Actions 自动构建并推送到 `ghcr.io/sunytshine/media-downloader`（`latest` + 短 SHA 标签，linux/amd64、linux/arm64）。

## v2.21（2027-01-02，fork）

- 移除下载前冗余的 `build_output_dir(...).mkdir()` 与搜索硬链接目录创建逻辑，彻底不再自动生成无用的 `推荐 最新`、`搜索` 等空文件夹或污染 Emby 媒体库的 `搜索/` 目录。
- 精简并合并 Happy Capy「目录保存模板」中重复/失效的选项（旧 `平铺 / 标题.mp4` 实际行为与「去掉组件，保留剧名与季」完全一致，旧 `组件 / 类别` 实际也不按分类拆分），统一为清晰的两项：`组件 / 剧名 / Season 01`（`provider`）与 `剧名 / Season 01（去掉组件，平铺剧集）`（`show_season`），并自动兼容旧配置值。

## v2.20（2027-01-02，fork）

- 统一下载队列（Happy Capy 与通用下载）每条任务新增「删除」按钮与确认弹窗（`#uqDeleteModal`），支持选择「仅删除记录」或「删除记录并删文件夹」。
- `DELETE /api/engines/happy_capy/tasks/{task_id}?delete_files=true` 支持安全校验并删除对应季/剧集目录（单季剧连带清理仅剩元数据的剧集目录，多季剧保留其他季，同步移除去重记录，防止越界误删根目录或组件目录）；通用下载 `DELETE /api/engines/generic/tasks/{tid}?delete_files=true` 同步支持。
- Happy Capy「目录保存模板」新增 `标题 / 季（无组件，如 剧名 / Season 01）`（`show_season`），下载器实际生效去掉组件层目录，仅保留剧名与对应季目录。

## v2.19（2027-01-02，fork）

- 统一下载队列「换源 / 刷新源」改为独立图文弹窗（`#uqSourcesModal`），不再把长串纯文字候选堆在任务卡片里。
- 弹窗内每个候选源展示封面图（自动走封面代理兜底）、组件来源标签、剧名、集数/备注、两行简介以及「用这个源重试」按钮，并支持按来源筛选与手动点击「刷新源」强制重搜。
- `/api/engines/happy_capy/tasks/{id}/sources` 补充返回 `description` 简介字段，便于区分同名不同版本的剧集。

## v2.18（2027-01-02，fork）

- 统一下载队列打开时自动刷新失败/已取消任务的其他源候选并直接展示，不用先点「换源」；按钮改为「刷新源」强制重新搜索。候选结果前后端双层缓存（后端 10 分钟），队列轮询不重复搜索。

## v2.17（2027-01-02，fork）

- 统一下载队列失败/已取消的 Happy Capy 任务新增「换源」按钮：自动在其他组件里按剧名搜索同名条目，选一个源即可用该源重新入队下载（沿用原任务合并设置，已下载集自动跳过）。

## v2.16（2027-01-02，fork）

- 统一下载队列中失败/已取消的 Happy Capy 与通用下载任务新增「重试」按钮，点击后重新入队（Happy Capy 重试自动跳过已下载集，只补缺集）。

## v2.15（2026-12-29，fork）

- Happy Capy 剧集改用 Emby 标准多集命名 `<剧名> - S01E001-E007.mp4`（单集 `S01E008`），新增 `naming.py` 统一生成/解析，兼容旧 `E001-E007` 命名；合并保留单集自动改名。

## v2.14（2026-12-29，fork）

- nfo 字段完善：tvshow/movie/season/单集 nfo 补齐 sorttitle、uniqueid、releasedate、tag、poster/thumb/fanart、plot/outline、runtime（ffprobe 实测）、displayepisode 等标准字段；已有旧 nfo 自动补齐，单集/季 nfo 刷新为新格式。
- 合并后不再写 `.merge_manifest.json`，追更集数改由合并卷文件名范围解析（E001-E007 = 7 集），旧 manifest 下次合并时自动清理。

## v2.13（2026-12-29，fork）

基于上游 v2.12。

- 修复 Happy Capy 整剧只下载第 1 集：`_mark_rec_episodes` 改用集名（`episode_title`）判断推荐视频。此前 `get_all_episodes` 每集的 `title` 都是剧名，长剧第 2 集起被全误判为推荐并剔除（实测 121 集短剧只下 1 集）；downloader 调用处同步修正。
- 修复 nfo 没有简介：详情接口的 `description` 一路传到 `write_hc_series_nfo`，`tvshow.nfo` 的 `<plot>`/`<outline>` 写真实简介，已有占位简介的 nfo 会被自动刷新；`write_hc_movie_nfo` 同步支持 plot 参数。
- 全集下载复用单集模式已下载的 `E01.mp4`（自动改名为 `E001.mp4`），避免重复下载和按季合并时重复一集。
- 抖音 nfo 把作品描述（desc）作为简介写入，不再用源链接占位。
- 新增回归测试 `tests/test_happy_capy_regressions.py`：长剧集数过滤、真推荐标记、token 注入不冲掉 category/page 参数（分类 422 上游 v2.12 已修）、nfo 简介写入与刷新。
- README 镜像地址改为本 fork 的 GHCR 地址，版本号更新为 v2.13。

## v2.12（2026-12-29，上游）

- 修复 httpx 0.28+ 客户端级 `params` 吞掉 URL 自带 query 参数导致分类/搜索 422。
- 报错信息脱敏 token。
- 后台搜索让路与 PC 硬编节点接入。

## v2.02（2026-12-29，上游）

- 兼容带 token 的 HappyCapy 单组件地址。
- 修复小数音量衰减与快捷键标签。
