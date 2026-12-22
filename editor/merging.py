"""Penggabungan beberapa video."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from .errors import ValidationError
from .ffmpeg import (
    AUDIO_CODEC_ARGS, AUDIO_RATE, VIDEO_CODEC_ARGS, MediaInfo, probe_video, render,
)
from .validation import PathLike, check_input_file, check_output_file

DEFAULT_FPS = 30.0
MAX_FPS = 120.0


def merge_videos(
    sources: Sequence[PathLike], output: PathLike, overwrite: bool = False
) -> Path:
    """Sambung video sesuai urutan.

    Ukuran dan fps mengikuti video pertama. Video dengan rasio berbeda diberi
    bingkai hitam, dan video tanpa audio diberi suara hening.
    """
    if len(sources) < 2:
        raise ValidationError("Penggabungan membutuhkan minimal dua video.")
    videos = [check_input_file(source) for source in sources]
    target = check_output_file(output, videos, overwrite=overwrite)
    infos = [probe_video(video) for video in videos]
    with_audio = any(info.has_audio for info in infos)

    inputs = [arg for video in videos for arg in ("-i", str(video))]
    maps = ["-map", "[video]"]
    if with_audio:
        maps += ["-map", "[audio]", *AUDIO_CODEC_ARGS]
    return render(
        [*inputs, "-filter_complex", _build_filter(infos, with_audio),
         *maps, *VIDEO_CODEC_ARGS],
        target,
    )


def _build_filter(infos: Sequence[MediaInfo], with_audio: bool) -> str:
    first = infos[0]
    width, height = max(first.width // 2 * 2, 2), max(first.height // 2 * 2, 2)
    fps = first.fps if 0 < first.fps <= MAX_FPS else DEFAULT_FPS

    chains, labels = [], []
    for index, info in enumerate(infos):
        chains.append(
            f"[{index}:{info.video_index}]scale=iw*sar:ih,setsar=1,"
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
            f"fps={fps:.6f},format=yuv420p[v{index}]"
        )
        labels.append(f"[v{index}]")
        if with_audio:
            chains.append(_audio_chain(index, info))
            labels.append(f"[a{index}]")
    chains.append(
        f"{''.join(labels)}concat=n={len(infos)}:v=1:a={int(with_audio)}[video]"
        + ("[audio]" if with_audio else "")
    )
    return ";".join(chains)


def _audio_chain(index: int, info: MediaInfo) -> str:
    if info.has_audio:
        return (
            f"[{index}:a:0]aresample={AUDIO_RATE},"
            f"aformat=sample_fmts=fltp:channel_layouts=stereo[a{index}]"
        )
    return (
        f"anullsrc=r={AUDIO_RATE}:cl=stereo,atrim=duration={info.duration:.6f},"
        f"aformat=sample_fmts=fltp[a{index}]"
    )
