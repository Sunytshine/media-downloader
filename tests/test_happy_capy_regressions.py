"""Regression tests for Happy Capy episode filtering / token / nfo plot.

Run: python -m pytest tests/test_happy_capy_regressions.py
(or plain unittest: python -m unittest discover -s tests)
"""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.engines.happy_capy import emby_nfo
from app.engines.happy_capy.client import HappyCapyClient
from app.engines.happy_capy.player import _mark_rec_episodes


class MarkRecEpisodesTest(unittest.TestCase):
    def test_long_series_not_filtered_as_recommendations(self) -> None:
        # get_all_episodes() sets title=剧名 on every episode; the rec
        # filter must judge by episode_title or ep2..N get dropped.
        eps = [
            {
                "title": "诡异：刚见面七级诡王就送我手帕",
                "episode_title": f"第{i}集",
            }
            for i in range(1, 122)
        ]
        out = _mark_rec_episodes(eps, "hongguo")
        self.assertEqual(len(out), 121)
        self.assertEqual(len([e for e in out if not e.get("is_rec")]), 121)

    def test_real_recommendations_still_marked(self) -> None:
        eps = [{"title": "当前播放", "episode_title": "当前播放"}] + [
            {"title": f"推荐视频标题{i}号作品", "episode_title": f"推荐视频标题{i}号作品"}
            for i in range(10)
        ]
        out = _mark_rec_episodes(eps, "someprovider")
        self.assertEqual(len([e for e in out if not e.get("is_rec")]), 1)


class TokenInjectionTest(unittest.TestCase):
    def test_token_does_not_clobber_query_params(self) -> None:
        async def run() -> None:
            client = HappyCapyClient(
                "http://192.168.0.200:8788/widgets/hongguo.js?token=SECRET"
            )
            async with client._make_client() as cli:
                req = cli.build_request(
                    "GET",
                    f"{client.base_url}/api/v1/providers/hongguo/browse"
                    "?category=rank-hot&page=2",
                )
                for hook in cli._event_hooks.get("request", []):
                    await hook(req)
                self.assertEqual(req.url.params["category"], "rank-hot")
                self.assertEqual(req.url.params["page"], "2")
                self.assertEqual(req.url.params["token"], "SECRET")

        asyncio.run(run())


class SeriesNfoPlotTest(unittest.TestCase):
    def test_real_plot_written_and_placeholder_refreshed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            show = Path(td) / "剧名"
            season = show / "Season 01"
            season.mkdir(parents=True)
            (season / "E001.mp4").write_bytes(b"x" * 10000)
            with patch.object(
                emby_nfo,
                "load_global_settings",
                return_value={"emby_nfo_enabled": True},
            ):
                emby_nfo.write_hc_series_nfo(show, season, "剧名", "红果短剧", "搜索:x", 1)
                for _ in range(2):
                    emby_nfo.write_hc_series_nfo(
                        show, season, "剧名", "红果短剧", "搜索:x", 1,
                        plot="真简介 & <测试>",
                    )
            txt = (show / "tvshow.nfo").read_text(encoding="utf-8")
            self.assertEqual(txt.count("<plot>真简介 &amp; &lt;测试&gt;</plot>"), 1)
            self.assertEqual(txt.count("<outline>真简介 &amp; &lt;测试&gt;</outline>"), 1)


class RichNfoAndManifestFreeCountTest(unittest.TestCase):
    def test_rich_fields_and_range_counting(self) -> None:
        from app.engines.happy_capy.db import count_local_episodes

        with tempfile.TemporaryDirectory() as td:
            show = Path(td) / "剧名"
            season = show / "Season 01"
            season.mkdir(parents=True)
            for name in ("E001-E007.mp4", "E008.mp4", "E009-E121.mp4"):
                (season / name).write_bytes(b"x" * 10000)
            # 无 .merge_manifest.json 也能数出 121 集
            self.assertEqual(count_local_episodes(str(season)), 121)
            with patch.object(
                emby_nfo, "load_global_settings", return_value={"emby_nfo_enabled": True}
            ):
                emby_nfo.write_hc_series_nfo(
                    show, season, "剧名", "红果短剧", "短剧", 1,
                    plot="简介", unique_id="hongguo:123",
                )
            tv = (show / "tvshow.nfo").read_text(encoding="utf-8")
            for tag in ("<sorttitle>", '<uniqueid type="happycapy"', "<releasedate>",
                        "<tag>短剧</tag>", "<poster>poster.jpg</poster>", "<fanart>"):
                self.assertIn(tag, tv)
            ep = (season / "E001-E007.nfo").read_text(encoding="utf-8")
            for tag in ("<originaltitle>", "<displayepisode>7</displayepisode>",
                        "<plot>简介</plot>", "<thumb>../poster.jpg</thumb>"):
                self.assertIn(tag, ep)
            self.assertIn("<plot>简介</plot>", (season / "season.nfo").read_text(encoding="utf-8"))


class EmbyNamingTest(unittest.TestCase):
    def test_stem_and_parse_new_and_legacy(self) -> None:
        from app.engines.happy_capy.naming import (
            episode_stem, merged_stem, parse_episode_filename,
        )
        self.assertEqual(episode_stem("剧名", 1, 8, 3), "剧名 - S01E008")
        self.assertEqual(merged_stem("剧名", 1, 9, 121, 3), "剧名 - S01E009-E121")
        self.assertEqual(parse_episode_filename("剧名 - S01E009-E121.mp4"), (1, 9, 121))
        self.assertEqual(parse_episode_filename("剧名 - S02E03.mp4"), (2, 3, 3))
        self.assertEqual(parse_episode_filename("E001-E007.mp4"), (0, 1, 7))
        self.assertEqual(parse_episode_filename("E008.mp4"), (0, 8, 8))
        self.assertIsNone(parse_episode_filename("poster.jpg"))


class RetrySourceTest(unittest.TestCase):
    def test_retry_source_copies_merge_settings(self) -> None:
        import importlib

        hc_router = importlib.import_module("app.engines.happy_capy.router")

        old_task = {
            "id": 27,
            "provider_id": "hongguo-manju",
            "provider_title": "红果漫剧",
            "item_id": "old-item",
            "title": "五百元，还你一个神秘葬礼",
            "category_title": "红果漫剧",
            "poster_url": "http://example.invalid/p.jpg",
            "episode_index": 1,
            "merge_enabled": 1,
            "merge_minutes": 60,
            "merge_mode": "season",
            "merge_value": 500,
            "max_episodes": 0,
            "max_file_mb": 0,
        }
        captured = {}

        def fake_enqueue(payload):
            captured.update(payload)
            return 99, "enqueued"

        req = hc_router.RetrySourceRequest(
            provider_id="duanju-direct",
            item_id="new-item",
            provider_title="短剧直达",
            title="五百元，还你一个神秘葬礼",
        )
        with patch.object(hc_router, "get_task", return_value=old_task), patch.object(
            hc_router, "enqueue_task", side_effect=fake_enqueue
        ):
            out = asyncio.run(hc_router.retry_task_with_source(27, req))
        self.assertEqual(out, {"ok": True, "task_id": 99, "reason": "enqueued"})
        self.assertEqual(captured["provider_id"], "duanju-direct")
        self.assertEqual(captured["item_id"], "new-item")
        self.assertEqual(captured["merge_mode"], "season")
        self.assertTrue(captured["merge_enabled"])
        self.assertTrue(captured["force"])

    def test_task_sources_includes_poster_and_description(self) -> None:
        import importlib
        hc_router = importlib.import_module("app.engines.happy_capy.router")

        hc_router._SOURCES_CACHE.clear()
        old_task = {
            "id": 25,
            "provider_id": "hongguo",
            "provider_title": "红果短剧",
            "item_id": "orig-1",
            "title": "以前我是骗子，但现在叫我厨神",
        }
        providers = [
            {"id": "hongguo", "title": "红果短剧"},
            {"id": "douyin-duanju", "title": "抖音短剧"},
        ]

        async def fake_search_one(pid, ptitle, q, page=1, timeout=12.0, proxy_url=None):
            if pid == "douyin-duanju":
                return {
                    "items": [
                        {
                            "item_id": "dy-1",
                            "title": "以前我是骗子，但现在叫我厨神",
                            "remark": "全79集",
                            "description": "男主靠厨艺逆袭的故事",
                            "poster_url": "https://img.example.com/cover.jpg",
                            "category_title": "搜索",
                        }
                    ]
                }
            return {"items": []}

        with patch.object(hc_router, "get_task", return_value=old_task), patch.object(
            hc_router, "load_providers", return_value=providers
        ), patch.object(
            hc_router, "load_settings", return_value={"widgets_url": "http://192.168.0.200:8788/widgets.json", "proxy_url": ""}
        ), patch.object(
            hc_router, "get_provider_proxy", return_value=False
        ), patch.object(
            hc_router.HappyCapyClient, "search_one", side_effect=fake_search_one
        ):
            res = asyncio.run(hc_router.task_sources(25, refresh=True))

        self.assertEqual(len(res["candidates"]), 1)
        cand = res["candidates"][0]
        self.assertEqual(cand["provider_title"], "抖音短剧")
        self.assertEqual(cand["title"], "以前我是骗子，但现在叫我厨神")
        self.assertEqual(cand["poster_url"], "https://img.example.com/cover.jpg")
        self.assertEqual(cand["description"], "男主靠厨艺逆袭的故事")
        self.assertEqual(cand["remark"], "全79集")


class FolderTemplateAndDeleteMediaTest(unittest.TestCase):
    def test_show_season_template_removes_provider_layer(self) -> None:
        from app.engines.happy_capy import downloader as dl

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with patch.object(dl, "DOWNLOAD_DIR", root):
                self.assertEqual(dl.normalize_folder_template("flat"), "show_season")
                self.assertEqual(dl.normalize_folder_template("show_season"), "show_season")
                self.assertEqual(dl.normalize_folder_template("provider_category"), "provider")
                self.assertEqual(dl.normalize_folder_template("provider"), "provider")
                self.assertEqual(dl.build_series_root("红果短剧", "show_season"), root)
                self.assertEqual(dl.build_series_root("红果短剧", "flat"), root)
                self.assertEqual(dl.build_output_dir("红果短剧", "搜索:厨神", "provider_category"), root / "红果短剧")
                self.assertEqual(dl.build_output_dir("红果短剧", "热门", "show_season"), root)
                self.assertEqual(dl.build_series_root("红果短剧", "provider"), root / "红果短剧")
                self.assertEqual(dl.build_series_root("红果短剧", "provider_category"), root / "红果短剧")

    def test_delete_task_media_cleans_season_and_empty_show_dir(self) -> None:
        from app.engines.happy_capy.downloader import delete_task_media

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Single season under show_season layout: <root>/<剧名>/Season 01
            show = root / "龙赴旧都"
            s1 = show / "Season 01"
            s1.mkdir(parents=True)
            (s1 / "龙赴旧都 - S01E01.mp4").write_bytes(b"video")
            (show / "tvshow.nfo").write_text("<tvshow/>", encoding="utf-8")
            (show / "poster.jpg").write_bytes(b"img")

            res = delete_task_media(str(s1), download_root=root)
            self.assertTrue(res["deleted"])
            self.assertEqual(res["reason"], "ok")
            self.assertFalse(s1.exists())
            self.assertFalse(show.exists())

    def test_delete_task_media_preserves_other_seasons(self) -> None:
        from app.engines.happy_capy.downloader import delete_task_media

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            show = root / "红果短剧" / "全球终考"
            s1 = show / "Season 01"
            s2 = show / "Season 02"
            s1.mkdir(parents=True)
            s2.mkdir(parents=True)
            (s1 / "全球终考 - S01E01.mp4").write_bytes(b"v1")
            (s2 / "全球终考 - S02E01.mp4").write_bytes(b"v2")
            (show / "tvshow.nfo").write_text("<tvshow/>", encoding="utf-8")

            res = delete_task_media(str(s1), download_root=root)
            self.assertTrue(res["deleted"])
            self.assertFalse(s1.exists())
            self.assertTrue(s2.exists())
            self.assertTrue((show / "tvshow.nfo").exists())

    def test_delete_task_media_blocks_unsafe_paths(self) -> None:
        from app.engines.happy_capy.downloader import delete_task_media

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "HappyCapy"
            prov = root / "红果短剧"
            (prov / "剧A" / "Season 01").mkdir(parents=True)
            outside = Path(td) / "outside"
            outside.mkdir()

            self.assertFalse(delete_task_media(str(root), download_root=root)["deleted"])
            self.assertEqual(delete_task_media(str(outside), download_root=root)["reason"], "outside_root")
            self.assertEqual(delete_task_media(str(prov), download_root=root)["reason"], "protected_provider_root")
            self.assertTrue(prov.exists())

    def test_remove_task_endpoint_with_delete_files(self) -> None:
        import importlib
        hc_router = importlib.import_module("app.engines.happy_capy.router")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s1 = root / "红果短剧" / "测试剧" / "Season 01"
            s1.mkdir(parents=True)
            (s1 / "测试剧 - S01E01.mp4").write_bytes(b"12345")
            fake_task = {
                "id": 77,
                "provider_id": "hongguo",
                "item_id": "item-77",
                "status": "failed",
                "file_path": str(s1),
            }
            deleted_ids = []
            dedup_deleted = []

            with patch.object(hc_router, "get_task", return_value=fake_task), patch.object(
                hc_router, "delete_task", side_effect=lambda tid: deleted_ids.append(tid)
            ), patch.object(
                hc_router, "delete_downloaded_record", side_effect=lambda p, i: dedup_deleted.append((p, i))
            ), patch.object(
                hc_router, "delete_task_media", side_effect=lambda fp: __import__(
                    "app.engines.happy_capy.downloader", fromlist=["delete_task_media"]
                ).delete_task_media(fp, download_root=root)
            ):
                res = asyncio.run(hc_router.remove_task(77, delete_files=True))

            self.assertTrue(res["ok"])
            self.assertTrue(res["deleted_files"])
            self.assertEqual(deleted_ids, [77])
            self.assertEqual(dedup_deleted, [("hongguo", "item-77")])
            self.assertFalse(s1.exists())
            self.assertFalse(s1.parent.exists())


if __name__ == "__main__":
    unittest.main()
