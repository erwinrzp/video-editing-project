"""Bentuk permintaan dan jawaban AI yang sama untuk semua penghubung."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from editor.errors import ValidationError


@dataclass(frozen=True)
class Request:
    """Semua yang keluar dari komputer: satu teks dan gambar lembar kontak."""

    langkah: int
    kode: str  # dikembalikan AI di jawabannya, agar jawaban lama tidak tertukar
    teks: str
    gambar: tuple[Path, ...] = ()


class AnswerError(ValidationError):
    """Jawaban AI tidak bisa dipakai. perbaikan adalah pesan untuk dikirim balik ke AI."""

    def __init__(self, problems: Sequence[str]) -> None:
        shown = list(problems[:10])
        if len(problems) > len(shown):
            shown.append(f"dan {len(problems) - len(shown)} masalah lain")
        lines = "\n".join(f"- {problem}" for problem in shown)
        super().__init__(f"Jawaban AI belum bisa dipakai:\n{lines}")
        self.perbaikan = (
            f"Jawabanmu belum bisa dipakai karena:\n{lines}\n\n"
            "Perbaiki, lalu kirim ulang seluruh jawaban sebagai satu blok JSON dengan format "
            "yang sama seperti permintaan sebelumnya."
        )


def read_answer(text: str) -> dict[str, Any]:
    """Ambil objek JSON dari jawaban, walaupun diapit kalimat atau blok kode."""
    decoder, position = json.JSONDecoder(), 0
    while (position := text.find("{", position)) >= 0:
        try:
            data, position = decoder.raw_decode(text, position)
        except (ValueError, RecursionError):
            position += 1
            continue
        if isinstance(data, dict) and "permintaan" in data:
            return data
    raise AnswerError(["Tidak ada blok JSON utuh yang berisi kunci \"permintaan\"."])
