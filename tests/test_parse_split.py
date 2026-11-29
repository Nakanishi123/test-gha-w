"""`finalize_parsed_db` の分割 `ns0` アタッチ結合テスト。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from wiki_pipeline.parse import finalize_parsed_db


class TestSplitNs0Finalize(unittest.TestCase):
    def test_split_ns0_finalize_parsed_db_without_copying(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            staging_map: dict[str, Path] = {}
            definitions = (
                (
                    "page",
                    "CREATE TABLE page (page_id INTEGER, page_title TEXT, "
                    "page_is_redirect INTEGER)",
                    "INSERT INTO page VALUES (?, ?, ?)",
                    [(1, "Alpha", 0), (2, "Beta", 0), (3, "Alias", 1)],
                ),
                (
                    "redirect",
                    "CREATE TABLE redirect (rd_from INTEGER, rd_title TEXT)",
                    "INSERT INTO redirect VALUES (?, ?)",
                    [(3, "Alpha")],
                ),
                (
                    "linktarget",
                    "CREATE TABLE linktarget (lt_id INTEGER, lt_title TEXT)",
                    "INSERT INTO linktarget VALUES (?, ?)",
                    [(10, "Beta")],
                ),
                (
                    "pagelinks",
                    "CREATE TABLE pagelinks (pl_from INTEGER, pl_target_id INTEGER)",
                    "INSERT INTO pagelinks VALUES (?, ?)",
                    [(1, 10)],
                ),
            )
            for table, ddl, insert_sql, rows in definitions:
                db_path = root / f"ns0-ja-{table}.sqlite"
                connection = sqlite3.connect(db_path)
                connection.execute(ddl)
                connection.executemany(insert_sql, rows)
                connection.commit()
                connection.close()
                staging_map[table] = db_path

            parsed_path = root / "ja-parsed.sqlite"
            counts = finalize_parsed_db(staging_map, parsed_path)
            self.assertEqual(counts, {"page_redirect": 3, "pagelinks_id": 1})

            connection = sqlite3.connect(parsed_path)
            try:
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                self.assertEqual(tables, {"page_redirect", "pagelinks_id"})
                self.assertEqual(
                    connection.execute("PRAGMA page_size").fetchone(),
                    (32768,),
                )
                self.assertEqual(
                    connection.execute("PRAGMA freelist_count").fetchone(),
                    (0,),
                )
                self.assertEqual(
                    connection.execute("SELECT pl_from_id, pl_to_id FROM pagelinks_id").fetchall(),
                    [(1, 2)],
                )
            finally:
                connection.close()


if __name__ == "__main__":
    unittest.main()
