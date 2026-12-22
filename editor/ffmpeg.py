"""Satu-satunya tempat engine memanggil FFmpeg dan FFprobe."""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .errors import FFmpegError, ValidationError
from .validation import VIDEO_OUTPUT_EXTENSIONS

AUDIO_RATE = 48000

VIDEO_CODEC_ARGS = (
    "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
)
AUDIO_CODEC_ARGS = ("-c:a", "aac", "-b:a", "192k", "-ar", str(AUDIO_RATE))

# H.264 yuv420p mewajibkan lebar dan tinggi genap.
EVEN_SIZE_FILTER = "scale=trunc(iw/2)*2:trunc(ih/2)*2"

_COPYABLE_VIDEO_CODECS = ("h264", "hevc")

# Format yang punya indeks keyframe, sehingga aman dilompati dengan cepat.
_INDEXED_FORMATS = {"mp4", "matroska"}


@dataclass(frozen=True)
class MediaInfo:
    """Ringkasan isi sebuah file media."""

    duration: float
    video_index: int | None = None
    video_codec: str | None = None
    width: int = 0
    height: int = 0
    fps: float = 0.0
    has_audio: bool = False
    format_names: tuple[str, ...] = ()

    @property
    def has_video(self) -> bool:
        return self.video_index is not None

    @property
    def has_keyframe_index(self) -> bool:
        return not _INDEXED_FORMATS.isdisjoint(self.format_names)


def find_tool(name: str) -> str:
    """Cari program FFmpeg/FFprobe di PATH."""
    location = shutil.which(name)
    if location is None:
        raise FFmpegError(
            f"{name} tidak ditemukan. Instal FFmpeg dan pastikan ada di PATH."
        )
    return location


def tool_version(name: str) -> str:
    """Kembalikan baris versi dari FFmpeg atau FFprobe."""
    return _run([find_tool(name), "-version"]).splitlines()[0]


def probe(path: Path) -> MediaInfo:
    """Baca informasi media memakai FFprobe."""
    output = _run([
        find_tool("ffprobe"), "-v", "error", "-show_format", "-show_streams",
        "-of", "json", str(path),
    ])
    try:
        data = json.loads(output)
    except json.JSONDecodeError as error:
        raise FFmpegError(f"Hasil FFprobe tidak terbaca untuk {path.name}") from error

    streams = data.get("streams", [])
    # Gambar sampul pada file musik juga tercatat sebagai stream video.
    video = next(
        (
            stream for stream in streams
            if stream.get("codec_type") == "video"
            and not stream.get("disposition", {}).get("attached_pic")
        ),
        None,
    )
    has_audio = any(stream.get("codec_type") == "audio" for stream in streams)
    duration = _to_float(data.get("format", {}).get("duration"))
    if video is None:
        return MediaInfo(duration=duration, has_audio=has_audio)

    width, height = int(video.get("width", 0)), int(video.get("height", 0))
    if _rotation(video) % 180 == 90:  # video ponsel yang direkam tegak
        width, height = height, width
    return MediaInfo(
        duration=duration,
        video_index=video["index"],
        video_codec=video.get("codec_name"),
        width=width,
        height=height,
        fps=_to_fps(video.get("avg_frame_rate")) or _to_fps(video.get("r_frame_rate")),
        has_audio=has_audio,
        format_names=tuple(data.get("format", {}).get("format_name", "").split(",")),
    )


def probe_video(path: Path) -> MediaInfo:
    """Seperti probe(), tetapi menolak file tanpa video atau tanpa durasi."""
    info = probe(path)
    if not info.has_video:
        raise ValidationError(f"File tidak berisi video: {path.name}")
    if info.duration <= 0:
        raise ValidationError(f"Durasi video tidak diketahui: {path.name}")
    return info


def probe_audio(path: Path) -> MediaInfo:
    """Seperti probe(), tetapi menolak file tanpa audio."""
    info = probe(path)
    if not info.has_audio:
        raise ValidationError(f"File tidak berisi audio: {path.name}")
    return info


def video_copy_args(info: MediaInfo) -> tuple[str, ...]:
    """Salin video apa adanya bila bisa, agar kualitasnya tidak turun."""
    if info.video_codec in _COPYABLE_VIDEO_CODECS:
        return ("-c:v", "copy")
    return ("-vf", EVEN_SIZE_FILTER, *VIDEO_CODEC_ARGS)


def render(args: Sequence[str], output: Path, cwd: Path | None = None) -> Path:
    """Jalankan FFmpeg dan simpan hasilnya ke output.

    Hasil ditulis ke file sementara dulu. Bila render gagal, tidak ada file
    setengah jadi dan file output lama tetap utuh. Output video yang ternyata
    tidak berisi gambar juga dianggap gagal.
    """
    ffmpeg = find_tool("ffmpeg")
    temporary = output.with_name(f".{uuid.uuid4().hex}.partial{output.suffix}")
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        _run(
            [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
             *args, str(temporary)],
            cwd=cwd,
        )
        if not temporary.is_file() or temporary.stat().st_size == 0:
            raise FFmpegError("FFmpeg selesai tetapi tidak menghasilkan file.")
        if output.suffix.lower() in VIDEO_OUTPUT_EXTENSIONS and not _has_picture(temporary):
            raise FFmpegError(
                "Hasil render tidak berisi gambar, jadi tidak disimpan. "
                "Periksa rentang waktu dan file sumbernya."
            )
        temporary.replace(output)
    except OSError as error:
        raise FFmpegError(f"Gagal menulis {output}: {error.strerror}") from error
    finally:
        # Gagal membersihkan tidak boleh menutupi error yang sebenarnya.
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)
    return output


def _has_picture(path: Path) -> bool:
    """Periksa adanya minimal satu paket video, bukan sekadar trek kosong."""
    ffprobe = find_tool("ffprobe")
    try:
        packets = _run([
            ffprobe, "-v", "error", "-select_streams", "v:0",
            "-read_intervals", "%+#1", "-show_entries", "packet=size",
            "-of", "csv=p=0", str(path),
        ])
    except FFmpegError:  # tanpa satu pun gambar, sebagian format jadi tak terbaca
        return False
    return bool(packets.strip())


def _run(command: Sequence[str], cwd: Path | None = None) -> str:
    # Argumen dikirim sebagai daftar (tanpa shell), jadi nama file aman dipakai.
    try:
        result = subprocess.run(
            command, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )
    except OSError as error:
        raise FFmpegError(f"Gagal menjalankan {command[0]}: {error}") from error
    if result.returncode != 0:
        details = "\n".join(result.stderr.strip().splitlines()[-8:])
        raise FFmpegError(
            f"{Path(command[0]).stem} gagal (kode {result.returncode}):\n{details}"
        )
    return result.stdout


def _rotation(stream: dict) -> int:
    for side_data in stream.get("side_data_list", []):
        if "rotation" in side_data:
            return int(_to_float(side_data["rotation"]))
    return 0


def _to_float(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _to_fps(value: str | None) -> float:
    numerator, _, denominator = (value or "").partition("/")
    bottom = _to_float(denominator or 1)
    return _to_float(numerator) / bottom if bottom else 0.0
