"""`convert-table` および `finalize-lang` の結合テスト。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wiki_pipeline.cli import main
from wiki_pipeline.mysql_exporter import MysqlConversionResult
from wiki_pipeline.rust_converter import RustConversionResult
from wiki_pipeline.wikimedia import DumpFileInfo, DumpResolution

REPO_ROOT = Path(__file__).resolve().parent.parent
TEST_TABLES = ["page", "redirect", "pagelinks", "linktarget", "categorylinks"]


def _write_raw_table_sqlite(path: Path, table: str) -> None:
    connection = sqlite3.connect(path)
    try:
        if table == "page":
            connection.execute(
                "CREATE TABLE page (page_id INTEGER, page_namespace INTEGER, "
                "page_title TEXT, page_is_redirect INTEGER)"
            )
            connection.executemany(
                "INSERT INTO page VALUES (?, ?, ?, ?)",
                [(1, 0, "Alpha", 0), (2, 0, "Beta", 0), (3, 14, "SkipCat", 0)],
            )
        elif table == "redirect":
            connection.execute(
                "CREATE TABLE redirect (rd_from INTEGER, rd_namespace INTEGER, "
                "rd_title TEXT, rd_interwiki TEXT)"
            )
        elif table == "linktarget":
            connection.execute(
                "CREATE TABLE linktarget (lt_id INTEGER, lt_namespace INTEGER, lt_title TEXT)"
            )
            connection.execute("INSERT INTO linktarget VALUES (10, 0, 'Beta')")
        elif table == "pagelinks":
            connection.execute(
                "CREATE TABLE pagelinks (pl_from INTEGER, pl_from_namespace INTEGER, "
                "pl_target_id INTEGER)"
            )
            connection.execute("INSERT INTO pagelinks VALUES (1, 0, 10)")
        else:
            connection.execute(f"CREATE TABLE {table} (cl_from INTEGER, cl_to TEXT)")
            connection.execute(f"INSERT INTO {table} VALUES (1, 'Cat')")
        connection.commit()
    finally:
        connection.close()


class TestStagePipeline(unittest.TestCase):
    def test_convert_table_and_finalize_lang_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            tools_dir = root / "tools"
            work_dir = root / "work"
            artifacts_dir = root / "artifacts"
            tools_dir.mkdir()
            for binary_name in ("dump2sqlite", "tsv2sqlite", "sql2bin", "title_list"):
                (tools_dir / binary_name).write_text("#!/bin/sh\n", encoding="utf-8")

            resolution = DumpResolution(
                wiki="jawiki",
                date="20261120",
                files={
                    table: DumpFileInfo(
                        table=table,
                        filename=f"jawiki-20261120-{table}.sql.gz",
                        url=f"https://dumps.wikimedia.org/jawiki/20261120/jawiki-20261120-{table}.sql.gz",
                        mirror_url=(
                            f"https://dumps.wikimedia.your.org/jawiki/20261120/"
                            f"jawiki-20261120-{table}.sql.gz"
                        ),
                        sha1=f"sha1-{table}",
                    )
                    for table in TEST_TABLES
                },
            )

            def fake_download(
                urls: object, destination: Path, expected_sha1: str | None = None
            ) -> Path:
                destination.write_bytes(b"fake-gz")
                return destination

            def fake_mysql_convert(
                sql_gz_path: Path, sqlite_path: Path, table: str, **kwargs: object
            ) -> MysqlConversionResult:
                _write_raw_table_sqlite(sqlite_path, table)
                return MysqlConversionResult(
                    table=table,
                    rows=2,
                    import_seconds=0.3,
                    export_seconds=0.2,
                    total_seconds=0.5,
                    backend="tsv2sqlite",
                )

            def fake_rust_convert(
                binary: Path, sql_gz_path: Path, sqlite_path: Path, table: str
            ) -> RustConversionResult:
                if table == "pagelinks":
                    raise RuntimeError("parse error")
                _write_raw_table_sqlite(sqlite_path, table)
                return RustConversionResult(table=table, rows=2, total_seconds=0.1)

            def fake_timed_command(*command: str) -> float:
                command_list = list(command)
                if "--output" in command_list:
                    Path(command_list[command_list.index("--output") + 1]).write_bytes(b"WGVC0001")
                if "--output-folder" in command_list:
                    folder = Path(command_list[command_list.index("--output-folder") + 1])
                    (folder / "0.json").write_text("[]", encoding="utf-8")
                return 0.05

            uploaded_batches: list[list[str]] = []
            published: list[tuple[str, str, str]] = []

            def fake_upload(repo: str, tag: str, files: list[Path]) -> None:
                uploaded_batches.append([file_path.name for file_path in files])

            def fake_publish(repo: str, tag: str, title: str, notes: str) -> None:
                published.append((tag, title, notes))

            with (
                patch("wiki_pipeline.stage_convert.resolve_latest_dump", return_value=resolution),
                patch(
                    "wiki_pipeline.stage_convert.download_with_fallback",
                    side_effect=fake_download,
                ),
                patch(
                    "wiki_pipeline.stage_convert.convert_sql_gz_via_mysql",
                    side_effect=fake_mysql_convert,
                ),
                patch(
                    "wiki_pipeline.stage_convert.convert_sql_gz_via_dump2sqlite",
                    side_effect=fake_rust_convert,
                ),
                patch("wiki_pipeline.stage_common.upload_assets", side_effect=fake_upload),
                patch("wiki_pipeline.stage_finalize.resolve_latest_dump", return_value=resolution),
                patch("wiki_pipeline.stage_finalize.publish_release", side_effect=fake_publish),
                patch(
                    "wiki_pipeline.stage_common.run_timed_command",
                    side_effect=fake_timed_command,
                ),
            ):
                for table in TEST_TABLES:
                    for engine in ("mysql", "rust"):
                        code = main(
                            [
                                "convert-table",
                                "--config",
                                str(REPO_ROOT / "languages.toml"),
                                "--lang",
                                "ja",
                                "--date",
                                "20261120",
                                "--table",
                                table,
                                "--engine",
                                engine,
                                "--tools-dir",
                                str(tools_dir),
                                "--work-dir",
                                str(work_dir),
                                "--artifacts-dir",
                                str(artifacts_dir),
                            ]
                        )
                        self.assertEqual(code, 0)

                self.assertTrue((artifacts_dir / "ns0-ja-page.sqlite.zst").is_file())
                self.assertFalse((artifacts_dir / "ns0-ja-categorylinks.sqlite.zst").exists())
                rust_fail_metrics = json.loads(
                    (artifacts_dir / "metrics-ja-pagelinks-rust.json").read_text(encoding="utf-8")
                )
                self.assertEqual(rust_fail_metrics["error"], "parse error")
                self.assertEqual(rust_fail_metrics["uploaded_assets"], [])

                finalize_code = main(
                    [
                        "finalize-lang",
                        "--config",
                        str(REPO_ROOT / "languages.toml"),
                        "--lang",
                        "ja",
                        "--date",
                        "20261120",
                        "--tools-dir",
                        str(tools_dir),
                        "--work-dir",
                        str(work_dir),
                        "--artifacts-dir",
                        str(artifacts_dir),
                    ]
                )
                self.assertEqual(finalize_code, 0)

            self.assertEqual(len(published), 1)
            tag, title, notes = published[0]
            self.assertEqual(tag, "ja-20261120")
            self.assertEqual(title, "ja-20261120")
            self.assertTrue(notes.startswith("## Wikipedia `ja` (20261120)\n"))
            self.assertIn("ERROR (`parse error`)", notes)
            self.assertIn("`ja-parsed.sqlite.zst`", notes)
            self.assertIn("`ja-graph.vcs.bin.zst`", notes)
            self.assertIn("`ja-title_list.tar.zst`", notes)
            self.assertIn("`ja-categorylinks.sqlite.zst`", notes)
            self.assertFalse((work_dir / "ja" / "ja-page-ns0.sqlite").exists())

            (artifacts_dir / "metrics-ja-page-mysql.json").unlink()
            with (
                patch("wiki_pipeline.stage_finalize.resolve_latest_dump", return_value=resolution),
                self.assertRaises(RuntimeError),
            ):
                main(
                    [
                        "finalize-lang",
                        "--config",
                        str(REPO_ROOT / "languages.toml"),
                        "--lang",
                        "ja",
                        "--date",
                        "20261120",
                        "--tools-dir",
                        str(tools_dir),
                        "--work-dir",
                        str(work_dir),
                        "--artifacts-dir",
                        str(artifacts_dir),
                        "--dry-run-release",
                    ]
                )


if __name__ == "__main__":
    unittest.main()
