"""`parse` ステージング・最終化および `cli` の結合テスト。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wiki_pipeline.cli import build_parser, main
from wiki_pipeline.parse import finalize_parsed_db, stage_table_for_parse
from wiki_pipeline.wikimedia import DumpFileInfo, DumpResolution

REPO_ROOT = Path(__file__).resolve().parent.parent


def _create_sqlite_table(path: Path, ddl: str, insert_sql: str, rows: list[tuple]) -> Path:
    connection = sqlite3.connect(path)
    try:
        connection.execute(ddl)
        connection.executemany(insert_sql, rows)
        connection.commit()
    finally:
        connection.close()
    return path


class TestParseAndCli(unittest.TestCase):
    def test_incremental_stage_and_finalize_parsed_db(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            staging_path = root / "ja-staging.sqlite"

            for table, ddl, insert_sql, rows in (
                (
                    "page",
                    "CREATE TABLE page (page_id INTEGER, page_namespace INTEGER, "
                    "page_title TEXT, page_is_redirect INTEGER, page_len INTEGER)",
                    "INSERT INTO page VALUES (?, ?, ?, ?, ?)",
                    [
                        (1, 0, "Alpha", 0, 100),
                        (2, 0, "Beta", 0, 200),
                        (3, 0, "Alpha_Alias", 1, 30),
                        (4, 0, "Broken_Redirect", 1, 20),
                        (5, 14, "Some_Category", 0, 50),
                    ],
                ),
                (
                    "redirect",
                    "CREATE TABLE redirect (rd_from INTEGER, rd_namespace INTEGER, "
                    "rd_title TEXT, rd_interwiki TEXT)",
                    "INSERT INTO redirect VALUES (?, ?, ?, ?)",
                    [
                        (3, 0, "Alpha", ""),
                        (4, 0, "Missing_Target", ""),
                        (6, 0, "Alpha", "en"),
                        (7, 14, "Alpha", ""),
                    ],
                ),
                (
                    "linktarget",
                    "CREATE TABLE linktarget (lt_id INTEGER, lt_namespace INTEGER, lt_title TEXT)",
                    "INSERT INTO linktarget VALUES (?, ?, ?)",
                    [
                        (10, 0, "Beta"),
                        (11, 0, "Alpha_Alias"),
                        (12, 0, "Broken_Redirect"),
                        (13, 1, "TalkTarget"),
                    ],
                ),
                (
                    "pagelinks",
                    "CREATE TABLE pagelinks (pl_from INTEGER, pl_from_namespace INTEGER, "
                    "pl_target_id INTEGER)",
                    "INSERT INTO pagelinks VALUES (?, ?, ?)",
                    [(1, 0, 10), (2, 0, 11), (1, 0, 12), (5, 14, 10), (1, 0, 13)],
                ),
                (
                    "categorylinks",
                    "CREATE TABLE categorylinks (cl_from INTEGER, cl_to TEXT)",
                    "INSERT INTO categorylinks VALUES (?, ?)",
                    [(1, "Cat")],
                ),
            ):
                table_path = _create_sqlite_table(root / f"{table}.sqlite", ddl, insert_sql, rows)
                stage_table_for_parse(table_path, staging_path, table)
                table_path.unlink()

            parsed_path = root / "ja-parsed.sqlite"
            counts = finalize_parsed_db(staging_path, parsed_path)

            self.assertFalse(staging_path.exists())
            self.assertTrue(parsed_path.is_file())
            self.assertEqual(counts, {"page_redirect": 3, "pagelinks_id": 2})

            connection = sqlite3.connect(parsed_path)
            try:
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                self.assertEqual(tables, {"page_redirect", "pagelinks_id"})
                page_redirect_rows = connection.execute(
                    "SELECT page_id, page_title, page_is_redirect, page_redirect_id "
                    "FROM page_redirect ORDER BY page_id"
                ).fetchall()
                self.assertEqual(
                    page_redirect_rows,
                    [(1, "Alpha", 0, None), (2, "Beta", 0, None), (3, "Alpha_Alias", 1, 1)],
                )
                pagelinks_rows = connection.execute(
                    "SELECT pl_from_id, pl_to_id FROM pagelinks_id ORDER BY pl_from_id, pl_to_id"
                ).fetchall()
                self.assertEqual(pagelinks_rows, [(1, 2), (2, 3)])
            finally:
                connection.close()

    def test_redirect_rd_target_id_schema_variant(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            staging_path = root / "staging.sqlite"
            for table, ddl, insert_sql, rows in (
                (
                    "page",
                    "CREATE TABLE page (page_id INTEGER, page_namespace INTEGER, "
                    "page_title TEXT, page_is_redirect INTEGER)",
                    "INSERT INTO page VALUES (?, ?, ?, ?)",
                    [(1, 0, "Target", 0), (2, 0, "Alias", 1)],
                ),
                (
                    "redirect",
                    "CREATE TABLE redirect (rd_from INTEGER, rd_namespace INTEGER, "
                    "rd_target_id INTEGER)",
                    "INSERT INTO redirect VALUES (?, ?, ?)",
                    [(2, 0, 50)],
                ),
                (
                    "linktarget",
                    "CREATE TABLE linktarget (lt_id INTEGER, lt_namespace INTEGER, lt_title TEXT)",
                    "INSERT INTO linktarget VALUES (?, ?, ?)",
                    [(50, 0, "Target")],
                ),
                (
                    "pagelinks",
                    "CREATE TABLE pagelinks (pl_from INTEGER, pl_from_namespace INTEGER, "
                    "pl_target_id INTEGER)",
                    "INSERT INTO pagelinks VALUES (?, ?, ?)",
                    [],
                ),
            ):
                stage_table_for_parse(
                    _create_sqlite_table(root / f"{table}.sqlite", ddl, insert_sql, rows),
                    staging_path,
                    table,
                )

            parsed_path = root / "parsed.sqlite"
            counts = finalize_parsed_db(staging_path, parsed_path)
            self.assertEqual(counts["page_redirect"], 2)
            connection = sqlite3.connect(parsed_path)
            try:
                row = connection.execute(
                    "SELECT page_redirect_id FROM page_redirect WHERE page_id = 2"
                ).fetchone()
                self.assertEqual(row, (1,))
            finally:
                connection.close()

    def test_cli_plan_outputs_matrix(self) -> None:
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
                patch("wiki_pipeline.cli.list_release_tags", return_value={"fr-20261120"}),
                patch("wiki_pipeline.cli.resolve_latest_dump", side_effect=fake_resolve),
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
            output_values = dict(
                line.split("=", 1)
                for line in github_output.read_text(encoding="utf-8").splitlines()
            )
            self.assertEqual(output_values["has_targets"], "true")
            self.assertEqual(
                json.loads(output_values["matrix"]),
                [{"lang": "ja", "wiki": "jawiki", "date": "20261120"}],
            )

    def test_stage_table_missing_raises_clear_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            raw_path = _create_sqlite_table(
                root / "wrong.sqlite",
                "CREATE TABLE other (id INTEGER)",
                "INSERT INTO other VALUES (?)",
                [(1,)],
            )
            with self.assertRaises(RuntimeError) as raised:
                stage_table_for_parse(raw_path, root / "staging.sqlite", "page")
            self.assertIn("Expected table 'page'", str(raised.exception))
            self.assertIn("other", str(raised.exception))

    def test_cli_plan_force_flag_variants(self) -> None:
        parser = build_parser()
        self.assertFalse(parser.parse_args(["plan"]).force)
        self.assertTrue(parser.parse_args(["plan", "--force"]).force)
        self.assertTrue(parser.parse_args(["plan", "--force", "true"]).force)
        self.assertFalse(parser.parse_args(["plan", "--force", "false"]).force)
        self.assertFalse(parser.parse_args(["plan", "--force", ""]).force)


if __name__ == "__main__":
    unittest.main()
