"""Wikimedia ダンプの探索、完了状態検証、および SHA1 検証付きダウンロード。"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass

from wiki_pipeline.http_client import (
    DEFAULT_USER_AGENT,
    MAX_RETRY_AFTER_SECONDS,
    RETRYABLE_HTTP_STATUS,
    HttpNotFoundError,
    download_file,
    download_with_fallback,
    http_get_bytes,
)
from wiki_pipeline.http_client import (
    compute_retry_delay as _compute_retry_delay,
)

__all__ = [
    "DUMPS_BASE_URL",
    "DUMPS_MIRROR_BASE_URL",
    "DEFAULT_USER_AGENT",
    "MAX_RETRY_AFTER_SECONDS",
    "RETRYABLE_HTTP_STATUS",
    "DumpFileInfo",
    "DumpResolution",
    "HttpNotFoundError",
    "_compute_retry_delay",
    "download_file",
    "download_with_fallback",
    "http_get_bytes",
    "parse_dump_dates_from_index",
    "parse_dumpstatus",
    "resolve_latest_dump",
]

DUMPS_BASE_URL = "https://dumps.wikimedia.org"
DUMPS_MIRROR_BASE_URL = "https://dumps.wikimedia.your.org"
_DATE_LINK_PATTERN = re.compile(r'href=["\']?(\d{8})/?["\']?')


@dataclass(frozen=True)
class DumpFileInfo:
    """`dumpstatus.json` から取得したダンプファイル情報。"""

    table: str
    filename: str
    url: str
    sha1: str | None = None
    size: int | None = None
    mirror_url: str | None = None

    @property
    def candidate_urls(self) -> tuple[str, ...]:
        """高速ミラー URL を優先し、次に公式 URL を並べたダウンロード候補タプルを返す。"""
        if self.mirror_url and self.mirror_url != self.url:
            return (self.mirror_url, self.url)
        return (self.url,)


@dataclass(frozen=True)
class DumpResolution:
    """必要な全テーブルが揃った Wikimedia ダンプの 1 バージョン。"""

    wiki: str
    date: str
    files: dict[str, DumpFileInfo]


def parse_dump_dates_from_index(html: str) -> list[str]:
    """Wikimedia の一覧 HTML から `YYYYMMDD` 形式のダンプ日付を新しい順で抽出する。"""
    dates = {match.group(1) for match in _DATE_LINK_PATTERN.finditer(html)}
    return sorted(dates, reverse=True)


def _join_dump_url(base_url: str, raw_url: str | None, wiki: str, date: str, filename: str) -> str:
    base = base_url.rstrip("/")
    if not raw_url:
        return f"{base}/{wiki}/{date}/{filename}"
    if raw_url.startswith("http://") or raw_url.startswith("https://"):
        return raw_url
    if raw_url.startswith("/"):
        return f"{base}{raw_url}"
    return f"{base}/{raw_url.lstrip('/')}"


def parse_dumpstatus(
    status_json: dict,
    wiki: str,
    date: str,
    required_tables: list[str],
    *,
    base_url: str = DUMPS_BASE_URL,
    mirror_base_url: str | None = DUMPS_MIRROR_BASE_URL,
) -> DumpResolution | None:
    """`dumpstatus.json` 内で `required_tables` がすべて `done` なら `DumpResolution` を返す。"""
    jobs = status_json.get("jobs")
    if not isinstance(jobs, dict):
        return None

    # Wikimedia 側のジョブ名変更に影響されないよう、全ジョブ配下のファイル名を横断索引化する。
    file_index: dict[str, tuple[str, dict]] = {}
    for job in jobs.values():
        if not isinstance(job, dict):
            continue
        job_status = str(job.get("status", ""))
        files = job.get("files")
        if not isinstance(files, dict):
            continue
        for filename, file_metadata in files.items():
            if isinstance(file_metadata, dict):
                file_index[filename] = (job_status, file_metadata)

    resolved: dict[str, DumpFileInfo] = {}
    for table in required_tables:
        expected_name = f"{wiki}-{date}-{table}.sql.gz"
        found = file_index.get(expected_name)
        if found is None or found[0] != "done":
            return None
        file_metadata = found[1]
        sha1_raw = file_metadata.get("sha1")
        sha1 = str(sha1_raw).lower() if isinstance(sha1_raw, str) and sha1_raw else None
        size_raw = file_metadata.get("size")
        mirror_url = (
            f"{mirror_base_url.rstrip('/')}/{wiki}/{date}/{expected_name}"
            if mirror_base_url
            else None
        )
        resolved[table] = DumpFileInfo(
            table=table,
            filename=expected_name,
            url=_join_dump_url(base_url, file_metadata.get("url"), wiki, date, expected_name),
            sha1=sha1,
            size=int(size_raw) if isinstance(size_raw, int) else None,
            mirror_url=mirror_url,
        )
    return DumpResolution(wiki=wiki, date=date, files=resolved)


def resolve_latest_dump(
    wiki: str,
    required_tables: list[str],
    *,
    date: str | None = None,
    max_candidates: int = 10,
    base_url: str = DUMPS_BASE_URL,
    mirror_base_url: str | None = DUMPS_MIRROR_BASE_URL,
    fetcher: Callable[[str], bytes] | None = None,
) -> DumpResolution:
    """`required_tables` がすべて完了している最新の Wikimedia ダンプ日付を特定する。"""
    fetch = fetcher or http_get_bytes
    base = base_url.rstrip("/")

    if date is not None:
        status_data = json.loads(fetch(f"{base}/{wiki}/{date}/dumpstatus.json").decode("utf-8"))
        resolution = parse_dumpstatus(
            status_data,
            wiki,
            date,
            required_tables,
            base_url=base_url,
            mirror_base_url=mirror_base_url,
        )
        if resolution is None:
            raise RuntimeError(
                f"Dump {wiki}/{date} is incomplete for tables: {', '.join(required_tables)}"
            )
        return resolution

    index_html = fetch(f"{base}/{wiki}/").decode("utf-8", errors="replace")
    candidate_dates = parse_dump_dates_from_index(index_html)[:max_candidates]
    if not candidate_dates:
        raise RuntimeError(f"No YYYYMMDD dump directories found at {base}/{wiki}/")

    for candidate in candidate_dates:
        try:
            raw_status_bytes = fetch(f"{base}/{wiki}/{candidate}/dumpstatus.json")
        except HttpNotFoundError:
            continue
        status_data = json.loads(raw_status_bytes.decode("utf-8"))
        resolution = parse_dumpstatus(
            status_data,
            wiki,
            candidate,
            required_tables,
            base_url=base_url,
            mirror_base_url=mirror_base_url,
        )
        if resolution is not None:
            return resolution

    raise RuntimeError(
        f"No completed dump found for {wiki} among recent dates: {', '.join(candidate_dates)}"
    )
