"""`wiki_pipeline.wikimedia` のユニットテスト。"""

from __future__ import annotations

import io
import json
import unittest
import urllib.error
from email.message import Message
from unittest.mock import patch

from wiki_pipeline.wikimedia import (
    HttpNotFoundError,
    _compute_retry_delay,
    http_get_bytes,
    parse_dump_dates_from_index,
    parse_dumpstatus,
    resolve_latest_dump,
)

REQUIRED_TABLES = ["page", "redirect", "pagelinks", "linktarget", "categorylinks"]


def _make_dumpstatus(wiki: str, date: str, incomplete_table: str | None = None) -> dict:
    jobs: dict[str, dict] = {}
    for table in REQUIRED_TABLES:
        status = "in-progress" if table == incomplete_table else "done"
        filename = f"{wiki}-{date}-{table}.sql.gz"
        jobs[f"custom_{table}_job"] = {
            "status": status,
            "files": {
                filename: {
                    "url": f"/{wiki}/{date}/{filename}",
                    "sha1": f"deadbeef{table[:4]}",
                    "size": 12345,
                }
            },
        }
    return {"jobs": jobs}


class TestWikimedia(unittest.TestCase):
    def test_parse_dump_dates_from_index(self) -> None:
        html = """
        <a href="../">../</a>
        <a href="20261101/">20261101/</a>
        <a href="20261120/">20261120/</a>
        <a href="latest/">latest/</a>
        <a href="20261120/">20261120/</a>
        """
        self.assertEqual(
            parse_dump_dates_from_index(html),
            ["20261120", "20261101"],
        )

    def test_parse_dumpstatus_skips_incomplete(self) -> None:
        incomplete = _make_dumpstatus("jawiki", "20261120", incomplete_table="pagelinks")
        self.assertIsNone(parse_dumpstatus(incomplete, "jawiki", "20261120", REQUIRED_TABLES))

        complete = _make_dumpstatus("jawiki", "20261120")
        resolution = parse_dumpstatus(complete, "jawiki", "20261120", REQUIRED_TABLES)
        self.assertIsNotNone(resolution)
        assert resolution is not None
        self.assertEqual(resolution.date, "20261120")
        self.assertEqual(
            resolution.files["page"].url,
            "https://dumps.wikimedia.org/jawiki/20261120/jawiki-20261120-page.sql.gz",
        )
        self.assertEqual(resolution.files["page"].sha1, "deadbeefpage")

    def test_resolve_latest_dump_selects_newest_completed_date(self) -> None:
        index_html = (
            '<a href="20261125/">20261125/</a>'
            '<a href="20261120/">20261120/</a>'
            '<a href="20261101/">20261101/</a>'
        )
        responses = {
            "https://dumps.wikimedia.org/jawiki/": index_html.encode("utf-8"),
            "https://dumps.wikimedia.org/jawiki/20261120/dumpstatus.json": json.dumps(
                _make_dumpstatus("jawiki", "20261120", incomplete_table="categorylinks")
            ).encode("utf-8"),
            "https://dumps.wikimedia.org/jawiki/20261101/dumpstatus.json": json.dumps(
                _make_dumpstatus("jawiki", "20261101")
            ).encode("utf-8"),
        }

        def fake_fetch(url: str) -> bytes:
            if url == "https://dumps.wikimedia.org/jawiki/20261125/dumpstatus.json":
                raise HttpNotFoundError(url)
            return responses[url]

        resolution = resolve_latest_dump("jawiki", REQUIRED_TABLES, fetcher=fake_fetch)
        self.assertEqual(resolution.date, "20261101")
        self.assertEqual(set(resolution.files.keys()), set(REQUIRED_TABLES))

        with self.assertRaises(RuntimeError):
            resolve_latest_dump("jawiki", REQUIRED_TABLES, date="20261120", fetcher=fake_fetch)

    def test_retry_after_cap_and_retry_exhaustion_runtime_error(self) -> None:
        self.assertEqual(_compute_retry_delay(0, 2.0, "12.5"), 12.5)
        self.assertEqual(_compute_retry_delay(0, 2.0, "3600"), 60.0)

        headers = Message()
        headers["Retry-After"] = "3600"
        http_error = urllib.error.HTTPError(
            "https://dumps.wikimedia.org/jawiki/",
            503,
            "Service Unavailable",
            headers,
            io.BytesIO(b""),
        )
        recorded_sleeps: list[float] = []

        try:
            with (
                patch("urllib.request.urlopen", side_effect=http_error),
                self.assertRaises(RuntimeError) as raised,
            ):
                http_get_bytes(
                    "https://dumps.wikimedia.org/jawiki/",
                    retries=1,
                    base_delay=2.0,
                    sleep_function=recorded_sleeps.append,
                )
        finally:
            http_error.close()

        self.assertEqual(recorded_sleeps, [60.0])
        self.assertIs(raised.exception.__cause__, http_error)


if __name__ == "__main__":
    unittest.main()
