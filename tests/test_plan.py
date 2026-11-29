"""`wiki-pipeline plan` サブコマンドのテスト。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wiki_pipeline.cli import build_parser, main
from wiki_pipeline.wikimedia import DumpFileInfo, DumpResolution

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestPlanCli(unittest.TestCase):
    def test_cli_plan_outputs_matrices_and_ensures_draft_release(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            github_output = Path(temp_dir) / "github_output.txt"

            def fake_resolve(
                wiki: str, tables: list[str], date: str | None = None
            ) -> DumpResolution:
                return DumpResolution(
                    wiki=wiki,
                    date="20261120",
                    files={
                        table: DumpFileInfo(
                            table=table,
                            filename=f"{wiki}-20261120-{table}.sql.gz",
                            url=f"https://dumps.wikimedia.org/{wiki}/20261120/{wiki}-20261120-{table}.sql.gz",
                            sha1="abc123",
                        )
                        for table in tables
                    },
                )

            with (
                patch("wiki_pipeline.stage_plan.list_release_tags", return_value={"fr-20261120"}),
                patch("wiki_pipeline.stage_plan.resolve_latest_dump", side_effect=fake_resolve),
                patch("wiki_pipeline.stage_plan.ensure_draft_release") as mocked_ensure_draft,
            ):
                return_code = main(
                    [
                        "plan",
                        "--config",
                        str(REPO_ROOT / "languages.toml"),
                        "--langs",
                        "ja,fr",
                        "--github-output",
                        str(github_output),
                    ]
                )
            self.assertEqual(return_code, 0)
            mocked_ensure_draft.assert_called_once_with(
                "Nakanishi123/test-gha-w",
                "ja-20261120",
                "ja-20261120",
                "In progress: building ja dump 20261120",
            )
            output_values = dict(
                line.split("=", 1)
                for line in github_output.read_text(encoding="utf-8").splitlines()
            )
            self.assertEqual(output_values["has_targets"], "true")
            expected_lang_matrix = [{"lang": "ja", "wiki": "jawiki", "date": "20261120"}]
            self.assertEqual(json.loads(output_values["lang_matrix"]), expected_lang_matrix)
            self.assertEqual(json.loads(output_values["matrix"]), expected_lang_matrix)
            convert_matrix = json.loads(output_values["convert_matrix"])
            self.assertEqual(len(convert_matrix), 10)
            self.assertEqual(
                convert_matrix[0],
                {
                    "lang": "ja",
                    "wiki": "jawiki",
                    "date": "20261120",
                    "table": "page",
                    "engine": "mysql",
                },
            )
            self.assertEqual(
                convert_matrix[1],
                {
                    "lang": "ja",
                    "wiki": "jawiki",
                    "date": "20261120",
                    "table": "page",
                    "engine": "rust",
                },
            )

            with (
                patch("wiki_pipeline.stage_plan.list_release_tags", return_value=set()),
                patch("wiki_pipeline.stage_plan.resolve_latest_dump", side_effect=fake_resolve),
                patch("wiki_pipeline.stage_plan.ensure_draft_release") as mocked_dry_draft,
            ):
                dry_code = main(
                    [
                        "plan",
                        "--config",
                        str(REPO_ROOT / "languages.toml"),
                        "--langs",
                        "ja",
                        "--dry-run-release",
                    ]
                )
            self.assertEqual(dry_code, 0)
            mocked_dry_draft.assert_not_called()

    def test_cli_plan_force_flag_variants(self) -> None:
        parser = build_parser()
        self.assertFalse(parser.parse_args(["plan"]).force)
        self.assertTrue(parser.parse_args(["plan", "--force"]).force)
        self.assertTrue(parser.parse_args(["plan", "--force", "true"]).force)
        self.assertFalse(parser.parse_args(["plan", "--force", "false"]).force)
        self.assertFalse(parser.parse_args(["plan", "--force", ""]).force)


if __name__ == "__main__":
    unittest.main()
