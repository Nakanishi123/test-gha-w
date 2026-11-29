"""`wiki_pipeline.runner` および `wiki_pipeline.report` のユニットテスト。"""

from __future__ import annotations

import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wiki_pipeline.config import DefaultsConfig, LanguageConfig, PipelineConfig
from wiki_pipeline.github_release import _run_gh, list_release_tags, require_tool_binaries
from wiki_pipeline.mysql_exporter import MysqlConversionResult
from wiki_pipeline.report import TableComparisonRow, _format_bytes, format_release_notes
from wiki_pipeline.runner import run_language_pipeline
from wiki_pipeline.rust_converter import RustConversionResult
from wiki_pipeline.wikimedia import DumpFileInfo, DumpResolution


def _write_fake_table_sqlite(sqlite_path: Path, table: str) -> None:
    connection = sqlite3.connect(sqlite_path)
    try:
        if table == "page":
            connection.execute(
                "CREATE TABLE page (page_id INTEGER, page_namespace INTEGER, "
                "page_title TEXT, page_is_redirect INTEGER)"
            )
            connection.execute("INSERT INTO page VALUES (1, 0, 'Alpha', 0)")
        elif table == "redirect":
            connection.execute(
                "CREATE TABLE redirect (rd_from INTEGER, rd_namespace INTEGER, rd_title TEXT)"
            )
        elif table == "linktarget":
            connection.execute(
                "CREATE TABLE linktarget (lt_id INTEGER, lt_namespace INTEGER, lt_title TEXT)"
            )
        elif table == "pagelinks":
            connection.execute(
                "CREATE TABLE pagelinks (pl_from INTEGER, pl_from_namespace INTEGER, "
                "pl_target_id INTEGER)"
            )
        else:
            connection.execute(f"CREATE TABLE {table} (id INTEGER)")
        connection.commit()
    finally:
        connection.close()


class TestRunnerAndReport(unittest.TestCase):
    def test_format_release_notes_includes_speedup_and_assets(self) -> None:
        resolution = DumpResolution(
            wiki="jawiki",
            date="20261120",
            files={
                "page": DumpFileInfo(
                    table="page",
                    filename="jawiki-20261120-page.sql.gz",
                    url="https://dumps.wikimedia.org/jawiki/20261120/jawiki-20261120-page.sql.gz",
                    sha1="abc123",
                )
            },
        )
        notes = format_release_notes(
            lang="ja",
            resolution=resolution,
            table_rows=[
                TableComparisonRow(
                    table="page",
                    sha1="abc123",
                    rust_result=RustConversionResult(table="page", rows=100, total_seconds=0.5),
                    mysql_result=MysqlConversionResult(
                        table="page",
                        rows=100,
                        import_seconds=1.2,
                        export_seconds=0.8,
                        total_seconds=2.0,
                        backend="tsv2sqlite",
                    ),
                )
            ],
            parse_counts={"page_redirect": 90, "pagelinks_id": 500},
            parse_seconds=0.3,
            sql2bin_seconds=0.2,
            title_list_seconds=0.1,
            uploaded_assets=[("ja-page.sqlite.zst", 2048)],
        )
        self.assertTrue(notes.startswith("## Wikipedia `ja` (20261120)\n"))
        self.assertIn("4.00x", notes)
        self.assertIn("| `page` | 100 | 100 | YES |", notes)
        self.assertIn("`ja-page.sqlite.zst`", notes)

    def test_fragile_rust_failure_does_not_abort_canonical_mysql_publish(self) -> None:
        tables = ["page", "redirect", "pagelinks", "linktarget"]
        config = PipelineConfig(
            defaults=DefaultsConfig(
                repo="owner/repo",
                tools_tag="tools-latest",
                tables=tables,
            ),
            languages={"ja": LanguageConfig(lang="ja", wiki="jawiki", enabled=True)},
        )
        resolution = DumpResolution(
            wiki="jawiki",
            date="20261120",
            files={
                table: DumpFileInfo(
                    table=table,
                    filename=f"jawiki-20261120-{table}.sql.gz",
                    url=f"https://dumps.wikimedia.org/jawiki/20261120/jawiki-20261120-{table}.sql.gz",
                    sha1="abc123",
                )
                for table in tables
            },
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            tools_dir = root / "tools"
            tools_dir.mkdir()
            for binary_name in ("dump2sqlite", "sql2bin", "title_list"):
                (tools_dir / binary_name).write_text("#!/bin/sh\n", encoding="utf-8")
            self.assertNotIn("tsv2sqlite", require_tool_binaries(tools_dir))
            (tools_dir / "tsv2sqlite").write_text("#!/bin/sh\n", encoding="utf-8")
            self.assertIn("tsv2sqlite", require_tool_binaries(tools_dir))

            def fake_download(
                urls: object, destination: Path, expected_sha1: str | None = None
            ) -> Path:
                destination.write_bytes(b"fake-gz")
                return destination

            def fake_mysql_convert(
                sql_gz_path: Path, sqlite_path: Path, table: str, **kwargs: object
            ) -> MysqlConversionResult:
                _write_fake_table_sqlite(sqlite_path, table)
                return MysqlConversionResult(
                    table=table,
                    rows=1,
                    import_seconds=0.1,
                    export_seconds=0.1,
                    total_seconds=0.2,
                    backend="tsv2sqlite",
                )

            def fake_run_timed(*command: str) -> float:
                command_list = list(command)
                if "--output" in command_list:
                    output_index = command_list.index("--output") + 1
                    Path(command_list[output_index]).write_bytes(b"WGVC0001")
                if "--output-folder" in command_list:
                    folder_index = command_list.index("--output-folder") + 1
                    (Path(command_list[folder_index]) / "0.json").write_text("[]", encoding="utf-8")
                return 0.05

            published_titles: list[str] = []
            published_notes: list[str] = []

            def fake_publish(repo: str, tag: str, title: str, notes: str) -> None:
                published_titles.append(title)
                published_notes.append(notes)

            with (
                patch("wiki_pipeline.runner.resolve_latest_dump", return_value=resolution),
                patch("wiki_pipeline.runner.download_with_fallback", side_effect=fake_download),
                patch(
                    "wiki_pipeline.runner.convert_sql_gz_via_dump2sqlite",
                    side_effect=RuntimeError("syntax error"),
                ),
                patch(
                    "wiki_pipeline.runner.convert_sql_gz_via_mysql",
                    side_effect=fake_mysql_convert,
                ),
                patch("wiki_pipeline.runner._run_timed_command", side_effect=fake_run_timed),
                patch("wiki_pipeline.runner.ensure_draft_release"),
                patch("wiki_pipeline.runner.upload_assets"),
                patch("wiki_pipeline.runner.publish_release", side_effect=fake_publish),
            ):
                return_code = run_language_pipeline(
                    config,
                    lang="ja",
                    date="20261120",
                    tools_dir=tools_dir,
                    work_dir=root / "work",
                )

            self.assertEqual(return_code, 0)
            self.assertEqual(published_titles, ["ja-20261120"])
            self.assertEqual(len(published_notes), 1)
            self.assertIn("ERROR (`syntax error`)", published_notes[0])
            self.assertIn("`ja-parsed.sqlite.zst`", published_notes[0])

    def test_list_release_tags_paginates_and_format_bytes_boundaries(self) -> None:
        self.assertEqual(_format_bytes(512), "512 B")
        self.assertEqual(_format_bytes(2048), "2.00 KiB")
        self.assertEqual(_format_bytes(1024**3), "1.00 GiB")

        fake_result = subprocess.CompletedProcess(
            args=["gh"],
            returncode=0,
            stdout="en-20261120\nja-20261120\n\nfr-20261120\n",
            stderr="",
        )
        with patch(
            "wiki_pipeline.github_release.subprocess.run", return_value=fake_result
        ) as mocked:
            tags = list_release_tags("owner/repo")
        self.assertEqual(tags, {"en-20261120", "ja-20261120", "fr-20261120"})
        invoked_command = mocked.call_args.args[0]
        self.assertEqual(
            invoked_command[:4],
            ["gh", "api", "--paginate", "repos/owner/repo/releases?per_page=100"],
        )

        failed_result = subprocess.CompletedProcess(
            args=["gh"], returncode=1, stdout="", stderr="boom"
        )
        with (
            patch("wiki_pipeline.github_release.subprocess.run", return_value=failed_result),
            self.assertRaises(RuntimeError) as raised,
        ):
            _run_gh(
                ["api", "rate_limit"],
                retries=1,
                base_delay=0.0,
                sleep_function=lambda _: None,
            )
        self.assertIsNotNone(raised.exception.__cause__)


if __name__ == "__main__":
    unittest.main()
