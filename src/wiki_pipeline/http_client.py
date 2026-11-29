"""Wikimedia 向け HTTP 取得・指数バックオフリトライ・進捗表示付きダウンロード処理。"""

from __future__ import annotations

import hashlib
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path

from wiki_pipeline.progress import log_progress, log_transfer_progress

DEFAULT_USER_AGENT = "test-gha-w/1.0 (https://github.com/Nakanishi123/test-gha-w)"
RETRYABLE_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})
MAX_RETRY_AFTER_SECONDS = 60.0
DOWNLOAD_PROGRESS_INTERVAL_SECONDS = 10.0


class HttpNotFoundError(FileNotFoundError):
    """HTTP リソースが 404 Not Found を返した際に送出される例外。"""


def compute_retry_delay(attempt: int, base_delay: float, retry_after: str | None = None) -> float:
    """`Retry-After` ヘッダまたは指数バックオフから待機秒数を算出する。"""
    if retry_after is not None:
        try:
            parsed_delay = float(retry_after.strip())
            if parsed_delay > 0:
                return min(parsed_delay, MAX_RETRY_AFTER_SECONDS)
        except ValueError:
            pass
    return base_delay * (2**attempt)


def sleep_for_retry(
    error: Exception,
    attempt: int,
    retries: int,
    base_delay: float,
    sleep_function: Callable[[float], None],
) -> None:
    """リトライ可能なエラーであれば待機し、対象外の HTTP ステータスなら即座に再送出する。"""
    if isinstance(error, urllib.error.HTTPError) and error.code not in RETRYABLE_HTTP_STATUS:
        raise error
    if attempt >= retries:
        return
    retry_after = (
        error.headers.get("Retry-After")
        if isinstance(error, urllib.error.HTTPError) and error.headers
        else None
    )
    sleep_function(compute_retry_delay(attempt, base_delay, retry_after))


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
            sleep_for_retry(error, attempt, retries, base_delay, sleep_function)
    raise RuntimeError(f"Failed to fetch {url} after {retries + 1} attempts") from last_error


def _parse_content_length(headers: object) -> int | None:
    if headers is None or not hasattr(headers, "get"):
        return None
    raw_length = headers.get("Content-Length")
    if isinstance(raw_length, str) and raw_length.strip().isdigit():
        return int(raw_length.strip())
    return None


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
                total_bytes = _parse_content_length(response.headers)
                downloaded_bytes = 0
                start_time = time.monotonic()
                last_log_time = start_time
                while chunk := response.read(chunk_size):
                    hasher.update(chunk)
                    output_file.write(chunk)
                    downloaded_bytes += len(chunk)
                    now = time.monotonic()
                    if now - last_log_time >= DOWNLOAD_PROGRESS_INTERVAL_SECONDS:
                        log_transfer_progress(
                            f"Downloading {dest_path.name}",
                            downloaded_bytes,
                            total_bytes,
                            now - start_time,
                        )
                        last_log_time = now
            actual_sha1 = hasher.hexdigest().lower()
            if expected is not None and actual_sha1 != expected:
                raise ValueError(f"SHA1 mismatch for {url}: expected {expected}, got {actual_sha1}")
            part_path.replace(dest_path)
            log_transfer_progress(
                f"Downloaded {dest_path.name}",
                downloaded_bytes,
                total_bytes,
                time.monotonic() - start_time,
            )
            return dest_path
        except retryable as error:
            part_path.unlink(missing_ok=True)
            last_error = error
            sleep_for_retry(error, attempt, retries, base_delay, sleep_function)
    raise RuntimeError(f"Failed to download {url} after {retries + 1} attempts") from last_error


def download_with_fallback(
    urls: Sequence[str],
    destination: Path,
    *,
    expected_sha1: str | None = None,
    retries: int = 5,
    base_delay: float = 2.0,
    timeout: float = 120.0,
    chunk_size: int = 4 * 1024 * 1024,
    user_agent: str = DEFAULT_USER_AGENT,
    sleep_function: Callable[[float], None] = time.sleep,
) -> Path:
    """候補 URL 群を先頭から順に試し、失敗や SHA1 不一致時は次の URL へフォールバックする。"""
    if not urls:
        raise ValueError("urls must not be empty")

    part_path = destination.with_name(f"{destination.name}.part")
    for index, url in enumerate(urls):
        try:
            return download_file(
                url,
                destination,
                expected_sha1=expected_sha1,
                retries=retries,
                base_delay=base_delay,
                timeout=timeout,
                chunk_size=chunk_size,
                user_agent=user_agent,
                sleep_function=sleep_function,
            )
        except Exception as error:
            destination.unlink(missing_ok=True)
            part_path.unlink(missing_ok=True)
            if index + 1 >= len(urls):
                raise
            log_progress(
                f"WARNING: Download failed from {url} ({error}); falling back to next URL..."
            )
    raise RuntimeError("Unreachable fallback loop termination")
