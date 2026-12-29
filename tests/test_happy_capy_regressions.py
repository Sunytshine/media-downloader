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


if __name__ == "__main__":
    unittest.main()
