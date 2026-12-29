from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.clients.body_fetcher import BodyFetchResult
from src.clients.velog_rss import VelogRssFetcher
from src.collectors.fetch_blog_bodies import main as fetch_bodies
from src.common.report import write_daily_collection_report
from src.common.storage import read_jsonl, write_jsonl


def _feed(*items: tuple[str, str]) -> bytes:
    entries = "".join(
        f"<item><link>{link}</link><description><![CDATA[{text}]]></description></item>"
        for link, text in items
    )
    return f"<rss><channel>{entries}</channel></rss>".encode()


POST = "https://velog.io/@writer/%EA%B8%80"
OTHER = "https://velog.io/@writer/other"


class VelogRssTests(unittest.TestCase):
    def test_matches_only_exact_public_url_and_reuses_author_feed(self) -> None:
        feed = _feed(
            (OTHER, "<p>다른 글</p>"),
            ("https://other.example/@writer/글", "외부"),
            ("https://velog.io/@else/글", "다른 작성자"),
            (
                "https://velog.io/@writer/글/?ref=rss",
                "<p>첫\x08 문단</p><script>no</script><p>둘째</p>",
            ),
        )
        with patch(
            "src.clients.velog_client.urlopen", return_value=io.BytesIO(feed)
        ) as get:
            fetcher = VelogRssFetcher()
            result = fetcher.fetch_text(POST)
            self.assertEqual(result.status, "ok")
            self.assertEqual(result.requested_url, POST)
            self.assertEqual(result.fetched_url, "https://v3.velog.io/rss/@writer")
            self.assertEqual(result.body_text, "첫 문단\n둘째")
            self.assertEqual(fetcher.fetch_text(OTHER).body_text, "다른 글")
            self.assertEqual(get.call_count, 1)
            self.assertEqual(
                get.call_args.args[0].full_url, "https://v3.velog.io/rss/@writer"
            )

    def test_misses_empty_duplicates_and_bad_xml_are_explicit_errors(self) -> None:
        for raw in (
            _feed((OTHER, "related")),
            _feed((POST, "")),
            _feed((POST, "one"), (POST, "two")),
            b"<html>invalid</html>",
            b"<rss><channel>",
            b'<!DOCTYPE rss [<!ENTITY title "article">]><rss><channel/></rss>',
        ):
            with (
                self.subTest(raw=raw[:25]),
                patch("src.clients.velog_client.urlopen", return_value=io.BytesIO(raw)),
            ):
                result = VelogRssFetcher().fetch_text(POST)
                self.assertEqual(result.status, "error")
                self.assertTrue(result.error)
                self.assertEqual(result.body_text, "")

    def test_invalid_candidate_never_triggers_network(self) -> None:
        with patch("src.clients.velog_client.urlopen") as get:
            for url in (
                "https://evil.example/@writer/post",
                "https://velog.io/@a%2Fb/x",
                "bad",
            ):
                self.assertEqual(VelogRssFetcher().fetch_text(url).status, "error")
            get.assert_not_called()

    def test_mixed_sources_and_daily_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            day = Path(tmp) / "2026-12-29"
            day.mkdir()
            naver_url = "https://blog.naver.com/writer/1"
            write_jsonl(
                day / "naver_search.jsonl",
                [
                    {
                        "canonical_url": naver_url,
                        "body_fetch_eligible": True,
                        "search_layer": "target",
                    }
                ],
            )
            write_jsonl(
                day / "velog_posts.jsonl",
                [
                    {
                        "source": "velog",
                        "canonical_url": url,
                        "search_layer": "velog",
                        "body_fetch_eligible": True,
                        "tabs": tabs,
                    }
                    for url, tabs in [
                        (POST, ["curated", "trending_week"]),
                        (OTHER, ["curated"]),
                    ]
                ],
            )
            with (
                patch("sys.argv", ["fetch", "--raw-dir", tmp, "--date", day.name]),
                patch(
                    "src.clients.velog_client.urlopen",
                    return_value=io.BytesIO(_feed((POST, "본문"))),
                ),
                patch(
                    "src.clients.body_fetcher.PublicBodyFetcher.fetch_text",
                    return_value=BodyFetchResult(naver_url, naver_url, "ok", "네이버"),
                ) as html,
            ):
                fetch_bodies()
            html.assert_called_once_with(naver_url)
            rows = list(read_jsonl(day / "blog_bodies.jsonl"))
            self.assertEqual([r["status"] for r in rows], ["ok", "ok", "error"])
            self.assertEqual(rows[1]["fetch_source"], "velog_author_rss")
            self.assertTrue(rows[2]["error"])
            report = write_daily_collection_report(
                date_value=day.name, raw_dir=tmp, report_dir=tmp, derived_dir=tmp
            ).read_text()
            self.assertIn("- velog_trending_week: 1", report)
            self.assertIn("- velog_curated: 2", report)
            self.assertIn("- velog_bodies_ok: 1/2", report)
            self.assertIn("- velog_status: partial", report)
            self.assertIn("- velog_reference_targets: 0", report)

    def test_missing_item_uses_next_same_tab_post_and_keeps_failed_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            day = Path(tmp) / "2026-12-29"
            day.mkdir()
            candidates = [
                {
                    "source": "velog",
                    "id": f"{tab}-{rank}",
                    "canonical_url": f"https://velog.io/@writer/{tab}-{rank}",
                    "rank": rank,
                    "search_layer": "velog",
                    "body_fetch_eligible": True,
                    "tabs": [tab],
                    "tab_ranks": {tab: rank},
                }
                for tab in ("trending_week", "curated")
                for rank in range(1, 13)
            ]
            write_jsonl(day / "velog_posts.jsonl", candidates)
            feed = _feed(
                *[
                    (p["canonical_url"], p["id"])
                    for p in candidates
                    if p["id"] != "curated-8"
                ]
            )
            with (
                patch("sys.argv", ["fetch", "--raw-dir", tmp, "--date", day.name]),
                patch(
                    "src.clients.velog_client.urlopen", return_value=io.BytesIO(feed)
                ) as get,
            ):
                fetch_bodies()
            get.assert_called_once()
            rows = list(read_jsonl(day / "blog_bodies.jsonl"))
            self.assertEqual(sum(r["status"] == "ok" for r in rows), 20)
            self.assertEqual(len(rows), 21)
            self.assertEqual(rows[-1]["candidate_id"], "curated-11")
            self.assertEqual(rows[-1]["rank"], 11)
            self.assertEqual(rows[-1]["replacement_for"], "curated-8")
            missing = next(r for r in rows if r["candidate_id"] == "curated-8")
            self.assertEqual(missing["status"], "error")
            self.assertEqual(missing["body_text"], "")
            report = write_daily_collection_report(
                date_value=day.name, raw_dir=tmp, report_dir=tmp, derived_dir=tmp
            ).read_text()
            self.assertIn("- velog_bodies_ok: 20/21", report)
            self.assertIn("- velog_body_replacements: 1", report)
            self.assertIn("- velog_status: collected (with RSS replacements)", report)

    def test_total_rss_failure_does_not_overwrite_previous_bodies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            day = Path(tmp) / "2026-12-29"
            day.mkdir()
            existing = day / "blog_bodies.jsonl"
            existing.write_text('{"source":"velog"}\n')
            write_jsonl(
                day / "velog_posts.jsonl",
                [
                    {
                        "source": "velog",
                        "canonical_url": POST,
                        "search_layer": "velog",
                        "body_fetch_eligible": True,
                    }
                ],
            )
            with (
                patch("sys.argv", ["fetch", "--raw-dir", tmp, "--date", day.name]),
                patch(
                    "src.clients.velog_client.urlopen", return_value=io.BytesIO(_feed())
                ),
                self.assertRaisesRegex(SystemExit, "Velog"),
            ):
                fetch_bodies()
            self.assertEqual(existing.read_text(), '{"source":"velog"}\n')

    def test_backfill_is_bounded_and_does_not_expand_on_feed_errors(self) -> None:
        for xml, attempts in [(_feed(), 2), (b"invalid", 1)]:
            with self.subTest(xml=xml), tempfile.TemporaryDirectory() as tmp:
                day = Path(tmp) / "2026-12-29"
                day.mkdir()
                config = day / "test.yaml"
                config.write_text(
                    "collection:\n  max_velog_body_fetch: 1\n  body_fetch_layers:\n    - velog\n"
                )
                write_jsonl(
                    day / "velog_posts.jsonl",
                    [
                        {
                            "id": str(i),
                            "source": "velog",
                            "search_layer": "velog",
                            "canonical_url": f"https://velog.io/@writer{i}/post",
                            "rank": i,
                            "tab_ranks": {"curated": i},
                            "body_fetch_eligible": True,
                        }
                        for i in range(1, 4)
                    ],
                )
                with (
                    patch(
                        "sys.argv",
                        [
                            "fetch",
                            "--raw-dir",
                            tmp,
                            "--date",
                            day.name,
                            "--config",
                            str(config),
                        ],
                    ),
                    patch(
                        "src.clients.velog_client.urlopen",
                        side_effect=[io.BytesIO(xml) for _ in range(attempts)],
                    ) as get,
                    self.assertRaisesRegex(SystemExit, "Velog"),
                ):
                    fetch_bodies()
                self.assertEqual(get.call_count, attempts)
