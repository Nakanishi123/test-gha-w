"""MySQL ダンプ DDL の前処理、型マッピング、およびセカンダリインデックス抽出。"""

from __future__ import annotations

import io
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, TextIO

from wiki_pipeline.progress import log_progress

SQL_PIPE_PROGRESS_STEP_BYTES = 512 * 1024 * 1024

# MediaWiki のバイナリソートキー等は UTF-8 文字列ではなく BLOB として保持する。
BINARY_BLOB_COLUMNS = frozenset({"cl_sortkey", "pp_value"})
INTEGER_TYPES = frozenset({"int", "integer", "bigint", "tinyint", "smallint", "mediumint"})
FLOAT_TYPES = frozenset({"float", "double", "decimal", "numeric", "real"})
BINARY_TYPES = frozenset({"varbinary", "binary", "blob", "tinyblob", "mediumblob", "longblob"})

_CREATE_TABLE_PATTERN = re.compile(
    r"^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"]?([A-Za-z0-9_]+)[`\"]?\s*\(\s*$",
    re.IGNORECASE,
)
_INDEX_LINE_PATTERN = re.compile(
    r"^\s*(?:(UNIQUE)\s+|(?:FULLTEXT|SPATIAL)\s+)?(?:KEY|INDEX)\s+"
    r"[`\"]?([^`\"\s(]+)[`\"]?\s*\((.+)\)\s*(?:USING\s+\w+\s*)?"
    r"(?:COMMENT\s+'[^']*'\s*)?,?\s*$",
    re.IGNORECASE,
)
_COLUMN_PART_PATTERN = re.compile(
    r"^\s*[`\"]?([^`\"\s(]+)[`\"]?(?:\(\d+\))?(?:\s+(?:ASC|DESC))?\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class IndexDefinition:
    """MySQL の `CREATE TABLE` 文から抽出したセカンダリインデックス定義。"""

    table: str
    name: str
    columns: list[str]
    unique: bool = False

    def to_sqlite_sql(self) -> str:
        """SQLite 向けの `CREATE [UNIQUE] INDEX` 文を生成する。"""
        unique_keyword = "UNIQUE " if self.unique else ""
        columns_sql = ", ".join(f'"{column}"' for column in self.columns)
        return (
            f'CREATE {unique_keyword}INDEX IF NOT EXISTS "{self.name}" '
            f'ON "{self.table}" ({columns_sql})'
        )


def map_mysql_type_to_sqlite(data_type: str, column_name: str = "") -> str:
    """MySQL の `DATA_TYPE` と列名から対応する SQLite 型アフィニティを返す。"""
    lowered = data_type.lower().strip()
    if lowered in INTEGER_TYPES:
        return "INTEGER"
    if lowered in FLOAT_TYPES:
        return "REAL"
    blob_types = {"blob", "tinyblob", "mediumblob", "longblob"}
    if column_name in BINARY_BLOB_COLUMNS or lowered in blob_types:
        return "BLOB"
    return "TEXT"


def _parse_index_columns(raw_columns: str) -> list[str]:
    columns: list[str] = []
    for part in raw_columns.split(","):
        match = _COLUMN_PART_PATTERN.match(part)
        if not match:
            raise ValueError(f"Unable to parse index column specification: {part!r}")
        columns.append(match.group(1))
    return columns


def _strip_trailing_comma(line: str) -> str:
    stripped = line.rstrip("\r\n")
    ending = line[len(stripped) :]
    stripped_whitespace = stripped.rstrip()
    if stripped_whitespace.endswith(","):
        return stripped_whitespace[:-1] + ending
    return line


def rewrite_sql_dump_binary_stream(
    in_stream: BinaryIO,
    out_stream: BinaryIO,
    *,
    chunk_size: int = 8 * 1024 * 1024,
) -> tuple[str | None, list[IndexDefinition]]:
    """DDL からセカンダリインデックスを除去し、残りを 8 MiB チャンクで透過転送する。"""
    # MySQL バルクロード時のトランザクション・制約チェックを抑制する。
    out_stream.write(
        b"SET autocommit=0; SET unique_checks=0; SET foreign_key_checks=0; SET sql_log_bin=0;\n"
    )

    table_name: str | None = None
    extracted_indexes: list[IndexDefinition] = []
    in_create_table = False
    create_header_line = b""
    kept_body_lines: list[bytes] = []

    while True:
        raw_line = in_stream.readline()
        if not raw_line:
            break
        line_text = raw_line.decode("latin1")

        if not in_create_table:
            if line_text.lstrip().upper().startswith("INSERT INTO"):
                out_stream.write(raw_line)
                break
            create_match = _CREATE_TABLE_PATTERN.match(line_text)
            if create_match:
                table_name = create_match.group(1)
                in_create_table = True
                create_header_line = raw_line
                kept_body_lines = []
                continue
            out_stream.write(raw_line)
            continue

        # CREATE TABLE 終端に達したら末尾カンマを調整し、以降は生チャンク転送へ切り替える。
        if line_text.lstrip().startswith(")"):
            out_stream.write(create_header_line)
            if kept_body_lines:
                for body_line in kept_body_lines[:-1]:
                    out_stream.write(body_line)
                last_line = _strip_trailing_comma(kept_body_lines[-1].decode("latin1"))
                out_stream.write(last_line.encode("latin1"))
            out_stream.write(raw_line)
            in_create_table = False
            break

        index_match = _INDEX_LINE_PATTERN.match(line_text)
        if index_match:
            if table_name is None:
                raise ValueError("Index definition encountered outside CREATE TABLE block")
            extracted_indexes.append(
                IndexDefinition(
                    table=table_name,
                    name=index_match.group(2),
                    columns=_parse_index_columns(index_match.group(3)),
                    unique=index_match.group(1) is not None,
                )
            )
            continue

        kept_body_lines.append(raw_line)

    if in_create_table:
        raise ValueError("Unterminated CREATE TABLE block in SQL dump")

    piped_bytes = 0
    next_log_bytes = SQL_PIPE_PROGRESS_STEP_BYTES
    table_label = f"[{table_name}] " if table_name else ""
    while True:
        chunk = in_stream.read(chunk_size)
        if not chunk:
            break
        out_stream.write(chunk)
        piped_bytes += len(chunk)
        while piped_bytes >= next_log_bytes:
            piped_mib = next_log_bytes // (1024 * 1024)
            log_progress(f"{table_label}Piped {piped_mib} MiB of uncompressed SQL into MySQL...")
            next_log_bytes += SQL_PIPE_PROGRESS_STEP_BYTES

    out_stream.write(b"\nCOMMIT;\n")
    return table_name, extracted_indexes


def rewrite_sql_dump_stream(
    in_lines: Iterable[str],
    out_writer: TextIO,
) -> tuple[str | None, list[IndexDefinition]]:
    """テストや文字列ストリーム向けに `rewrite_sql_dump_binary_stream` をラップする。"""
    raw_input = io.BytesIO("".join(in_lines).encode("utf-8", errors="surrogateescape"))
    raw_output = io.BytesIO()
    table_name, indexes = rewrite_sql_dump_binary_stream(raw_input, raw_output)
    out_writer.write(raw_output.getvalue().decode("utf-8", errors="surrogateescape"))
    return table_name, indexes


def create_sqlite_indexes(sqlite_path: Path, indexes: list[IndexDefinition]) -> None:
    """抽出したセカンダリインデックス定義を SQLite ファイルへ一括適用する。"""
    if not indexes:
        return
    connection = sqlite3.connect(sqlite_path)
    try:
        connection.execute("PRAGMA journal_mode = OFF")
        connection.execute("PRAGMA synchronous = OFF")
        connection.execute("PRAGMA temp_store = MEMORY")
        for index_number, index_definition in enumerate(indexes, start=1):
            log_progress(
                f"[{index_definition.table}] Creating SQLite index "
                f"{index_number}/{len(indexes)}: {index_definition.name}..."
            )
            connection.execute(index_definition.to_sqlite_sql())
        connection.commit()
    finally:
        connection.close()


def decode_utf8_or_bytes(raw: bytes) -> str | bytes:
    """有効な UTF-8 なら `str`（SQLite TEXT）、そうでなければ生 `bytes`（SQLite BLOB）を返す。"""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw


def parse_mysql_tsv_row(fields: list[str], parsers: list[str]) -> tuple[object, ...]:
    """`mysql --batch` の 1 行分フィールドを SQLite 格納用の型付きタプルへ変換する。"""
    parsed_row: list[object] = []
    for value, parser_kind in zip(fields, parsers, strict=True):
        if parser_kind == "int":
            parsed_row.append(None if value == "NULL" else int(value))
        elif parser_kind == "float":
            parsed_row.append(None if value == "NULL" else float(value))
        elif value in {"NULL", "\\N"}:
            parsed_row.append(None)
        else:
            parsed_row.append(decode_utf8_or_bytes(bytes.fromhex(value)))
    return tuple(parsed_row)
