"""Menyimpan, membuka, dan memeriksa proyek di komputer pengguna.

Isi folder proyek:
    proyek.json            storyboard; satu-satunya acuan render
    proyek.cadangan.json   satu versi sebelumnya
    cache/                 hasil sementara, boleh dihapus kapan saja
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path

from editor import ffmpeg
from editor.errors import EditorError, FFmpegError, ValidationError
from editor.validation import PathLike, check_input_file

from . import storyboard as sb

PROJECT_FILE = "proyek.json"
BACKUP_FILE = "proyek.cadangan.json"
CACHE_FOLDER = "cache"

LUT_EXTENSIONS = (".cube",)
SUBTITLE_EXTENSIONS = (".srt", ".vtt", ".ass", ".ssa")
VIDEO_EXTENSIONS = (
    ".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".wmv", ".flv", ".mpg",
    ".mpeg", ".ts", ".mts", ".m2ts", ".3gp", ".mxf",
)

OK, MISSING, CHANGED = "ada", "hilang", "berubah"

_HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}
_COMMON_RATES = (23.976, 24.0, 25.0, 29.97, 30.0, 50.0, 59.94, 60.0)
_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class VideoInfo:
    """Informasi video yang dibutuhkan editor proyek.

    Melengkapi ffmpeg.MediaInfo: duration di sini adalah akhir gambarnya, bukan
    durasi file. Pada banyak rekaman ponsel, audio lebih panjang daripada gambar.
    """

    index: int
    duration: float
    width: int
    height: int
    fps: float
    has_audio: bool
    is_seekable: bool
    color_transfer: str | None
    color_matrix: str | None

    @property
    def is_hdr(self) -> bool:
        return self.color_transfer in _HDR_TRANSFERS


@dataclass(frozen=True)
class Project:
    folder: Path
    board: sb.Storyboard
    saved: bytes  # isi proyek.json saat dibuka, untuk mendeteksi perubahan dari luar

    def path_of(self, location: str) -> Path:
        """Lokasi di proyek.json dihitung dari folder proyek."""
        return (self.folder / location).resolve()

    @property
    def cache(self) -> Path:
        return self.folder / CACHE_FOLDER


# --- Buat, buka, simpan -------------------------------------------------------


def create_project(
    folder: PathLike, name: str, videos: Iterable[PathLike]
) -> tuple[Project, list[str]]:
    """Buat proyek baru dari folder atau daftar video.

    Ukuran dan fps mengikuti video pertama. Kembalikan juga daftar peringatan
    tentang file di dalam folder yang dilewati karena tidak bisa dibaca.
    """
    target = Path(folder).expanduser().resolve()
    if (target / PROJECT_FILE).exists() or (target / BACKUP_FILE).exists():
        raise ValidationError(f"Folder ini sudah berisi proyek: {target}")
    if target.exists() and not target.is_dir():
        raise ValidationError(f"Bukan sebuah folder: {target}")

    warnings: list[str] = []
    board: sb.Storyboard | None = None
    for path, is_optional in _list_videos(videos):
        try:
            source, info = read_source(target, path)
            if board is None:
                board = sb.Storyboard(name, _default_settings(info))
        except EditorError as error:
            if not is_optional:
                raise
            warnings.append(f"{path.name} dilewati: {str(error).splitlines()[0]}")
            continue
        board, source_id = sb.add_source(board, source)
        board = sb.add_shot(board, source_id)
    if board is None:
        raise ValidationError("\n".join(["Tidak ada video yang bisa dipakai.", *warnings]))

    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise EditorError(f"Gagal membuat folder {target}: {error.strerror}") from error
    return save_project(Project(target, board, b""), board), warnings


def open_project(folder: PathLike) -> Project:
    """Buka proyek. Video yang hilang tidak menghalangi proyek dibuka."""
    path = Path(folder).expanduser().resolve()
    if path.name == PROJECT_FILE:
        path = path.parent
    file = path / PROJECT_FILE
    try:
        content = file.read_bytes()
    except FileNotFoundError:
        raise ValidationError(f"Proyek tidak ditemukan: {file}{_backup_hint(path)}") from None
    except OSError as error:
        raise EditorError(f"Gagal membaca {file}: {error.strerror}") from error
    try:
        board = sb.board_from_dict(json.loads(content.decode("utf-8-sig")))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ValidationError(
            f"File proyek rusak dan tidak diubah: {file}{_backup_hint(path)}"
        ) from None
    except ValidationError as error:
        raise ValidationError(
            f"File proyek tidak sah dan tidak diubah: {file}\n{error}{_backup_hint(path)}"
        ) from None
    return Project(path, board, content)


def save_project(project: Project, board: sb.Storyboard) -> Project:
    """Simpan storyboard baru. Bila gagal, proyek.json lama tetap utuh."""
    file = project.folder / PROJECT_FILE
    content = (
        json.dumps(sb.board_to_dict(board), ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    ).encode()
    try:
        current = file.read_bytes() if file.exists() else b""
        if current != project.saved:
            raise EditorError(
                "File proyek diubah oleh program lain, jadi perubahan ini tidak disimpan. "
                "Ulangi perintahnya."
            )
        if content == current:
            return replace(project, board=board)
        if current:
            _write_safely(project.folder / BACKUP_FILE, current)
        _write_safely(file, content)
    except OSError as error:
        raise EditorError(f"Gagal menyimpan {file}: {error.strerror}") from error
    return Project(project.folder, board, content)


def _write_safely(file: Path, content: bytes) -> None:
    temporary = file.with_name(f".{uuid.uuid4().hex}.partial")
    try:
        with temporary.open("xb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(file)
    finally:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)


def _backup_hint(folder: Path) -> str:
    if not (folder / BACKUP_FILE).is_file():
        return ""
    return f"\nVersi sebelumnya ada di {BACKUP_FILE}. Salin menjadi {PROJECT_FILE} untuk memakainya."


# --- Video dan file pendukung -------------------------------------------------


def fingerprint(path: Path) -> str:
    """Sidik jari cepat: ukuran serta 1 MB di awal, tengah, dan akhir file.

    File sampai 3 MB dibaca seluruhnya. Untuk file yang lebih besar, perubahan
    kecil di bagian lain tidak dijamin terdeteksi.
    """
    try:
        size = path.stat().st_size
        digest = hashlib.sha256(str(size).encode())
        with path.open("rb") as stream:
            if size <= 3 * _CHUNK:
                digest.update(stream.read())
            else:
                for position in (0, (size - _CHUNK) // 2, size - _CHUNK):
                    stream.seek(position)
                    digest.update(stream.read(_CHUNK))
    except OSError as error:
        raise EditorError(f"Gagal membaca {path}: {error.strerror}") from error
    return digest.hexdigest()


def inspect_video(path: Path) -> VideoInfo:
    """Baca informasi video, termasuk kapan gambarnya benar-benar berakhir."""
    media = ffmpeg.probe_video(path)
    data = ffprobe_json(path, "-show_format", "-show_streams")
    stream = next(item for item in data["streams"] if item["index"] == media.video_index)
    offset = _number(stream.get("start_time")) - _number(data["format"].get("start_time"))
    length = _number(stream.get("duration")) or _tag_duration(stream)
    # Bila lama gambar tidak tercatat, durasi file adalah perkiraan terbaik.
    # Kelebihannya, bila ada, ditolak oleh pemeriksaan jumlah frame saat render.
    end = min(offset + length, media.duration) if length else media.duration
    if media.width <= 0 or media.height <= 0:
        raise ValidationError(f"Ukuran video tidak diketahui: {path.name}")
    return VideoInfo(
        index=stream["index"],
        duration=math.floor(end * 1000 + 1e-6) / 1000,
        width=media.width,
        height=media.height,
        fps=media.fps,
        has_audio=media.has_audio,
        is_seekable=media.has_keyframe_index,
        color_transfer=stream.get("color_transfer"),
        color_matrix=stream.get("color_space"),
    )


def ffprobe_json(path: Path, *args: str) -> dict:
    """Jalankan FFprobe lewat pelaksana milik v0.1.0 dan baca hasil JSON-nya."""
    output = ffmpeg._run(
        [ffmpeg.find_tool("ffprobe"), "-v", "error", *args, "-of", "json", str(path)]
    )
    try:
        return json.loads(output)
    except json.JSONDecodeError as error:
        raise FFmpegError(f"Hasil FFprobe tidak terbaca untuk {path.name}") from error


def read_source(folder: Path, path: PathLike) -> tuple[sb.Source, VideoInfo]:
    """Baca sebuah video tanpa mengubahnya."""
    file = check_input_file(path)
    info = inspect_video(file)
    source = sb.Source(
        lokasi=to_location(folder, file),
        ukuran=file.stat().st_size,
        sidik_jari=fingerprint(file),
        durasi=info.duration,
    )
    return source, info


def to_location(folder: Path, path: Path) -> str:
    """Lokasi relatif, agar folder proyek dan videonya bisa dipindah bersama."""
    try:
        return Path(os.path.relpath(path, folder)).as_posix()
    except ValueError:  # Windows: beda drive
        return path.as_posix()


def add_video(
    project: Project,
    path: PathLike,
    start: float = 0.0,
    end: float | None = None,
    position: int | None = None,
) -> sb.Storyboard:
    """Daftarkan video lalu masukkan sebagai klip."""
    source, _ = read_source(project.folder, path)
    board, source_id = sb.add_source(project.board, source)
    return sb.add_shot(board, source_id, start, end, position)


def source_status(project: Project) -> dict[str, str]:
    """Status tiap video sumber: ada, hilang, atau berubah."""
    result = {}
    for source_id, source in project.board.sumber.items():
        path = project.path_of(source.lokasi)
        if not path.is_file():
            result[source_id] = MISSING
        elif path.stat().st_size != source.ukuran or fingerprint(path) != source.sidik_jari:
            result[source_id] = CHANGED
        else:
            result[source_id] = OK
    return result


def relink(
    project: Project, source_id: str, path: PathLike, accept_changed: bool = False
) -> sb.Storyboard:
    """Tunjuk lokasi baru sebuah video.

    Video dengan isi berbeda hanya diterima bila accept_changed. Titik potong
    lalu diperiksa terhadap durasi barunya, dan persetujuan lama gugur.
    """
    board = project.board
    old = board.sumber.get(source_id)
    if old is None:
        raise ValidationError(f"Video tidak ditemukan di proyek: {source_id}")
    new, _ = read_source(project.folder, path)
    if (new.sidik_jari, new.ukuran) == (old.sidik_jari, old.ukuran):
        new = replace(old, lokasi=new.lokasi)
    elif not accept_changed:
        raise ValidationError(
            f"Isi {Path(path).name} berbeda dengan video {source_id} yang dipakai proyek. "
            "Pakai --isi-berubah bila memang ingin menggantinya."
        )
    else:
        board = replace(board, persetujuan=None)
    return replace(board, sumber={**board.sumber, source_id: new})


def assets_of(project: Project) -> dict[str, Path]:
    """File pendukung yang dipakai proyek. Error bila ada yang hilang."""
    settings = project.board.pengaturan
    wanted = {
        "lut": (settings.warna.lut, LUT_EXTENSIONS),
        "musik": (settings.musik.file, None),
        "subtitle": (settings.subtitle, SUBTITLE_EXTENSIONS),
    }
    return {
        name: check_input_file(project.path_of(location), extensions)
        for name, (location, extensions) in wanted.items()
        if location is not None
    }


def asset_prints(project: Project) -> dict[str, str]:
    """Sidik jari file pendukung dan caption, untuk mengunci persetujuan dan cache."""
    from . import captions  # di sini, karena captions memakai modul ini

    prints = {name: fingerprint(path) for name, path in assets_of(project).items()}
    caption = captions.caption_print(project)
    # Tanpa caption hasilnya sama seperti dulu, jadi persetujuan lama tetap berlaku.
    return prints if caption is None else {**prints, "caption": caption}


def _list_videos(videos: Iterable[PathLike]) -> list[tuple[Path, bool]]:
    """Pasangan (file, boleh dilewati). Isi folder diurutkan menurut nama."""
    result: list[tuple[Path, bool]] = []
    for item in videos:
        path = Path(item).expanduser()
        if path.is_dir():
            found = [
                file for file in path.iterdir()
                if file.suffix.lower() in VIDEO_EXTENSIONS
                and not file.name.startswith(".") and file.is_file()
            ]
            result += [(file, True) for file in sorted(found, key=_natural_order)]
        else:
            result.append((path, False))
    return result


def _natural_order(path: Path) -> list[tuple[int, int, str]]:
    # klip2 berada sebelum klip10.
    return [
        (0, int(part), "") if part.isdecimal() else (1, 0, part)
        for part in re.split(r"(\d+)", path.name.lower()) if part
    ]


def _default_settings(info: VideoInfo) -> sb.Settings:
    fps = info.fps if 1 <= info.fps <= 120 else 30.0
    nearest = min(_COMMON_RATES, key=lambda rate: abs(rate - fps))
    if abs(nearest - fps) < 0.01 * nearest:  # ponsel sering mencatat 59.97 atau 30.01
        fps = nearest
    return sb.Settings(
        lebar=info.width // 2 * 2, tinggi=info.height // 2 * 2, fps=round(fps, 3)
    )


def _tag_duration(stream: dict) -> float:
    """Durasi stream Matroska, misalnya "00:00:04.004000000"."""
    for name, value in stream.get("tags", {}).items():
        if name.upper().startswith("DURATION"):
            hours, _, rest = str(value).partition(":")
            minutes, _, seconds = rest.partition(":")
            return _number(hours) * 3600 + _number(minutes) * 60 + _number(seconds)
    return 0.0


def _number(value: object) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0
