"""Mode salin manual: permintaan ditulis ke folder, lalu pengguna mengirimnya sendiri."""

from __future__ import annotations

import sys
from pathlib import Path

from editor.errors import EditorError, ValidationError

from .. import project as pj
from .base import Request

REQUEST_FOLDER = "permintaan-ai"
MAX_ANSWER = 400_000  # karakter

_NAMES = {1: "1-analisis.txt", 2: "2-storyboard.txt"}


def write_request(project_folder: Path, request: Request) -> Path:
    """Tulis teks permintaan. Gambarnya sudah ada di folder yang sama."""
    folder = project_folder / REQUEST_FOLDER
    file = folder / _NAMES[request.langkah]
    try:
        folder.mkdir(exist_ok=True)
        pj._write_safely(file, request.teks.encode())
    except OSError as error:
        raise EditorError(f"Gagal menulis {file}: {error.strerror}") from error
    return file


def read_request(project_folder: Path, step: int) -> str | None:
    try:
        return (project_folder / REQUEST_FOLDER / _NAMES[step]).read_text("utf-8")
    except (OSError, ValueError):
        return None


def read_answer_file(name: str) -> str:
    """Baca jawaban dari file teks, atau dari tempelan di terminal bila namanya "-"."""
    try:
        if name == "-":
            text = sys.stdin.read(MAX_ANSWER + 1)
        else:
            with Path(name).expanduser().open(encoding="utf-8-sig") as stream:
                text = stream.read(MAX_ANSWER + 1)
    except OSError as error:
        raise EditorError(f"Gagal membaca {name}: {error.strerror}") from error
    except ValueError:
        raise ValidationError(f"{name} bukan file teks UTF-8.") from None
    if len(text) > MAX_ANSWER:
        raise ValidationError("Jawaban terlalu panjang.")
    return text
