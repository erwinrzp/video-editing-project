"""Caption beranimasi: pengaturan, dan pembagian kata menjadi caption tiap klip.

Kata dan waktunya diambil dari ucapan.json menurut video sumber. Caption setiap
klip dihitung ulang dari situ, jadi ikut dengan sendirinya saat klip dipotong,
dipindah, atau dipakai dua kali.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from editor.errors import EditorError, ValidationError
from editor.validation import check_input_file

from . import caption_ass as ca
from . import project as pj
from . import speech as sp
from . import storyboard as sb

CAPTION_FILE = "caption.json"
FONT_FILE = Path(__file__).resolve().parents[1] / "fonts" / "Inter-Bold.ttf"
FONT_EXTENSIONS = (".ttf", ".otf")
LETTERS = ("asli", "kapital", "kecil")

_VERSION = 1
_PAUSE = 0.3  # jeda bicara yang selalu memulai caption baru
_HOLD = 0.5  # lama caption bertahan setelah kata terakhir bila tidak ada lanjutannya
_BLINK = 0.08  # layar kosong di antara dua caption
_SHORTEST = 0.4  # kata yang sangat cepat digabung agar caption tidak hanya berkedip
_EXTRA = 2  # kata tambahan terbanyak karena penggabungan itu
_MIN_VISIBLE = 0.1
_PUNCTUATION = ".,!?;:…\"“”„«»()[]"


@dataclass(frozen=True)
class CaptionStyle:
    """Isi caption.json. Nama field sama dengan kuncinya."""

    aktif: bool = False
    kata: int = 2
    ukuran: float = 5.6
    mendatar: float = 50.0
    tegak: float = 29.0
    warna: str = "FFFFFF"
    warna_tekan: str = "FFA767"
    cahaya: float = 100.0
    latar: float = 100.0
    huruf: str = "asli"
    tanda_baca: bool = False
    font: str | None = None  # lokasi dihitung dari folder proyek; None: Inter Bold

    def __post_init__(self) -> None:
        sb._check_bool("Aktif", self.aktif)
        sb._check_bool("Tanda baca", self.tanda_baca)
        sb._check_whole("Kata per caption", self.kata, 1, 6)
        sb._check_number("Ukuran huruf (persen tinggi video)", self.ukuran, 2, 12)
        sb._check_number("Posisi mendatar (persen)", self.mendatar, 25, 75)
        sb._check_number("Posisi tegak (persen)", self.tegak, 8, 92)
        sb._check_number("Cahaya", self.cahaya, 0, 100)
        sb._check_number("Latar", self.latar, 0, 100)
        sb._check_choice("Huruf", self.huruf, LETTERS)
        sb._check_optional_text("File font", self.font)
        for value in (self.warna, self.warna_tekan):
            if not isinstance(value, str) or not re.fullmatch(r"[0-9A-F]{6}", value):
                raise ValidationError(f"Warna tidak sah: {value} (contoh: FFA767)")


def load_style(folder: Path) -> CaptionStyle:
    file = folder / CAPTION_FILE
    try:
        data = json.loads(file.read_bytes())
    except FileNotFoundError:
        return CaptionStyle()
    except OSError as error:
        raise EditorError(f"Gagal membaca {file}: {error.strerror}") from error
    except (ValueError, RecursionError):
        raise ValidationError(f"File pengaturan caption rusak dan tidak diubah: {file}") from None
    if not isinstance(data, dict) or data.pop("versi", None) != _VERSION:
        raise ValidationError(f"{file} rusak atau dibuat oleh versi aplikasi yang berbeda.")
    sb._check_keys("caption", data, {item.name for item in fields(CaptionStyle)})
    return CaptionStyle(**data)


def save_style(folder: Path, style: CaptionStyle) -> None:
    file = folder / CAPTION_FILE
    data = {"versi": _VERSION, **asdict(style)}
    try:
        pj._write_safely(file, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())
    except OSError as error:
        raise EditorError(f"Gagal menyimpan {file}: {error.strerror}") from error


def font_file(project: pj.Project, style: CaptionStyle) -> Path:
    if style.font is None:
        return check_input_file(FONT_FILE)
    return check_input_file(project.path_of(style.font), FONT_EXTENSIONS)


# --- Pembagian kata -----------------------------------------------------------


def split_words(
    words: Sequence[sp.Word], start: float, length: float, style: CaptionStyle
) -> tuple[ca.Caption, ...]:
    """Caption satu klip, dengan waktu dihitung dari awal klip.

    Kata yang terpotong di tepi klip ikut bila sedikitnya setengahnya terdengar.
    """
    numbers = {id(word): number for number, word in enumerate(words, start=1)}
    heard = [
        word for word in words if start <= (word.mulai + word.selesai) / 2 < start + length
    ]
    groups: list[list[sp.Word]] = []
    phrases = _phrases(heard)
    for index, phrase in enumerate(phrases):
        following = phrases[index + 1][0].mulai if index + 1 < len(phrases) else math.inf
        groups += _groups(phrase, following, style.kata)
    # Kata yang hanya berisi tanda baca hilang setelah dibersihkan.
    ready = [
        (pieces, group[-1].selesai - start) for group in groups
        if (pieces := tuple(
            ca.Piece(text, max(word.mulai - start, 0.0), word.tekan, numbers[id(word)])
            for word in group if (text := _clean(word.teks, style))
        ))
    ]
    captions = []
    for index, (pieces, spoken) in enumerate(ready):
        end = min(spoken + _HOLD, length)
        if index + 1 < len(ready):
            following = ready[index + 1][0][0].mulai
            end = min(end, max(following - _BLINK, min(pieces[-1].mulai + _MIN_VISIBLE, following)))
        captions.append(ca.Caption(pieces, end))
    return tuple(item for item in captions if item.selesai - item.kata[-1].mulai >= 0.02)


def _phrases(words: Sequence[sp.Word]) -> list[list[sp.Word]]:
    """Pisahkan di awal kalimat, setelah tanda akhir kalimat, dan di jeda bicara."""
    result: list[list[sp.Word]] = []
    for word in words:
        last = result[-1][-1] if result else None
        if (
            last is None or word.baru or word.mulai - last.selesai > _PAUSE
            or last.teks.rstrip("\"”)").endswith((".", "!", "?", "…"))
        ):
            result.append([word])
        else:
            result[-1].append(word)
    return result


def _groups(phrase: Sequence[sp.Word], following: float, limit: int) -> list[list[sp.Word]]:
    """Bagi satu kalimat menurut jumlah kata; kata yang terlalu cepat digabung."""
    groups = [[phrase[0]]]
    for word in phrase[1:]:
        group = groups[-1]
        is_quick = word.mulai - group[0].mulai < _SHORTEST
        if len(group) < limit or (is_quick and len(group) < limit + _EXTRA):
            group.append(word)
        else:
            groups.append([word])
    if (
        len(groups) > 1 and following - groups[-1][0].mulai < _SHORTEST
        and len(groups[-2]) + len(groups[-1]) <= limit + _EXTRA
    ):
        rest = groups.pop()
        groups[-1] += rest
    return groups


def _clean(text: str, style: CaptionStyle) -> str:
    if not style.tanda_baca:
        text = text.strip(_PUNCTUATION)
    return {"asli": text, "kapital": text.upper(), "kecil": text.lower()}[style.huruf]


# --- Caption seluruh proyek ---------------------------------------------------


def shot_captions(project: pj.Project, style: CaptionStyle) -> list[tuple[ca.Caption, ...]]:
    """Caption tiap klip, urut sesuai susunan. Klip bisu atau tanpa ucapan kosong."""
    board = project.board
    book = sp.load_speech(project.folder)
    result = []
    for shot, frames in zip(board.shots, board.frame_counts()):
        words: tuple[sp.Word, ...] = ()
        if shot.sumber in book.sumber and not shot.bisu:
            words = sp.words_of(project, book, shot.sumber).kata
        length = float(frames / board.pengaturan.frame_rate)
        result.append(split_words(words, shot.mulai, length, style))
    return result


def make_scripts(project: pj.Project) -> tuple[list[str | None], Path | None]:
    """File ASS tiap klip (None: tanpa caption) dan font yang dipakai."""
    nothing: list[str | None] = [None] * len(project.board.shots)
    style = load_style(project.folder)
    if not style.aktif:
        return nothing, None
    shots = shot_captions(project, style)
    if not any(shots):
        return nothing, None
    file = font_file(project, style)
    font = ca.read_font(file)
    text = "".join(caption.teks for captions in shots for caption in captions)
    if missing := font.missing(ca._plain(text)):
        raise ValidationError(f"Font {file.name} tidak punya huruf: {missing[:20]}\n"
                              "Perbaiki katanya dengan perintah word, atau pakai font lain.")
    look = ca.Look(style.ukuran, style.mendatar, style.tegak, style.warna, style.warna_tekan,
                   style.cahaya, style.latar)
    settings = project.board.pengaturan
    return [
        ca.write_script(captions, look, font, settings.lebar, settings.tinggi)
        if captions else None
        for captions in shots
    ], file


def caption_print(project: pj.Project) -> str | None:
    """Sidik jari semua caption, untuk mengunci persetujuan. None bila tidak ada."""
    scripts, font = make_scripts(project)
    if font is None:
        return None
    data = json.dumps([scripts, pj.fingerprint(font)])
    return hashlib.sha256(data.encode()).hexdigest()
