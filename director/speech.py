"""Ucapan per kata: transkripsi lokal dengan whisper.cpp, dan koreksi oleh pengguna.

whisper.cpp adalah program terpisah seperti FFmpeg, dan modelnya file di komputer
pengguna. Modul ini tidak mengunduh atau mengirim apa pun.

Waktu kata dihitung dari awal VIDEO SUMBER, bukan dari susunan klip. Jadi memotong
atau memindah klip tidak membutuhkan transkripsi ulang.
"""

from __future__ import annotations

import array
import json
import math
import re
import shutil
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from editor import ffmpeg
from editor.errors import EditorError, FFmpegError, ValidationError
from editor.validation import PathLike

from . import project as pj

SPEECH_FILE = "ucapan.json"
BACKUP_FILE = "ucapan.cadangan.json"
MODEL_FOLDER = Path(__file__).resolve().parents[1] / "models"
MODEL_FILE = "ggml-large-v3-turbo-q5_0.bin"
DOUBTFUL = 0.5  # kata dengan keyakinan di bawah ini ditandai untuk diperiksa
MAX_TEXT = 200

_VERSION = 1
_RATE = 16000
_STEP = 0.01  # detik per nilai kenyaringan
_MIN_WORD = 0.06
# Penanda waktu whisper.cpp tepat di akhir kata, tetapi awal kata yang diturunkan
# darinya terlalu cepat. Nilai berikut diukur pada rekaman bahasa Indonesia.
_LATE_START = 0.08
_PAUSE_NEAR = 0.12  # jeda yang mulai sedekat ini dengan akhir kata sebelumnya
_MIN_PAUSE = 0.04
_LONG_PAUSE = 0.2  # hening sepanjang ini pasti jeda, di mana pun letaknya
_NEARBY = 3.0  # detik di kiri dan kanan kata untuk menilai batas hening
_NOTHING = -90.0  # dB; hening mutlak
_QUIET_BELOW = 18.0  # dB di bawah bagian yang keras
_SILENT = -38.0  # dB; rekaman yang bagian kerasnya di bawah ini dianggap tanpa ucapan

Report = Callable[[str], None]


@dataclass(frozen=True)
class Word:
    teks: str
    mulai: float
    selesai: float
    yakin: float  # 0 sampai 1; kata yang diperbaiki pengguna bernilai 1
    tekan: bool = False  # ditekankan di caption
    baru: bool = False  # awal kalimat; caption baru dimulai di sini


@dataclass(frozen=True)
class Speech:
    """Ucapan satu video sumber."""

    sidik_jari: str  # isi video saat ditranskripsi
    model: str
    bahasa: str
    kata: tuple[Word, ...] = ()
    dikoreksi: bool = False


@dataclass(frozen=True)
class SpeechBook:
    """Isi ucapan.json."""

    sumber: Mapping[str, Speech] = field(default_factory=dict)
    saved: bytes = b""  # isi file saat dibuka, untuk mendeteksi perubahan dari luar


# --- Simpan dan buka ----------------------------------------------------------


def load_speech(folder: Path) -> SpeechBook:
    file = folder / SPEECH_FILE
    try:
        content = file.read_bytes()
    except FileNotFoundError:
        return SpeechBook()
    except OSError as error:
        raise EditorError(f"Gagal membaca {file}: {error.strerror}") from error
    try:
        data = json.loads(content)
        if data["versi"] != _VERSION:
            raise ValidationError(f"{file} dibuat oleh versi aplikasi yang berbeda.")
        return SpeechBook({
            str(source_id): Speech(
                str(item["sidik_jari"]), str(item["model"]), str(item["bahasa"]),
                _check_words([Word(**word) for word in item["kata"]]),
                bool(item["dikoreksi"]),
            )
            for source_id, item in data["sumber"].items()
        }, content)
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError) as error:
        raise ValidationError(f"File ucapan rusak dan tidak diubah: {file}{_hint(folder)}") from error


def save_speech(folder: Path, book: SpeechBook) -> SpeechBook:
    """Simpan ucapan. Bila gagal, file lama tetap utuh; satu versi sebelumnya disimpan."""
    file = folder / SPEECH_FILE
    data = {"versi": _VERSION, "sumber": {key: asdict(item) for key, item in book.sumber.items()}}
    content = (json.dumps(data, ensure_ascii=False, allow_nan=False, indent=1) + "\n").encode()
    try:
        current = file.read_bytes() if file.exists() else b""
        if current != book.saved:
            raise EditorError("Ucapan diubah oleh program lain, jadi perubahan ini tidak "
                              "disimpan. Ulangi perintahnya.")
        if content != current:
            if current:
                pj._write_safely(folder / BACKUP_FILE, current)
            pj._write_safely(file, content)
    except OSError as error:
        raise EditorError(f"Gagal menyimpan {file}: {error.strerror}") from error
    return SpeechBook(book.sumber, content)


def _hint(folder: Path) -> str:
    if not (folder / BACKUP_FILE).is_file():
        return ""
    return f"\nVersi sebelumnya ada di {BACKUP_FILE}. Salin menjadi {SPEECH_FILE} untuk memakainya."


def _check_words(words: Sequence[Word]) -> tuple[Word, ...]:
    """Kata harus berisi, berurutan, dan tidak bertumpuk."""
    before = 0.0
    for word in words:
        numbers = (word.mulai, word.selesai, word.yakin)
        if not all(isinstance(n, (int, float)) and math.isfinite(n) for n in numbers):
            raise ValidationError(f"Waktu kata tidak sah: {word.teks!r}")
        if type(word.tekan) is not bool or type(word.baru) is not bool:
            raise ValidationError(f"Tanda kata tidak sah: {word.teks!r}")
        if not isinstance(word.teks, str) or not word.teks.strip():
            raise ValidationError("Ada kata yang kosong.")
        if word.mulai < before - 1e-6 or word.selesai <= word.mulai:
            raise ValidationError(
                f"Waktu kata \"{word.teks}\" ({word.mulai:.2f} - {word.selesai:.2f} dtk) terbalik "
                "atau bertumpuk dengan kata lain."
            )
        before = word.selesai
    return tuple(words)


# --- Transkripsi --------------------------------------------------------------


def find_program() -> str:
    """whisper-cli di PATH, atau yang ditaruh di folder models/."""
    found = shutil.which("whisper-cli") or shutil.which("whisper-cli", path=str(MODEL_FOLDER))
    if found is None:
        raise ValidationError(
            "whisper-cli tidak ditemukan. Pasang whisper.cpp (petunjuknya di README, bagian "
            f"Ucapan), atau taruh programnya di {MODEL_FOLDER}."
        )
    return found


def find_model(path: PathLike | None = None) -> Path:
    file = Path(path).expanduser().resolve() if path else MODEL_FOLDER / MODEL_FILE
    if not file.is_file():
        raise ValidationError(f"Model ucapan tidak ditemukan: {file}\n"
                              "Unduh satu kali sesuai petunjuk di README, bagian Ucapan.")
    _preset(file)
    return file


def _preset(model: Path) -> str:
    """Nama model untuk penanda waktu, misalnya large.v3.turbo dari nama filenya."""
    match = re.fullmatch(
        r"ggml-((?:tiny|base|small|medium)(?:\.en)?|large-v[123](?:-turbo)?)(?:-q\d_\w+)?\.bin",
        model.name,
    )
    if match is None:
        raise ValidationError(f"Nama file model tidak dikenal: {model.name}. Pakai nama aslinya, "
                              f"misalnya {MODEL_FILE}.")
    return match[1].replace("-", ".")


def transcribe_project(
    project: pj.Project, wanted: Sequence[str] = (), model: PathLike | None = None,
    language: str = "id", again: bool = False, report: Report = print,
) -> tuple[SpeechBook, list[str]]:
    """Transkripsi video di proyek. Tiap video langsung disimpan setelah selesai.

    Video yang sudah punya ucapan dilewati. Dengan again, hasil lama diganti,
    termasuk koreksi pengguna (versi sebelumnya ada di file cadangan).
    """
    if not re.fullmatch(r"[a-z]{2,3}", language):
        raise ValidationError(f"Kode bahasa tidak sah: {language} (contoh: id, en)")
    unknown = [source_id for source_id in wanted if source_id not in project.board.sumber]
    if unknown:
        raise ValidationError(f"Video tidak ditemukan di proyek: {', '.join(unknown)}")
    program, file = find_program(), find_model(model)
    book = load_speech(project.folder)
    status = pj.source_status(project)
    warnings: list[str] = []
    is_useful = False
    for source_id, source in project.board.sumber.items():
        if wanted and source_id not in wanted:
            continue
        name = f"{source_id} ({Path(source.lokasi).name})"
        if status[source_id] != pj.OK:
            warnings.append(f"{name} dilewati: video {status[source_id]}")
            continue
        old = book.sumber.get(source_id)
        if old is not None and not again:
            if old.sidik_jari == source.sidik_jari:
                is_useful = True
                report(f"{name}: sudah ada, {len(old.kata)} kata")
            else:
                warnings.append(f"{name} dilewati: isi videonya sudah diganti. "
                                "Pakai --ulang untuk mentranskripsi lagi.")
            continue
        report(f"{name}: mentranskripsi {source.durasi:.1f} dtk")
        try:
            words = transcribe_video(project.path_of(source.lokasi), program, file, language)
        except EditorError as error:
            warnings.append(f"{name} dilewati: {str(error).splitlines()[0]}")
            continue
        report(f"{name}: {len(words)} kata" if words else f"{name}: tidak ada ucapan")
        speech = Speech(source.sidik_jari, file.name, language, words)
        book = save_speech(
            project.folder, replace(book, sumber={**book.sumber, source_id: speech})
        )
        is_useful = True
    if warnings and not is_useful:
        raise ValidationError("\n".join(["Tidak ada video yang bisa ditranskripsi.", *warnings]))
    return book, warnings


def transcribe_video(
    path: Path, program: str, model: Path, language: str = "id"
) -> tuple[Word, ...]:
    """Kata beserta waktunya. Video hanya dibaca."""
    info = pj.inspect_video(path)
    if not info.has_audio:
        return ()
    try:
        with tempfile.TemporaryDirectory() as folder:
            sound = Path(folder) / "suara.wav"
            samples = Path(folder) / "suara.raw"
            # Audio diluruskan ke waktu video, sama seperti pada analisis jeda.
            ffmpeg._run([
                ffmpeg.find_tool("ffmpeg"), "-nostdin", "-loglevel", "error", "-i", str(path),
                "-filter_complex",
                f"[0:a:0]aresample={_RATE}:async=1:first_pts=0,"
                "aformat=sample_fmts=s16:channel_layouts=mono,asplit[a][b]",
                "-map", "[a]", str(sound), "-map", "[b]", "-f", "s16le", str(samples),
            ])
            levels = _levels(samples.read_bytes())
            # Pada rekaman hening, Whisper mengarang kalimat seperti "Terima kasih".
            if _loud(levels) < _SILENT:
                return ()
            result = Path(folder) / "hasil"
            # Penanda waktu -dtw tidak bekerja bersama flash attention, jadi harus dimatikan.
            ffmpeg._run([
                program, "-m", str(model), "-l", language, "-dtw", _preset(model), "-nfa",
                "-ojf", "-of", str(result), "-np", "-f", str(sound),
            ])
            data = json.loads(result.with_suffix(".json").read_text("utf-8", "replace"))
    except OSError as error:
        raise EditorError(f"Gagal mentranskripsi {path.name}: {error}") from error
    except (ValueError, RecursionError):
        raise FFmpegError("Hasil whisper.cpp tidak terbaca.") from None
    return align_words(read_words(data), levels, info.duration)


def read_words(data: Any) -> list[Word]:
    """Gabungkan potongan kata dari JSON whisper.cpp.

    Waktu mulai diisi akhir potongan sebelumnya; align_words yang memperbaikinya.
    """
    words: list[Word] = []
    before = 0.0
    try:
        for segment in data["transcription"]:
            tokens = [token for token in segment["tokens"]
                      if not token["text"].startswith("[_") and token["text"].strip()]
            line = "".join(token["text"] for token in tokens).strip()
            is_sound = re.fullmatch(r"[\[(*♪].*[\])*♪]|[^\w]*", line)  # misalnya "[Musik]"
            is_first = True
            for token in tokens:
                text, end = token["text"], float(token["t_dtw"]) / 100
                if end < 0:
                    raise FFmpegError("whisper.cpp tidak memberi waktu per kata. "
                                      "Pasang versi yang lebih baru.")
                end = max(end, before)
                has_letter = re.search(r"\w", text) is not None
                if is_sound:
                    pass
                elif has_letter and (text[0].isspace() or is_first or not words):
                    words.append(Word(text.strip(), before, end, float(token["p"]), baru=is_first))
                    is_first = False
                elif words and not is_first:
                    last = words[-1]
                    words[-1] = Word(
                        last.teks + text.strip(), last.mulai, end if has_letter else last.selesai,
                        min(last.yakin, float(token["p"])) if has_letter else last.yakin,
                        baru=last.baru,
                    )
                before = end
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise FFmpegError("Hasil whisper.cpp tidak terbaca.") from error
    return words


def align_words(
    words: Sequence[Word], levels: Sequence[float], duration: float
) -> tuple[Word, ...]:
    """Tepatkan awal kata memakai suaranya, dan buang kata di bagian hening."""
    result: list[Word] = []
    before = 0.0
    for word in words:
        end = min(word.selesai, duration)
        limit = end - _MIN_WORD
        # Batas hening dihitung di sekitar kata, karena keras suara tiap orang berbeda.
        nearby = levels[max(0, int((end - _NEARBY) / _STEP)):int((end + _NEARBY) / _STEP)]
        start = _after_pause(levels, _quiet_level(nearby), word.mulai, limit)
        if start is None:
            start = min(word.mulai + _LATE_START, limit)
        start = max(start, before)
        if end - start < _MIN_WORD / 2:  # beberapa kata berbagi satu penanda waktu
            end = start + _MIN_WORD
        span = levels[int(start / _STEP):math.ceil(end / _STEP)]
        if end > duration or not span or max(span) < _SILENT:
            continue
        result.append(replace(word, mulai=round(start, 3), selesai=round(end, 3),
                              yakin=round(word.yakin, 3)))
        before = result[-1].selesai
    return _check_words(result)


def _after_pause(
    levels: Sequence[float], quiet: float, start: float, limit: float
) -> float | None:
    """Akhir jeda sebelum kata, atau None bila suaranya menyambung.

    Hening pendek hanya dianggap jeda bila dekat dengan kata sebelumnya, karena di
    tengah kata pun ada hening singkat (misalnya sebelum bunyi p, t, dan k).
    """
    found = None
    index, last = int(start / _STEP), min(int(limit / _STEP), len(levels))
    while index < last:
        if levels[index] >= quiet:
            index += 1
            continue
        begin = index
        while index < last and levels[index] < quiet:
            index += 1
        length = (index - begin) * _STEP + 1e-9
        is_near = begin * _STEP - start <= _PAUSE_NEAR
        if length >= _LONG_PAUSE or (is_near and length >= _MIN_PAUSE):
            found = index * _STEP
    return found


def _levels(samples: bytes) -> list[float]:
    """Kenyaringan (dB) setiap 0,01 detik dari audio 16 bit."""
    values = array.array("h", samples[:len(samples) // 2 * 2])
    if sys.byteorder == "big":
        values.byteswap()
    size = round(_RATE * _STEP)
    return [
        20 * math.log10(math.sqrt(sum(value * value for value in part) / size) / 32768 + 1e-6)
        for part in (values[at:at + size] for at in range(0, len(values) - size + 1, size))
    ]


def _loud(levels: Sequence[float]) -> float:
    return sorted(levels)[int(0.95 * (len(levels) - 1))] if levels else -120.0


def _quiet_level(levels: Sequence[float]) -> float:
    """Batas hening. Dinaikkan bila latarnya bising, agar jeda tetap terbaca."""
    # Hening mutlak (peredam derau ponsel) tidak menggambarkan derau latarnya.
    heard = sorted(level for level in levels if level > _NOTHING)
    if not heard:
        return _NOTHING
    loud, floor = heard[int(0.95 * (len(heard) - 1))], heard[int(0.05 * (len(heard) - 1))]
    return max(loud - _QUIET_BELOW, floor + 0.4 * (loud - floor))


# --- Koreksi oleh pengguna ----------------------------------------------------


def words_of(project: pj.Project, book: SpeechBook, source_id: str) -> Speech:
    """Ucapan satu video, selama isi videonya masih sama."""
    if source_id not in project.board.sumber:
        raise ValidationError(f"Video tidak ditemukan di proyek: {source_id}")
    speech = book.sumber.get(source_id)
    if speech is None:
        raise ValidationError(f"{source_id} belum ditranskripsi. Jalankan perintah transcribe.")
    if speech.sidik_jari != project.board.sumber[source_id].sidik_jari:
        raise ValidationError(f"Isi video {source_id} sudah diganti, jadi waktu katanya tidak "
                              "berlaku. Jalankan transcribe dengan --ulang.")
    return speech


def edit_words(
    speech: Speech, first: int, last: int | None = None, text: str | None = None,
    start: float | None = None, end: float | None = None, duration: float = math.inf,
    emphasis: bool | None = None, opens: bool | None = None,
) -> Speech:
    """Ganti kata nomor first sampai last (mulai dari 1) dengan teks dan waktu baru.

    Teks kosong menghapusnya. Beberapa kata dibagi menurut panjang hurufnya, jadi
    cara yang sama dipakai untuk memecah, menggabung, atau menambah kata.
    """
    last = first if last is None else last
    count = len(speech.kata)
    if not 1 <= first <= last <= count:
        raise ValidationError(f"Nomor kata harus 1 sampai {count}." if count
                              else "Video ini tidak punya kata.")
    if text is None and start is None and emphasis is None and opens is None and end is None:
        raise ValidationError("Isi teks, waktu, atau tanda yang baru.")
    chosen = speech.kata[first - 1:last]
    begin = chosen[0].mulai if start is None else start
    finish = chosen[-1].selesai if end is None else end
    if text is None:
        new = list(chosen)
        if start is not None or end is not None:
            if len(chosen) > 1:
                raise ValidationError("Waktu diubah satu kata setiap kali, atau sertakan teksnya.")
            new = [replace(chosen[0], mulai=begin, selesai=finish)]
    else:
        text = "".join(char if char.isprintable() else " " for char in text)
        if len(text) > MAX_TEXT:
            raise ValidationError(f"Teks terlalu panjang (maksimal {MAX_TEXT} huruf).")
        new = _spread(text.split(), begin, finish)
    is_marked = all(word.tekan for word in chosen) if emphasis is None else emphasis
    if text is not None or emphasis is not None:
        new = [replace(word, tekan=is_marked) for word in new]
    if new:
        new[0] = replace(new[0], baru=chosen[0].baru if opens is None else opens)
    if new and finish > duration:
        raise ValidationError(f"Waktu selesai melewati akhir video ({duration:.2f} dtk).")
    words = _check_words([*speech.kata[:first - 1], *new, *speech.kata[last:]])
    return replace(speech, kata=words, dikoreksi=True)


def _spread(texts: Sequence[str], start: float, end: float) -> list[Word]:
    if texts and end - start < _MIN_WORD / 2 * len(texts):
        raise ValidationError("Rentang waktunya terlalu pendek untuk kata sebanyak itu.")
    total, done, words = sum(map(len, texts)), 0, []
    for text in texts:
        begin = start + (end - start) * done / total
        done += len(text)
        words.append(Word(text, round(begin, 3),
                          round(start + (end - start) * done / total, 3), 1.0))
    return words
