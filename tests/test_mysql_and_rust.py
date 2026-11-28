"""`mysql_ddl`, `mysql_exporter`, `rust_converter` のユニットテスト。"""

from __future__ import annotations

import io
import sqlite3
import unittest

from wiki_pipeline.mysql_ddl import map_mysql_type_to_sqlite, rewrite_sql_dump_stream
from wiki_pipeline.mysql_exporter import decode_utf8_or_bytes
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


if __name__ == "__main__":
    unittest.main()
