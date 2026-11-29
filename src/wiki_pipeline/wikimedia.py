"""Wikimedia ダンプの探索、完了状態検証、および SHA1 検証付きダウンロード。"""

from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

DUMPS_BASE_URL = "https://dumps.wikimedia.org"
DEFAULT_USER_AGENT = "test-gha-w/1.0 (https://github.com/Nakanishi123/test-gha-w)"
RETRYABLE_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})
MAX_RETRY_AFTER_SECONDS = 60.0
_DATE_LINK_PATTERN = re.compile(r'href=["\']?(\d{8})/?["\']?')


@dataclass(frozen=True)
class DumpFileInfo:
    """`dumpstatus.json` から取得したダンプファイル情報。"""

    table: str
    filename: str
    url: str
    sha1: str | None = None
    size: int | None = None


@dataclass(frozen=True)
class DumpResolution:
    """必要な全テーブルが揃った Wikimedia ダンプの 1 バージョン。"""

    wiki: str
    date: str
    files: dict[str, DumpFileInfo]


class HttpNotFoundError(FileNotFoundError):
    """HTTP リソースが 404 Not Found を返した際に送出される例外。"""


def _compute_retry_delay(attempt: int, base_delay: float, retry_after: str | None = None) -> float:
    if retry_after is not None:
        try:
            parsed_delay = float(retry_after.strip())
            if parsed_delay > 0:
                return min(parsed_delay, MAX_RETRY_AFTER_SECONDS)
        except ValueError:
            pass
    return base_delay * (2**attempt)


def _sleep_for_retry(
    error: Exception,
    attempt: int,
    retries: int,
    base_delay: float,
    sleep_function: Callable[[float], None],
) -> None:
    if isinstance(error, urllib.error.HTTPError) and error.code not in RETRYABLE_HTTP_STATUS:
        raise error
    if attempt >= retries:
        return
    retry_after = (
        error.headers.get("Retry-After")
        if isinstance(error, urllib.error.HTTPError) and error.headers
        else None
    )
    sleep_function(_compute_retry_delay(attempt, base_delay, retry_after))


def http_get_bytes(
    url: str,
    *,
    retries: int = 5,
    base_delay: float = 2.0,
    timeout: float = 30.0,
    user_agent: str = DEFAULT_USER_AGENT,
    sleep_function: Callable[[float], None] = time.sleep,
) -> bytes:
    """適切な User-Agent を付与し、一時的な失敗に対して指数バックオフで `url` を取得する。"""
    retryable = (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError)
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        request = urllib.request.Request(url, headers={"User-Agent": user_agent})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except retryable as error:
            if isinstance(error, urllib.error.HTTPError) and error.code == 404:
                raise HttpNotFoundError(f"404 Not Found: {url}") from error
            last_error = error
            _sleep_for_retry(error, attempt, retries, base_delay, sleep_function)
    raise RuntimeError(f"Failed to fetch {url} after {retries + 1} attempts") from last_error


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
        resolved[table] = DumpFileInfo(
            table=table,
            filename=expected_name,
            url=_join_dump_url(base_url, file_metadata.get("url"), wiki, date, expected_name),
            sha1=sha1,
            size=int(size_raw) if isinstance(size_raw, int) else None,
        )
    return DumpResolution(wiki=wiki, date=date, files=resolved)


def resolve_latest_dump(
    wiki: str,
    required_tables: list[str],
    *,
    date: str | None = None,
    max_candidates: int = 10,
    base_url: str = DUMPS_BASE_URL,
    fetcher: Callable[[str], bytes] | None = None,
) -> DumpResolution:
    """`required_tables` がすべて完了している最新の Wikimedia ダンプ日付を特定する。"""
    fetch = fetcher or http_get_bytes
    base = base_url.rstrip("/")

    if date is not None:
        status_data = json.loads(fetch(f"{base}/{wiki}/{date}/dumpstatus.json").decode("utf-8"))
        resolution = parse_dumpstatus(status_data, wiki, date, required_tables, base_url=base_url)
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
            status_data, wiki, candidate, required_tables, base_url=base_url
        )
        if resolution is not None:
            return resolution

    raise RuntimeError(
        f"No completed dump found for {wiki} among recent dates: {', '.join(candidate_dates)}"
    )


def download_file(
    url: str,
    dest_path: Path,
    *,
    expected_sha1: str | None = None,
    retries: int = 5,
    base_delay: float = 2.0,
    timeout: float = 120.0,
    chunk_size: int = 4 * 1024 * 1024,
    user_agent: str = DEFAULT_USER_AGENT,
    sleep_function: Callable[[float], None] = time.sleep,
) -> Path:
    """`url` を `dest_path` へストリーミングダウンロードし、必要なら SHA1 を検証する。"""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_name(f"{dest_path.name}.part")
    expected = expected_sha1.lower() if expected_sha1 else None
    retryable = (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, ValueError)

    last_error: Exception | None = None
    for attempt in range(retries + 1):
        request = urllib.request.Request(url, headers={"User-Agent": user_agent})
        hasher = hashlib.sha1()
        try:
            with (
                urllib.request.urlopen(request, timeout=timeout) as response,
                part_path.open("wb") as output_file,
            ):
                while chunk := response.read(chunk_size):
                    hasher.update(chunk)
                    output_file.write(chunk)
            actual_sha1 = hasher.hexdigest().lower()
            if expected is not None and actual_sha1 != expected:
                raise ValueError(f"SHA1 mismatch for {url}: expected {expected}, got {actual_sha1}")
            part_path.replace(dest_path)
            return dest_path
        except retryable as error:
            part_path.unlink(missing_ok=True)
            last_error = error
            _sleep_for_retry(error, attempt, retries, base_delay, sleep_function)
    raise RuntimeError(f"Failed to download {url} after {retries + 1} attempts") from last_error
