"""`mysql_ddl`, `mysql_exporter`, `rust_converter` のユニットテスト。"""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from wiki_pipeline.mysql_ddl import (
    IndexDefinition,
    create_sqlite_indexes,
    map_mysql_type_to_sqlite,
    rewrite_sql_dump_stream,
)
from wiki_pipeline.mysql_exporter import decode_utf8_or_bytes
from wiki_pipeline.mysql_importer import ColumnSchema
from wiki_pipeline.mysql_tsv import build_tsv_export_plan, export_via_rust_tsv2sqlite
from wiki_pipeline.progress import log_progress, log_transfer_progress
from wiki_pipeline.rust_converter import parse_dump2sqlite_output

SAMPLE_CATEGORYLINKS_SQL = """\
DROP TABLE IF EXISTS `categorylinks`;
CREATE TABLE `categorylinks` (
  `cl_from` int unsigned NOT NULL DEFAULT '0',
  `cl_to` varbinary(255) NOT NULL DEFAULT '',
  `cl_sortkey` varbinary(230) NOT NULL DEFAULT '',
  `cl_timestamp` timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`cl_from`,`cl_to`),
  UNIQUE KEY `cl_unique_test` (`cl_from`,`cl_sortkey`(64)),
  KEY `cl_sortkey` (`cl_to`,`cl_sortkey`(128)),
  KEY `cl_timestamp` (`cl_to`,`cl_timestamp`)
) ENGINE=InnoDB DEFAULT CHARSET=binary;
INSERT INTO `categorylinks` VALUES (1,'KEY `fake` (`x`)','abc','2026-11-20 00:00:00');
"""


class TestMysqlAndRustConverters(unittest.TestCase):
    def test_rewrite_sql_dump_stream_strips_indexes_and_trailing_comma(self) -> None:
        output_stream = io.StringIO()
        table_name, indexes = rewrite_sql_dump_stream(
            SAMPLE_CATEGORYLINKS_SQL.splitlines(keepends=True), output_stream
        )
        rewritten = output_stream.getvalue()

        self.assertEqual(table_name, "categorylinks")
        self.assertTrue(
            rewritten.startswith(
                "SET autocommit=0; SET unique_checks=0; "
                "SET foreign_key_checks=0; SET sql_log_bin=0;\n"
            )
        )
        self.assertTrue(rewritten.endswith("\nCOMMIT;\n"))
        # KEY 行の除去に伴い直前の PRIMARY KEY 行の末尾カンマが除去されていることを検証する。
        self.assertIn("  PRIMARY KEY (`cl_from`,`cl_to`)\n) ENGINE=InnoDB", rewritten)
        self.assertNotIn("UNIQUE KEY `cl_unique_test`", rewritten)
        self.assertNotIn("KEY `cl_sortkey`", rewritten)
        # INSERT ペイロード内の 'KEY' 文字列は書き換えられないことを検証する。
        self.assertIn("INSERT INTO `categorylinks` VALUES (1,'KEY `fake` (`x`)'", rewritten)

        self.assertEqual(len(indexes), 3)
        self.assertEqual(
            indexes[0].to_sqlite_sql(),
            'CREATE UNIQUE INDEX IF NOT EXISTS "cl_unique_test" '
            'ON "categorylinks" ("cl_from", "cl_sortkey")',
        )
        self.assertEqual(
            indexes[1].to_sqlite_sql(),
            'CREATE INDEX IF NOT EXISTS "cl_sortkey" ON "categorylinks" ("cl_to", "cl_sortkey")',
        )
        self.assertEqual(
            indexes[2].to_sqlite_sql(),
            'CREATE INDEX IF NOT EXISTS "cl_timestamp" '
            'ON "categorylinks" ("cl_to", "cl_timestamp")',
        )

        # 生成した CREATE INDEX 文が SQLite 上でそのまま実行可能であることを検証する。
        connection = sqlite3.connect(":memory:")
        try:
            connection.execute(
                'CREATE TABLE "categorylinks" '
                '("cl_from" INTEGER, "cl_to" TEXT, "cl_sortkey" BLOB, "cl_timestamp" TEXT)'
            )
            for index_definition in indexes:
                connection.execute(index_definition.to_sqlite_sql())
        finally:
            connection.close()

    def test_decode_utf8_or_bytes_and_type_mapping(self) -> None:
        self.assertEqual(decode_utf8_or_bytes(b"Main_Page"), "Main_Page")
        self.assertEqual(type(decode_utf8_or_bytes(b"")), str)
        self.assertEqual(decode_utf8_or_bytes(b"\x80\xff\x01"), b"\x80\xff\x01")
        self.assertEqual(type(decode_utf8_or_bytes(b"\x80\xff\x01")), bytes)

        self.assertEqual(map_mysql_type_to_sqlite("int", "page_id"), "INTEGER")
        self.assertEqual(map_mysql_type_to_sqlite("double", "page_random"), "REAL")
        self.assertEqual(map_mysql_type_to_sqlite("varbinary", "page_title"), "TEXT")
        self.assertEqual(map_mysql_type_to_sqlite("varbinary", "cl_sortkey"), "BLOB")

    def test_parse_dump2sqlite_output(self) -> None:
        stdout = 'some debug info\n{"table": "page", "rows": 42123}\n'
        self.assertEqual(parse_dump2sqlite_output(stdout, "fallback"), ("page", 42123))

    def test_build_tsv_export_plan_and_rust_tsv2sqlite_pipe(self) -> None:
        columns = [
            ColumnSchema("page_id", "int", "int unsigned"),
            ColumnSchema("page_random", "double", "double"),
            ColumnSchema("page_title", "varbinary", "varbinary(255)"),
            ColumnSchema("cl_sortkey", "varbinary", "varbinary(230)"),
        ]
        schema_entries, parsers, select_sql = build_tsv_export_plan("sample", columns)
        self.assertEqual(
            schema_entries,
            [
                {"name": "page_id", "sqlite_type": "INTEGER", "encoding": "raw"},
                {"name": "page_random", "sqlite_type": "REAL", "encoding": "raw"},
                {"name": "page_title", "sqlite_type": "TEXT", "encoding": "hex"},
                {"name": "cl_sortkey", "sqlite_type": "BLOB", "encoding": "hex"},
            ],
        )
        self.assertEqual(parsers, ["int", "float", "hex", "hex"])
        self.assertEqual(
            select_sql,
            "SELECT `page_id`, `page_random`, HEX(`page_title`), HEX(`cl_sortkey`) FROM `sample`;",
        )

        mysql_process = MagicMock()
        mysql_process.stdout = MagicMock()
        mysql_process.stderr = io.BytesIO(b"")
        mysql_process.wait.return_value = 0

        tsv_process = MagicMock()
        tsv_process.communicate.return_value = ('{"table": "sample", "rows": 321}\n', None)
        tsv_process.returncode = 0

        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch(
                "wiki_pipeline.mysql_tsv.subprocess.Popen",
                side_effect=[mysql_process, tsv_process],
            ) as mocked_popen,
        ):
            sqlite_path = Path(temp_dir) / "sample.sqlite"
            rows = export_via_rust_tsv2sqlite(
                Path("/tools/tsv2sqlite"),
                "sample",
                columns,
                sqlite_path,
                host="127.0.0.1",
                port=3306,
                user="root",
                password="secret",
                database="wikidb",
            )

        self.assertEqual(rows, 321)
        mysql_call = mocked_popen.call_args_list[0]
        tsv_call = mocked_popen.call_args_list[1]
        self.assertIn("--quick", mysql_call.args[0])
        self.assertIs(tsv_call.kwargs["stdin"], mysql_process.stdout)
        self.assertIsNone(tsv_call.kwargs["stderr"])
        mysql_process.stdout.close.assert_called_once()
        schema_arg_index = tsv_call.args[0].index("--schema-json") + 1
        self.assertEqual(json.loads(tsv_call.args[0][schema_arg_index]), schema_entries)

    def test_progress_and_sqlite_index_logging(self) -> None:
        buffer = io.StringIO()
        with tempfile.TemporaryDirectory() as temp_dir, redirect_stdout(buffer):
            work_dir = Path(temp_dir) / "nested" / "ja"
            log_progress("Step started", work_dir=work_dir)
            log_transfer_progress("Downloading page.sql.gz", 5 * 1024 * 1024, 10 * 1024 * 1024, 2.0)

            sqlite_path = Path(temp_dir) / "page.sqlite"
            connection = sqlite3.connect(sqlite_path)
            connection.execute('CREATE TABLE "page" ("page_id" INTEGER, "page_title" TEXT)')
            connection.commit()
            connection.close()
            create_sqlite_indexes(
                sqlite_path,
                [IndexDefinition(table="page", name="idx_page_title", columns=["page_title"])],
            )

        output = buffer.getvalue()
        self.assertIn("UTC] Step started [disk_free:", output)
        self.assertIn("GiB]", output)
        self.assertIn("Downloading page.sql.gz: 5.0 MiB / 10.0 MiB (50.0%) (2.5 MiB/s)", output)
        self.assertIn("[page] Creating SQLite index 1/1: idx_page_title...", output)


if __name__ == "__main__":
    unittest.main()
