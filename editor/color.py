"""Color grading memakai preset, pengaturan manual, atau file LUT."""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .errors import EditorError
from .ffmpeg import (
    AUDIO_CODEC_ARGS, EVEN_SIZE_FILTER, VIDEO_CODEC_ARGS, probe_video, render,
)
from .validation import PathLike, check_input_file, check_output_file, check_range


@dataclass(frozen=True)
class ColorSettings:
    """Pengaturan warna. Nilai default berarti tidak ada perubahan."""

    brightness: float = 0.0
    contrast: float = 1.0
    saturation: float = 1.0
    gamma: float = 1.0
    temperature: float = 6500.0  # Kelvin; lebih kecil = lebih hangat

    def __post_init__(self) -> None:
        check_range("Brightness", self.brightness, -1, 1)
        check_range("Contrast", self.contrast, 0, 3)
        check_range("Saturation", self.saturation, 0, 3)
        check_range("Gamma", self.gamma, 0.1, 10)
        check_range("Temperature", self.temperature, 1000, 40000)

    def to_filter(self) -> str:
        parts = [
            f"eq=brightness={self.brightness:g}:contrast={self.contrast:g}"
            f":saturation={self.saturation:g}:gamma={self.gamma:g}"
        ]
        if self.temperature != 6500:
            parts.append(f"colortemperature=temperature={self.temperature:g}")
        return ",".join(parts)


# Tambahkan gaya baru cukup dengan menambah satu baris di sini.
PRESETS = {
    "netral": ColorSettings(),
    "sinematik": ColorSettings(contrast=1.12, saturation=0.88, gamma=0.95),
    "hangat": ColorSettings(saturation=1.08, temperature=5200),
    "dingin": ColorSettings(saturation=0.95, temperature=8200),
    "cerah": ColorSettings(brightness=0.03, contrast=1.08, saturation=1.35),
    "hitam-putih": ColorSettings(contrast=1.1, saturation=0),
}


def grade_color(
    source: PathLike,
    output: PathLike,
    settings: ColorSettings = PRESETS["netral"],
    lut: PathLike | None = None,
    overwrite: bool = False,
) -> Path:
    """Terapkan pengaturan warna, lalu LUT .cube bila diberikan."""
    video = check_input_file(source)
    lut_file = None if lut is None else check_input_file(lut, (".cube",))
    inputs = [video] if lut_file is None else [video, lut_file]
    target = check_output_file(output, inputs, overwrite=overwrite)
    info = probe_video(video)

    filters = [settings.to_filter()]
    try:
        with tempfile.TemporaryDirectory() as folder:
            if lut_file is not None:
                # Nama sederhana menghindari masalah path di dalam filter FFmpeg.
                shutil.copyfile(lut_file, Path(folder, "grade.cube"))
                filters.append("lut3d=file=grade.cube")
            filters.append(EVEN_SIZE_FILTER)
            return render(
                [
                    "-i", str(video),
                    "-map", f"0:{info.video_index}", "-map", "0:a:0?",
                    "-vf", ",".join(filters), *VIDEO_CODEC_ARGS, *AUDIO_CODEC_ARGS,
                ],
                target,
                cwd=Path(folder),
            )
    except OSError as error:
        raise EditorError(f"Gagal menyiapkan color grading: {error}") from error
