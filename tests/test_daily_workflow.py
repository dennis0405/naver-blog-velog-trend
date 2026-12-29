from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.common.storage import write_jsonl
from src.collectors.fetch_blog_bodies import main as fetch_bodies


ROOT = Path(__file__).resolve().parents[1]


class DailyWorkflowContractTests(unittest.TestCase):
    def test_dry_run_has_no_git_write_step(self) -> None:
        workflow = (ROOT / ".github/workflows/daily_collect.yml").read_text(encoding="utf-8")
        self.assertIn("dry_run:", workflow)
        self.assertIn("--allow-challenge", workflow)
        commit = workflow.split("- name: Commit raw data", 1)[1]
        self.assertIn("!inputs.dry_run", commit.split("run: |", 1)[0])
        self.assertNotIn("git push", workflow.split("- name: Commit raw data", 1)[0])

    def test_challenge_with_no_usable_naver_bodies_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            day = Path(tmp) / "2026-12-29"
            day.mkdir()
            (day / "velog_blocked.json").write_text("{}")
            write_jsonl(day / "naver_search.jsonl", [{"body_fetch_eligible": False}])
            with patch("sys.argv", ["fetch", "--raw-dir", tmp, "--date", day.name]):
                with self.assertRaisesRegex(SystemExit, "Naver"):
                    fetch_bodies()

    def test_velog_collection_runs_before_shared_body_fetch(self) -> None:
        workflow = (ROOT / ".github/workflows/daily_collect.yml").read_text(encoding="utf-8")

        velog = "python3 -m src.collectors.collect_velog_posts"
        body_fetch = "python3 -m src.collectors.fetch_blog_bodies"
        self.assertIn(velog, workflow)
        self.assertLess(workflow.index(velog), workflow.index(body_fetch))

    def test_readme_documents_required_repository_secrets(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")

        self.assertIn("Repository secrets", readme)
        self.assertIn("NAVER_API_PROVIDER", readme)
        self.assertIn("NAVER_CLIENT_ID", readme)
        self.assertIn("NAVER_CLIENT_SECRET", readme)
        self.assertIn("Velog 공개 페이지 수집에는 secret이 필요하지 않다", readme)


if __name__ == "__main__":
    unittest.main()
