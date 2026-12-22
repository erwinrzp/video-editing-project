"""Penempelan subtitle permanen (burn-in) ke video."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from .errors import EditorError, ValidationError
from .ffmpeg import (
    AUDIO_CODEC_ARGS, EVEN_SIZE_FILTER, VIDEO_CODEC_ARGS, probe_video, render,
)
from .validation import PathLike, check_input_file, check_output_file, check_range

# Penanda yang pasti ada pada file subtitle yang berisi dialog.
_REQUIRED_MARKERS = {
    ".srt": "-->", ".vtt": "-->", ".ass": "Dialogue:", ".ssa": "Dialogue:",
}


def burn_subtitle(
    source: PathLike,
    subtitle: PathLike,
    output: PathLike,
    font_size: float | None = None,
    overwrite: bool = False,
) -> Path:
    """Tempelkan subtitle (.srt, .vtt, .ass, .ssa) ke gambar video."""
    video = check_input_file(source)
    subtitle_file = check_input_file(subtitle, _REQUIRED_MARKERS)
    target = check_output_file(output, [video, subtitle_file], overwrite=overwrite)
    _check_content(subtitle_file)
    style = ""
    if font_size is not None:
        size = check_range("Ukuran font", font_size, 6, 100)
        style = f":force_style=FontSize={size:g}"
    info = probe_video(video)

    # Disalin dengan nama sederhana karena filter FFmpeg salah membaca path
    # yang berisi titik dua, koma, atau tanda kutip.
    try:
        with tempfile.TemporaryDirectory() as folder:
            name = f"subtitle{subtitle_file.suffix.lower()}"
            shutil.copyfile(subtitle_file, Path(folder, name))
            return render(
                [
                    "-i", str(video),
                    "-map", f"0:{info.video_index}", "-map", "0:a:0?",
                    "-vf", f"subtitles=filename={name}{style},{EVEN_SIZE_FILTER}",
                    *VIDEO_CODEC_ARGS, *AUDIO_CODEC_ARGS,
                ],
                target,
                cwd=Path(folder),
            )
    except OSError as error:
        raise EditorError(f"Gagal menyiapkan subtitle: {error}") from error


def _check_content(file: Path) -> None:
    try:
        text = file.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        raise ValidationError(f"Subtitle harus berformat UTF-8: {file.name}") from None
    except OSError as error:
        raise ValidationError(f"Subtitle tidak bisa dibaca: {error}") from error
    if _REQUIRED_MARKERS[file.suffix.lower()] not in text:
        raise ValidationError(f"Subtitle tidak berisi dialog yang valid: {file.name}")
