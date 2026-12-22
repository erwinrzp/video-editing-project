"""Entry point command line untuk AI Video Editing Engine."""

from __future__ import annotations

import argparse
import signal
import sys
from collections.abc import Sequence
from dataclasses import replace

from editor import __version__, audio, color, cutting, ffmpeg, merging, subtitle
from editor.errors import EditorError
from editor.validation import check_input_file

COLOR_OPTIONS = ("brightness", "contrast", "saturation", "gamma", "temperature")


def run_check(args: argparse.Namespace) -> None:
    for tool in ("ffmpeg", "ffprobe"):
        print(ffmpeg.tool_version(tool))


def run_info(args: argparse.Namespace) -> None:
    info = ffmpeg.probe(check_input_file(args.input))
    print(f"Durasi : {info.duration:.2f} detik")
    if info.has_video:
        print(f"Video  : {info.width}x{info.height}, {info.fps:.2f} fps, {info.video_codec}")
    else:
        print("Video  : tidak ada")
    print(f"Audio  : {'ada' if info.has_audio else 'tidak ada'}")


def run_cut(args: argparse.Namespace):
    return cutting.cut_video(args.input, args.output, args.start, args.end, args.overwrite)


def run_merge(args: argparse.Namespace):
    return merging.merge_videos(args.inputs, args.output, args.overwrite)


def run_subtitle(args: argparse.Namespace):
    return subtitle.burn_subtitle(
        args.input, args.subtitle, args.output, args.font_size, args.overwrite
    )


def run_extract(args: argparse.Namespace):
    return audio.extract_audio(args.input, args.output, args.overwrite)


def run_replace(args: argparse.Namespace):
    return audio.replace_audio(args.input, args.audio, args.output, args.overwrite)


def run_music(args: argparse.Namespace):
    return audio.add_background_music(
        args.input, args.music, args.output, args.volume, args.overwrite
    )


def run_volume(args: argparse.Namespace):
    return audio.change_volume(args.input, args.output, args.db, args.overwrite)


def run_normalize(args: argparse.Namespace):
    return audio.normalize_audio(args.input, args.output, args.lufs, args.overwrite)


def run_color(args: argparse.Namespace):
    changes = {
        name: getattr(args, name)
        for name in COLOR_OPTIONS
        if getattr(args, name) is not None
    }
    settings = replace(color.PRESETS[args.preset], **changes)
    return color.grade_color(args.input, args.output, settings, args.lut, args.overwrite)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AI Video Editing Engine")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True, metavar="perintah")

    commands.add_parser("check", help="periksa FFmpeg").set_defaults(run=run_check)

    info = commands.add_parser("info", help="tampilkan informasi file media")
    info.add_argument("input")
    info.set_defaults(run=run_info)

    cut = _add_command(commands, "cut", "potong video", run_cut)
    cut.add_argument("input")
    cut.add_argument("--start", default="0", help="waktu mulai, misalnya 5 atau 00:00:05")
    cut.add_argument("--end", help="waktu akhir (default: akhir video)")

    merge = _add_command(commands, "merge", "gabungkan beberapa video", run_merge)
    merge.add_argument("inputs", nargs="+")

    subs = _add_command(commands, "subtitle", "tempelkan subtitle ke video", run_subtitle)
    subs.add_argument("input")
    subs.add_argument("subtitle", help="file .srt, .vtt, .ass, atau .ssa")
    subs.add_argument("--font-size", type=float)

    sound = commands.add_parser("audio", help="olah audio")
    actions = sound.add_subparsers(dest="action", required=True, metavar="aksi")

    extract = _add_command(actions, "extract", "simpan audio dari video", run_extract)
    extract.add_argument("input")

    swap = _add_command(actions, "replace", "ganti audio video", run_replace)
    swap.add_argument("input")
    swap.add_argument("audio")

    music = _add_command(actions, "music", "tambahkan musik latar", run_music)
    music.add_argument("input")
    music.add_argument("music")
    music.add_argument("--volume", type=float, default=0.2, help="0 sampai 2 (default: 0.2)")

    volume = _add_command(actions, "volume", "ubah volume", run_volume)
    volume.add_argument("input")
    volume.add_argument("--db", type=float, required=True, help="misalnya 5 atau -5")

    normalize = _add_command(actions, "normalize", "samakan kenyaringan", run_normalize)
    normalize.add_argument("input")
    normalize.add_argument("--lufs", type=float, default=-14, help="default: -14")

    grade = _add_command(commands, "color", "color grading", run_color)
    grade.add_argument("input")
    grade.add_argument("--preset", choices=color.PRESETS, default="netral")
    for name in COLOR_OPTIONS:
        grade.add_argument(f"--{name}", type=float, help="mengganti nilai dari preset")
    grade.add_argument("--lut", help="file LUT .cube")
    return parser


def _add_command(commands, name: str, description: str, run) -> argparse.ArgumentParser:
    """Tambahkan perintah yang menghasilkan file output."""
    command = commands.add_parser(name, help=description, description=description)
    command.add_argument("-o", "--output", required=True, help="file hasil")
    command.add_argument("--overwrite", action="store_true", help="timpa file hasil")
    command.set_defaults(run=run)
    return command


class Stopped(BaseException):
    """Sinyal berhenti dari sistem. Bukan Exception, agar tidak tertangkap di tengah."""

    def __init__(self, number: int) -> None:
        self.exit_code = 128 + number


def handle_stop_signals() -> None:
    """Ubah SIGTERM dan SIGHUP menjadi exception.

    Dengan begitu subprocess menghentikan FFmpeg dan file sementara dihapus,
    sama seperti saat Ctrl+C.
    """
    def stop(number: int, frame: object) -> None:
        signal.signal(number, signal.SIG_IGN)  # jangan sela proses bersih-bersih
        raise Stopped(number)

    for name in ("SIGTERM", "SIGHUP"):
        number = getattr(signal, name, None)
        # SIGHUP yang sengaja diabaikan (nohup) dibiarkan.
        if number is not None and signal.getsignal(number) != signal.SIG_IGN:
            signal.signal(number, stop)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = args.run(args)
    except EditorError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Dibatalkan.", file=sys.stderr)
        return 130
    except Stopped as stopped:
        print("Dibatalkan.", file=sys.stderr)
        return stopped.exit_code
    if result is not None:
        print(f"Selesai: {result}")
    return 0


if __name__ == "__main__":
    handle_stop_signals()
    sys.exit(main())
