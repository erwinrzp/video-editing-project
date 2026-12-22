"""Validasi input yang dipakai bersama oleh semua modul."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from pathlib import Path

from .errors import ValidationError

PathLike = str | Path

VIDEO_OUTPUT_EXTENSIONS = (".mp4", ".mov", ".mkv", ".m4v")

_TIME_PATTERN = re.compile(r"(?:(?:(\d+):)?([0-5]?\d):)?(\d+(?:\.\d+)?)")


def check_input_file(path: PathLike, extensions: Iterable[str] | None = None) -> Path:
    """Pastikan file ada dan tidak kosong, lalu kembalikan path absolutnya."""
    file = Path(path).expanduser().resolve()
    if not file.exists():
        raise ValidationError(f"File tidak ditemukan: {path}")
    if not file.is_file():
        raise ValidationError(f"Bukan sebuah file: {path}")
    if file.stat().st_size == 0:
        raise ValidationError(f"File kosong: {path}")
    if extensions is not None:
        _check_extension(file, extensions)
    return file


def check_output_file(
    path: PathLike,
    inputs: Iterable[Path] = (),
    extensions: Iterable[str] = VIDEO_OUTPUT_EXTENSIONS,
    overwrite: bool = False,
) -> Path:
    """Pastikan file output boleh ditulis, lalu kembalikan path absolutnya."""
    file = Path(path).expanduser().resolve()
    _check_extension(file, extensions)
    if file.is_dir():
        raise ValidationError(f"Output adalah folder, bukan file: {path}")
    folder = next(parent for parent in file.parents if parent.exists())
    if not folder.is_dir():
        raise ValidationError(f"Folder output ternyata sebuah file: {folder}")
    if file.exists():
        if any(file.samefile(source) for source in inputs):
            raise ValidationError("File output tidak boleh sama dengan file input.")
        if not overwrite:
            raise ValidationError(
                f"File output sudah ada: {path} (pakai --overwrite untuk menimpa)"
            )
    return file


def check_range(name: str, value: float, minimum: float, maximum: float) -> float:
    """Pastikan nilai berupa angka biasa di dalam rentang yang diizinkan."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValidationError(f"{name} harus berupa angka, bukan {value!r}") from None
    if not math.isfinite(number) or not minimum <= number <= maximum:
        raise ValidationError(
            f"{name} harus antara {minimum:g} dan {maximum:g}, bukan {value}"
        )
    return number


def parse_time(value: str | float) -> float:
    """Ubah detik, "MM:SS", atau "HH:MM:SS.mmm" menjadi jumlah detik."""
    match = _TIME_PATTERN.fullmatch(str(value).strip())
    if match is None:
        raise ValidationError(
            f"Format waktu tidak valid: {value!r} (contoh: 12.5, 01:30, 00:01:30.500)"
        )
    hours, minutes, seconds = match.groups()
    if minutes is not None and float(seconds) >= 60:
        raise ValidationError(f"Detik harus kurang dari 60: {value!r}")
    return int(hours or 0) * 3600 + int(minutes or 0) * 60 + float(seconds)


def _check_extension(file: Path, extensions: Iterable[str]) -> None:
    allowed = tuple(extensions)
    if file.suffix.lower() not in allowed:
        raise ValidationError(
            f"Ekstensi {file.suffix or '(kosong)'} tidak didukung untuk {file.name}. "
            f"Gunakan: {', '.join(allowed)}"
        )
