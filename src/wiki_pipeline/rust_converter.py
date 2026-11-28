"""Rust `dump2sqlite` バイナリを用いた `.sql.gz` -> SQLite 直接変換パイプライン（`_fragile`）。"""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class RustConversionResult:
    """Rust 直接変換パイプラインによる単一テーブル変換の計測結果。"""

    table: str
    rows: int
    total_seconds: float


def parse_dump2sqlite_output(stdout: str, default_table: str) -> tuple[str, int]:
    """`dump2sqlite` の標準出力 JSON 行から `(table, rows)` を抽出する。"""
    for line in reversed(stdout.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and "rows" in payload:
            table_name = str(payload.get("table") or default_table)
            return table_name, int(payload["rows"])
    raise ValueError(f"Unable to parse dump2sqlite JSON output from stdout: {stdout!r}")


def convert_sql_gz_via_dump2sqlite(
    dump2sqlite_binary: Path,
    sql_gz_path: Path,
    sqlite_path: Path,
    table: str,
) -> RustConversionResult:
    """`dump2sqlite` を実行して `sql_gz_path` を直接 `sqlite_path` へ変換する。"""
    sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    sqlite_path.unlink(missing_ok=True)

    start_time = time.monotonic()
    result = subprocess.run(
        [
            str(dump2sqlite_binary),
            "--input",
            str(sql_gz_path),
            "--output",
            str(sqlite_path),
            "--table",
            table,
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    elapsed_seconds = time.monotonic() - start_time
    if result.returncode != 0:
        raise RuntimeError(
            f"dump2sqlite failed for {table} (exit {result.returncode}): {result.stderr.strip()}"
        )

    parsed_table, rows = parse_dump2sqlite_output(result.stdout, table)
    return RustConversionResult(table=parsed_table, rows=rows, total_seconds=elapsed_seconds)
