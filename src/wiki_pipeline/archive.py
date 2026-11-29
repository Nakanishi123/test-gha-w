"""ストリーミング zstd 圧縮・分割および `.tar.zst` アーカイブ作成ヘルパー。"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

from wiki_pipeline.progress import log_progress

DEFAULT_CHUNK_READ_SIZE = 4 * 1024 * 1024


def compress_and_split_zst(
    input_path: Path,
    output_dir: Path,
    base_name: str,
    *,
    level: int = 3,
    split_bytes: int = 1_900_000_000,
    chunk_read_size: int = DEFAULT_CHUNK_READ_SIZE,
) -> list[Path]:
    """`input_path` を `zstd` で圧縮し、`split_bytes` 以下のパート群へストリーミング分割する。"""
    if split_bytes <= 0:
        raise ValueError("split_bytes must be positive")
    if not input_path.is_file():
        raise FileNotFoundError(f"Input file does not exist: {input_path}")

    output_dir.mkdir(parents=True, exist_ok=True)
    single_path = output_dir / f"{base_name}.zst"
    single_path.unlink(missing_ok=True)
    for stale_part in output_dir.glob(f"{base_name}.zst.[0-9][0-9][0-9]"):
        stale_part.unlink(missing_ok=True)

    start_time = time.monotonic()
    log_progress(f"Compressing {input_path.name} with zstd (level {level})...")

    process = subprocess.Popen(
        ["zstd", "-T0", f"-{level}", "-c", str(input_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if process.stdout is None or process.stderr is None:
        raise RuntimeError("zstd subprocess pipes were not opened")

    parts: list[Path] = []
    part_index = 1
    current_path = output_dir / f"{base_name}.zst.{part_index:03d}"
    current_file = current_path.open("wb")
    parts.append(current_path)
    written_in_part = 0

    try:
        while True:
            chunk = process.stdout.read(chunk_read_size)
            if not chunk:
                break
            chunk_view = memoryview(chunk)
            offset = 0
            while offset < len(chunk_view):
                remaining = split_bytes - written_in_part
                if remaining == 0:
                    current_file.close()
                    log_progress(
                        f"Completed split chunk {current_path.name} "
                        f"({written_in_part / (1024 * 1024):.1f} MiB)"
                    )
                    part_index += 1
                    current_path = output_dir / f"{base_name}.zst.{part_index:03d}"
                    current_file = current_path.open("wb")
                    parts.append(current_path)
                    written_in_part = 0
                    remaining = split_bytes

                bytes_to_write = min(remaining, len(chunk_view) - offset)
                current_file.write(chunk_view[offset : offset + bytes_to_write])
                written_in_part += bytes_to_write
                offset += bytes_to_write
    except BaseException:
        current_file.close()
        process.kill()
        process.wait()
        for part in parts:
            part.unlink(missing_ok=True)
        raise
    finally:
        if not current_file.closed:
            current_file.close()

    stderr_bytes = process.stderr.read()
    process.stdout.close()
    process.stderr.close()
    return_code = process.wait()
    if return_code != 0:
        for part in parts:
            part.unlink(missing_ok=True)
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"zstd compression failed (exit {return_code}): {stderr_text}")

    elapsed_seconds = time.monotonic() - start_time
    # 1 パートに収まった場合は連番サフィックスを外して単一ファイルにする。
    if len(parts) == 1:
        parts[0].replace(single_path)
        final_parts = [single_path]
    else:
        log_progress(
            f"Completed split chunk {current_path.name} ({written_in_part / (1024 * 1024):.1f} MiB)"
        )
        final_parts = parts

    total_compressed_mib = sum(part.stat().st_size for part in final_parts) / (1024 * 1024)
    log_progress(
        f"Compressed {base_name} into {len(final_parts)} file(s) "
        f"({total_compressed_mib:.1f} MiB total) in {elapsed_seconds:.1f}s"
    )
    return final_parts


def compress_file_zst(input_path: Path, output_path: Path, *, level: int = 3) -> Path:
    """`input_path` を分割せず単一の `.zst` ファイル (`output_path`) へ圧縮する。"""
    if not input_path.is_file():
        raise FileNotFoundError(f"Input file does not exist: {input_path}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["zstd", "-T0", f"-{level}", "-f", "-o", str(output_path), str(input_path)],
        check=True,
    )
    return output_path


def decompress_zst_parts(
    parts: list[Path],
    output_path: Path,
    *,
    chunk_read_size: int = DEFAULT_CHUNK_READ_SIZE,
) -> Path:
    """1 つ以上の連結 `.zst` パートを `output_path` へ展開する。"""
    if not parts:
        raise ValueError("parts must not be empty")
    output_path.parent.mkdir(parents=True, exist_ok=True)

    process = subprocess.Popen(
        ["zstd", "-d", "-f", "-o", str(output_path)],
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if process.stdin is None or process.stderr is None:
        raise RuntimeError("zstd subprocess pipes were not opened")

    try:
        for part in parts:
            with part.open("rb") as part_file:
                while True:
                    chunk = part_file.read(chunk_read_size)
                    if not chunk:
                        break
                    process.stdin.write(chunk)
        process.stdin.close()
    except BrokenPipeError:
        pass
    except BaseException:
        process.kill()
        process.wait()
        raise

    stderr_bytes = process.stderr.read()
    process.stderr.close()
    return_code = process.wait()
    if return_code != 0:
        output_path.unlink(missing_ok=True)
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"zstd decompression failed (exit {return_code}): {stderr_text}")
    return output_path


def compress_dir_tar_zst(
    source_dir: Path,
    output_path: Path,
    *,
    level: int = 3,
) -> Path:
    """`source_dir` 配下の全ファイルをアーカイブ直下に格納した `.tar.zst` を作成する。"""
    if not source_dir.is_dir():
        raise NotADirectoryError(f"Source directory does not exist: {source_dir}")
    output_path.parent.mkdir(parents=True, exist_ok=True)

    tar_process = subprocess.Popen(
        ["tar", "-C", str(source_dir), "-cf", "-", "."],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if tar_process.stdout is None or tar_process.stderr is None:
        raise RuntimeError("tar subprocess pipes were not opened")

    zstd_process = subprocess.Popen(
        ["zstd", "-T0", f"-{level}", "-f", "-o", str(output_path)],
        stdin=tar_process.stdout,
        stderr=subprocess.PIPE,
    )
    # zstd 側が早期終了した際に tar 側へ SIGPIPE が届くよう親プロセス側の読み取り端を閉じる。
    tar_process.stdout.close()
    if zstd_process.stderr is None:
        raise RuntimeError("zstd subprocess stderr was not opened")

    zstd_stderr = zstd_process.stderr.read()
    zstd_process.stderr.close()
    zstd_return_code = zstd_process.wait()
    tar_stderr = tar_process.stderr.read()
    tar_process.stderr.close()
    tar_return_code = tar_process.wait()

    if tar_return_code != 0:
        output_path.unlink(missing_ok=True)
        tar_message = tar_stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"tar failed (exit {tar_return_code}): {tar_message}")
    if zstd_return_code != 0:
        output_path.unlink(missing_ok=True)
        zstd_message = zstd_stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"zstd failed (exit {zstd_return_code}): {zstd_message}")
    return output_path
