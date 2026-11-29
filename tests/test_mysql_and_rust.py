"""`mysql_ddl`, `mysql_exporter`, `rust_converter` のユニットテスト。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from wiki_pipeline.mysql_ddl import map_mysql_type_to_sqlite, rewrite_sql_dump_stream
from wiki_pipeline.mysql_exporter import decode_utf8_or_bytes
from wiki_pipeline.mysql_importer import ColumnSchema
from wiki_pipeline.mysql_tsv import build_tsv_export_plan, export_via_rust_tsv2sqlite
from wiki_pipeline.progress import log_progress, log_transfer_progress
from wiki_pipeline.rust_converter import parse_dump2sqlite_output

SAMPLE_DUMP_SQL = """\
DROP TABLE IF EXISTS `page`;
CREATE TABLE `page` (
  `page_id` int unsigned NOT NULL AUTO_INCREMENT,
  `page_namespace` int NOT NULL DEFAULT '0',
  `page_title` varbinary(255) NOT NULL DEFAULT '',
  `page_random` double unsigned NOT NULL,
  `page_search` text auto_increment,
  PRIMARY KEY (`page_id`),
  UNIQUE KEY `page_name_title` (`page_namespace`,`page_title`),
  KEY `page_random` (`page_random`),
  INDEX `page_ns_idx` (`page_namespace`),
  FULLTEXT KEY `page_ft_idx` (`page_search`),
  SPATIAL KEY `page_sp_idx` (`page_title`)
) ENGINE=InnoDB AUTO_INCREMENT=42 DEFAULT CHARSET=binary;
LOCK TABLES `page` WRITE;
/*!40000 ALTER TABLE `page` DISABLE KEYS */;
INSERT INTO `page` VALUES (1,0,'KEY `fake` (`x`)',0.5,'hello');
/*!40000 ALTER TABLE `page` ENABLE KEYS */;
UNLOCK TABLES;
"""


class TestMysqlAndRustConverters(unittest.TestCase):
    def test_rewrite_sql_dump_stream_strips_keys_autoincrement_and_lock_tables(self) -> None:
        output_stream = io.StringIO()
        table_name = rewrite_sql_dump_stream(
            SAMPLE_DUMP_SQL.splitlines(keepends=True), output_stream
        )
        rewritten = output_stream.getvalue()

        self.assertEqual(table_name, "page")
        self.assertTrue(rewritten.startswith("DROP TABLE IF EXISTS `page`;\n"))
        self.assertTrue(rewritten.endswith("\nCOMMIT;\n"))

        # CREATE TABLE 内の全キー行・列定義の AUTO_INCREMENT・末尾カンマが除去されることを検証する。
        self.assertIn("  `page_id` int unsigned NOT NULL,\n", rewritten)
        self.assertIn("  `page_search` text\n) ENGINE=InnoDB", rewritten)
        self.assertNotIn("PRIMARY KEY", rewritten)
        self.assertNotIn("UNIQUE KEY", rewritten)
        self.assertNotIn("KEY `page_random`", rewritten)
        self.assertNotIn("INDEX `page_ns_idx`", rewritten)
        self.assertNotIn("FULLTEXT KEY", rewritten)
        self.assertNotIn("SPATIAL KEY", rewritten)
        self.assertNotIn("NOT NULL AUTO_INCREMENT", rewritten)
        self.assertNotIn("text auto_increment", rewritten)

        # LOCK TABLES / DISABLE KEYS が除去され、最初の INSERT 直前にセッション設定が出力される。
        self.assertNotIn("LOCK TABLES `page`", rewritten)
        self.assertNotIn("DISABLE KEYS", rewritten)
        session_header = (
            "SET autocommit=0; SET unique_checks=0; SET foreign_key_checks=0; SET sql_log_bin=0;\n"
        )
        expected_insert_block = (
            ") ENGINE=InnoDB AUTO_INCREMENT=42 DEFAULT CHARSET=binary;\n"
            + session_header
            + "INSERT INTO `page` VALUES (1,0,'KEY `fake` (`x`)',0.5,'hello');\n"
        )
        self.assertIn(expected_insert_block, rewritten)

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

    def test_progress_logging(self) -> None:
        buffer = io.StringIO()
        with tempfile.TemporaryDirectory() as temp_dir, redirect_stdout(buffer):
            work_dir = Path(temp_dir) / "nested" / "ja"
            log_progress("Step started", work_dir=work_dir)
            log_transfer_progress("Downloading page.sql.gz", 5 * 1024 * 1024, 10 * 1024 * 1024, 2.0)

        output = buffer.getvalue()
        self.assertIn("UTC] Step started [disk_free:", output)
        self.assertIn("GiB]", output)
        self.assertIn("Downloading page.sql.gz: 5.0 MiB / 10.0 MiB (50.0%) (2.5 MiB/s)", output)


if __name__ == "__main__":
    unittest.main()
