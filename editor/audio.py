"""Pengolahan audio: ekstrak, ganti, musik latar, volume, dan normalisasi."""

from __future__ import annotations

from pathlib import Path

from .errors import ValidationError
from .ffmpeg import (
    AUDIO_CODEC_ARGS, AUDIO_RATE, probe_audio, probe_video, render, video_copy_args,
)
from .validation import PathLike, check_input_file, check_output_file, check_range

_EXTRACT_CODECS = {
    ".mp3": ("-c:a", "libmp3lame", "-b:a", "192k"),
    ".m4a": ("-c:a", "aac", "-b:a", "192k"),
    ".wav": ("-c:a", "pcm_s16le"),
    ".flac": ("-c:a", "flac"),
}


def extract_audio(source: PathLike, output: PathLike, overwrite: bool = False) -> Path:
    """Simpan audio dari video ke .mp3, .m4a, .wav, atau .flac."""
    media = check_input_file(source)
    target = check_output_file(output, [media], _EXTRACT_CODECS, overwrite)
    probe_audio(media)
    return render(
        ["-i", str(media), "-map", "0:a:0", "-vn",
         *_EXTRACT_CODECS[target.suffix.lower()]],
        target,
    )


def replace_audio(
    source: PathLike, audio: PathLike, output: PathLike, overwrite: bool = False
) -> Path:
    """Ganti audio video. Durasi hasil selalu mengikuti durasi video."""
    video, sound = check_input_file(source), check_input_file(audio)
    target = check_output_file(output, [video, sound], overwrite=overwrite)
    info = probe_video(video)
    probe_audio(sound)
    return render(
        [
            "-i", str(video), "-i", str(sound),
            "-map", f"0:{info.video_index}", "-map", "1:a:0", "-af", "apad",
            "-t", f"{info.duration:.6f}", *video_copy_args(info), *AUDIO_CODEC_ARGS,
        ],
        target,
    )


def add_background_music(
    source: PathLike,
    music: PathLike,
    output: PathLike,
    volume: float = 0.2,
    overwrite: bool = False,
) -> Path:
    """Campur musik latar ke video. Musik diulang bila lebih pendek dari video."""
    video, song = check_input_file(source), check_input_file(music)
    target = check_output_file(output, [video, song], overwrite=overwrite)
    level = check_range("Volume musik", volume, 0, 2)
    info = probe_video(video)
    probe_audio(song)

    graph = (
        f"[1:a:0]volume={level:g},aresample={AUDIO_RATE},"
        "aformat=channel_layouts=stereo[music]"
    )
    if info.has_audio:
        graph += (
            f";[0:a:0]aresample={AUDIO_RATE},aformat=channel_layouts=stereo,"
            "apad[voice];[voice][music]amix=inputs=2:normalize=0,"
            "alimiter=limit=0.95:level=false[audio]"
        )
    else:
        graph += ";[music]anull[audio]"
    return render(
        [
            "-i", str(video), "-stream_loop", "-1", "-i", str(song),
            "-filter_complex", graph,
            "-map", f"0:{info.video_index}", "-map", "[audio]",
            "-t", f"{info.duration:.6f}", *video_copy_args(info), *AUDIO_CODEC_ARGS,
        ],
        target,
    )


def change_volume(
    source: PathLike, output: PathLike, gain_db: float, overwrite: bool = False
) -> Path:
    """Naikkan atau turunkan volume dalam desibel."""
    gain = check_range("Perubahan volume (dB)", gain_db, -60, 30)
    return _filter_audio(source, output, f"volume={gain:g}dB", overwrite)


def normalize_audio(
    source: PathLike, output: PathLike, target_lufs: float = -14, overwrite: bool = False
) -> Path:
    """Samakan kenyaringan audio. -14 LUFS umum dipakai platform video."""
    loudness = check_range("Target LUFS", target_lufs, -70, -5)
    return _filter_audio(
        source, output, f"loudnorm=I={loudness:g}:TP=-1.5:LRA=11", overwrite
    )


def _filter_audio(
    source: PathLike, output: PathLike, audio_filter: str, overwrite: bool
) -> Path:
    video = check_input_file(source)
    target = check_output_file(output, [video], overwrite=overwrite)
    info = probe_video(video)
    if not info.has_audio:
        raise ValidationError(f"Video tidak memiliki audio: {video.name}")
    return render(
        ["-i", str(video), "-map", f"0:{info.video_index}", "-map", "0:a:0",
         "-af", audio_filter, *video_copy_args(info), *AUDIO_CODEC_ARGS],
        target,
    )
