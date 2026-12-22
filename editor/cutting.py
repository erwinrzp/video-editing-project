"""Pemotongan video."""

from __future__ import annotations

from pathlib import Path

from .errors import ValidationError
from .ffmpeg import (
    AUDIO_CODEC_ARGS, EVEN_SIZE_FILTER, VIDEO_CODEC_ARGS, probe_video, render,
)
from .validation import PathLike, check_input_file, check_output_file, parse_time


def cut_video(
    source: PathLike,
    output: PathLike,
    start: str | float = 0,
    end: str | float | None = None,
    overwrite: bool = False,
) -> Path:
    """Ambil bagian video dari start sampai end (default: sampai akhir)."""
    video = check_input_file(source)
    target = check_output_file(output, [video], overwrite=overwrite)
    info = probe_video(video)

    start_seconds = parse_time(start)
    end_seconds = info.duration if end is None else parse_time(end)
    if start_seconds >= info.duration:
        raise ValidationError(
            f"Waktu mulai ({start_seconds:g} dtk) melewati durasi video "
            f"({info.duration:.2f} dtk)."
        )
    if end_seconds <= start_seconds:
        raise ValidationError("Waktu akhir harus lebih besar dari waktu mulai.")
    length = min(end_seconds, info.duration) - start_seconds

    # Lompatan cepat (-ss sebelum -i) bisa melewati seluruh gambar pada format
    # tanpa indeks keyframe seperti TS/MTS. Untuk format itu, -ss dipasang
    # setelah -i: video dibaca dari awal, lebih lambat tetapi selalu tepat.
    seek = ["-ss", f"{start_seconds:.6f}"]
    source_args = ["-i", str(video)]
    source_args = seek + source_args if info.has_keyframe_index else source_args + seek
    # Bila audio sumber sudah habis, isi dengan hening agar treknya tidak hilang.
    audio_filter = ["-af", "apad"] if info.has_audio else []

    # Encode ulang supaya potongan tepat, tidak bergeser ke keyframe terdekat.
    return render(
        [
            *source_args, "-t", f"{length:.6f}",
            "-map", f"0:{info.video_index}", "-map", "0:a:0?",
            "-vf", EVEN_SIZE_FILTER, *audio_filter, *VIDEO_CODEC_ARGS, *AUDIO_CODEC_ARGS,
        ],
        target,
    )
