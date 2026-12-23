"""Merender storyboard menjadi video.

Gambar tiap klip di-encode tepat satu kali ke file segmen di cache, lalu semua
segmen disambung tanpa encode ulang. Audio segmen disimpan tanpa kompresi dan
baru di-encode saat penyambungan.

Status sukses dari FFmpeg tidak dianggap cukup. Setiap hasil di-decode penuh
dan diperiksa sebelum menggantikan file lama.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import re
import shutil
import tempfile
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path

from editor import ffmpeg, subtitle
from editor.color import PRESETS
from editor.errors import EditorError, FFmpegError, ValidationError
from editor.ffmpeg import AUDIO_CODEC_ARGS, AUDIO_RATE, VIDEO_CODEC_ARGS
from editor.validation import PathLike, check_output_file

from . import captions
from . import project as pj
from . import storyboard as sb

PREVIEW_FILE = "pratinjau.mp4"
MAX_SAMPLE = 6  # detik, contoh caption bergerak
PREVIEW_SHORT_SIDE = 540
MAX_AUDIO_DRIFT = 0.05  # detik
MAX_AUDIO_GAP = 0.01

# Naikkan bila cara render berubah, agar segmen lama di cache tidak dipakai lagi.
_CACHE_VERSION = 1
_CACHE_NAME = re.compile(r"[0-9a-f]{40}\.(mov|json)|\.[0-9a-f]{32}\.(partial|periksa)\.mov")

_PREVIEW_CODEC_ARGS = (
    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28", "-pix_fmt", "yuv420p",
)
# stitchable: header semua segmen dibuat seragam agar bisa disambung apa adanya.
_SEGMENT_ARGS = (
    "-x264-params", "stitchable=1",
    "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
    "-c:a", "pcm_s16le", "-ar", str(AUDIO_RATE),
)
_STEREO = f"aresample={AUDIO_RATE},aformat=sample_fmts=fltp:channel_layouts=stereo"
_TAG_BT709 = "setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709"
_BURN_CAPTION = "subtitles=filename=caption.ass:fontsdir=font"
_TO_BT709 = f"scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,{_TAG_BT709}"

Report = Callable[[str], None]


@dataclass(frozen=True)
class _Job:
    """Satu klip yang siap dirender."""

    shot: sb.Shot
    path: Path
    info: pj.VideoInfo
    frames: int
    offset: int  # frame pertama klip ini di dalam video akhir
    fade_in: int  # dalam frame
    fade_out: int
    caption: str | None = None  # isi file ASS klip ini
    font: Path | None = None

    @property
    def is_silent(self) -> bool:
        return self.shot.bisu or not self.info.has_audio


@dataclass(frozen=True)
class _Segment:
    path: Path
    hashes: list[str]


# --- Perintah utama -----------------------------------------------------------


def check_project(project: pj.Project) -> None:
    """Pastikan proyek bisa dirender, tanpa merender apa pun."""
    board = project.board
    sb.check_renderable(board)
    problems = [
        f"Video {source_id} {status}: {board.sumber[source_id].lokasi}"
        for source_id, status in pj.source_status(project).items()
        if status != pj.OK and any(shot.sumber == source_id for shot in board.shots)
    ]
    if problems:
        raise ValidationError("\n".join([*problems, "Tunjuk videonya dengan perintah relink."]))
    assets = pj.assets_of(project)
    if "subtitle" in assets:
        subtitle._check_content(assets["subtitle"])
    if "musik" in assets:
        ffmpeg.probe_audio(assets["musik"])
    jobs = _jobs(project)
    if any(job.caption for job in jobs) and not _has_filter("subtitles"):
        raise ValidationError(
            "FFmpeg di komputer ini tidak punya libass, yang dibutuhkan caption. "
            "Pasang FFmpeg versi lengkap, atau matikan captionnya."
        )
    if any(job.info.is_hdr for job in jobs) and not _has_filter("zscale"):
        raise ValidationError(
            "Ada video HDR, tetapi FFmpeg di komputer ini tidak punya filter zscale "
            "untuk mengubahnya ke SDR. Pasang FFmpeg versi lengkap."
        )


def render_final(
    project: pj.Project, output: PathLike, overwrite: bool = False, report: Report = print
) -> Path:
    """Render hasil akhir. Ditolak bila storyboard belum disetujui atau berubah."""
    target = check_output_file(output, _protected_files(project), overwrite=overwrite)
    check_project(project)
    if not sb.is_approved(project.board, pj.asset_prints(project)):
        raise ValidationError(
            "Storyboard belum disetujui atau sudah berubah sejak disetujui. "
            "Periksa dengan show atau preview, lalu jalankan approve."
        )
    return _render(project, target, VIDEO_CODEC_ARGS, report)


def render_preview(project: pj.Project, report: Report = print) -> Path:
    """Render cepat resolusi 540p. Tidak pernah dipakai untuk hasil akhir."""
    check_project(project)
    return _render(
        replace(project, board=_small_board(project.board)), project.folder / PREVIEW_FILE,
        _PREVIEW_CODEC_ARGS, report,
    )


def render_caption_sample(
    project: pj.Project, shot_id: str, time: float, output: Path, end: float | None = None
) -> Path:
    """Contoh caption 540p dari sebuah klip: satu gambar, atau video bisu sampai end.

    Waktu dihitung dari awal klip. Fade tidak ikut, agar tulisannya selalu terlihat.
    """
    board = _small_board(project.board)
    counts, rate = board.frame_counts(), board.pengaturan.frame_rate
    index = board.find(shot_id)
    if not math.isfinite(time) or not 0 <= time * rate <= counts[index]:
        raise ValidationError(f"Waktu {time} di luar klip {shot_id}.")
    shot, number = board.shots[index], min(int(time * rate), counts[index] - 1)
    frames = 1
    if end is not None:
        if not time < end <= time + MAX_SAMPLE:
            raise ValidationError(f"Contoh paling lama {MAX_SAMPLE} detik.")
        frames = max(min(round(end * rate), counts[index]) - number, 1)
    alone = replace(project, board=replace(board, shots=(shot,)))
    job = _jobs(alone)[0]
    assets = pj.assets_of(project)
    source, cut, lead = _clip_input(job, float(shot.mulai + number / rate), float(frames / rate) + 1)
    # Klip dibaca mulai dari gambar yang diminta; waktu captionnya lalu disesuaikan.
    plain = replace(job, caption=None, fade_in=0, fade_out=0, offset=sum(counts[:index]) + number)
    filters = _picture_filters(board.pengaturan, plain, assets)
    with tempfile.TemporaryDirectory() as folder:
        workspace = Path(folder)
        _copy_assets(assets, workspace)
        if job.caption is not None:
            _copy_caption(job, workspace)
            filters += f",setpts=N+{number},{_BURN_CAPTION},setpts=N"
        return ffmpeg.render([
            *source, "-filter_complex",
            f"[0:{job.info.index}]trim=start={cut - lead:.6f},setpts=PTS-{cut:.6f}/TB,{filters}",
            "-frames:v", str(frames),
            *(("-update", "1", "-q:v", "3") if end is None else
              ("-an", *_PREVIEW_CODEC_ARGS, "-movflags", "+faststart")),
        ], output, cwd=workspace)


def _small_board(board: sb.Storyboard) -> sb.Storyboard:
    settings = board.pengaturan
    ratio = min(PREVIEW_SHORT_SIDE / min(settings.lebar, settings.tinggi), 1)
    return sb.change_settings(
        board,
        lebar=max(round(settings.lebar * ratio / 2) * 2, 64),
        tinggi=max(round(settings.tinggi * ratio / 2) * 2, 64),
    )


def clean_cache(project: pj.Project) -> int:
    """Hapus file cache buatan aplikasi dan kembalikan jumlah byte yang dibebaskan."""
    freed = 0
    if not project.cache.is_dir():
        return freed
    try:
        for file in project.cache.iterdir():
            if _CACHE_NAME.fullmatch(file.name) and file.is_file():
                size = file.stat().st_size
                file.unlink()
                freed += size
        with contextlib.suppress(OSError):  # masih berisi file lain milik pengguna
            project.cache.rmdir()
    except OSError as error:
        raise EditorError(f"Gagal membersihkan cache: {error}") from error
    return freed


# --- Alur render --------------------------------------------------------------


def _render(
    project: pj.Project, target: Path, codec: Sequence[str], report: Report
) -> Path:
    settings = project.board.pengaturan
    assets, prints = pj.assets_of(project), pj.asset_prints(project)
    jobs = _jobs(project)
    keys = [_cache_key(project, job, codec, prints) for job in jobs]
    try:
        project.cache.mkdir(exist_ok=True)
        cached = [_load_segment(project.cache, key) for key in keys]
        missing = sum(job.frames for job, item in zip(jobs, cached) if item is None)
        _check_disk(project.cache, target, settings, missing, sum(job.frames for job in jobs))
        with tempfile.TemporaryDirectory() as folder:
            workspace = Path(folder)
            _copy_assets(assets, workspace)
            segments = []
            for number, (job, key, segment) in enumerate(zip(jobs, keys, cached), start=1):
                name = f"Klip {number}/{len(jobs)} ({job.shot.id})"
                # Klip yang sama bisa muncul dua kali; yang kedua sudah ada di cache.
                segment = segment or _load_segment(project.cache, key)
                if segment is None:
                    report(f"{name}: merender {job.frames} frame")
                    segment = _render_segment(project, job, key, codec, assets, workspace)
                else:
                    report(f"{name}: memakai cache")
                segments.append(segment)
            report("Menyambung klip dan memeriksa hasil")
            _join(settings, jobs, segments, assets.get("musik"), target)
    except OSError as error:
        raise EditorError(f"Render gagal: {error}") from error
    return target


def _jobs(project: pj.Project) -> list[_Job]:
    board = project.board
    rate = board.pengaturan.frame_rate
    infos: dict[str, pj.VideoInfo] = {}
    scripts, font = captions.make_scripts(project)
    jobs, offset = [], 0
    for index, (shot, frames) in enumerate(zip(board.shots, board.frame_counts())):
        path = project.path_of(board.sumber[shot.sumber].lokasi)
        if shot.sumber not in infos:
            infos[shot.sumber] = pj.inspect_video(path)
        is_last = index == len(board.shots) - 1
        jobs.append(_Job(
            shot, path, infos[shot.sumber], frames, offset,
            fade_in=round(board.pengaturan.fade_awal * rate) if index == 0 else 0,
            fade_out=round(board.pengaturan.fade_akhir * rate) if is_last else 0,
            caption=scripts[index], font=font if scripts[index] else None,
        ))
        offset += frames
    return jobs


def _render_segment(
    project: pj.Project, job: _Job, key: str, codec: Sequence[str],
    assets: dict[str, Path], workspace: Path,
) -> _Segment:
    settings = project.board.pengaturan
    rate = settings.frame_rate
    length = float(job.frames / rate) + 1  # cadangan 1 detik
    source, cut, lead = _clip_input(job, job.shot.mulai, length)
    graph = (
        f"[0:{job.info.index}]trim=start={cut - lead:.6f}:end={cut + length:.6f},"
        f"setpts=PTS-{cut:.6f}/TB,{_picture_filters(settings, job, assets)}[video];"
        + _sound_filters(job, rate, f"atrim=start={cut:.6f}:end={cut + length:.6f},"
                                    f"asetpts=PTS-{cut:.6f}/TB,")
    )
    if job.caption is not None:
        _copy_caption(job, workspace)
    segment = project.cache / f"{key}.mov"
    hashes = _render_checked(
        [
            "-xerror", *source, "-filter_complex", graph, "-map", "[video]", "-map", "[audio]",
            "-frames:v", str(job.frames), *codec, *_SEGMENT_ARGS,
            "-video_track_timescale", str(_timescale(rate)),
        ],
        segment, job.frames, rate, cwd=workspace,
        name=f"Klip {job.shot.id} dari {job.path.name}",
    )
    pj._write_safely(
        segment.with_suffix(".json"),
        json.dumps({"isi": pj.fingerprint(segment), "frame": hashes}).encode(),
    )
    return _Segment(segment, hashes)


def _clip_input(job: _Job, start: float, length: float) -> tuple[list[str], float, float]:
    """Argumen input FFmpeg, titik potong di dalam input itu, dan lebihan di depannya."""
    # Gambar dibaca sedikit lebih awal, sebab titik potong bisa jatuh di antara dua
    # frame. Frame yang sedang tayang saat itu ikut dipakai sebagai frame pertama.
    lead = min(start, 2 / max(job.info.fps, 1) + 0.01)
    if job.info.is_seekable:
        return ["-ss", f"{start - lead:.6f}", "-t", f"{lead + length:.6f}",
                "-i", str(job.path)], lead, lead
    # Tanpa indeks keyframe, lompatan cepat bisa meleset. Baca dari awal.
    return ["-i", str(job.path)], start, lead


def _join(
    settings: sb.Settings, jobs: Sequence[_Job], segments: Sequence[_Segment],
    music: Path | None, target: Path,
) -> None:
    rate = settings.frame_rate
    frames = sum(job.frames for job in jobs)
    is_silent = music is None and all(job.is_silent for job in jobs)
    # Nama segmen hanya berisi angka heksadesimal, jadi aman ditulis di daftar ini.
    playlist = segments[0].path.with_name(f".{uuid.uuid4().hex}.partial.txt")
    inputs = ["-f", "concat", "-i", str(playlist)]
    if music is not None:
        inputs += ["-stream_loop", "-1", "-i", str(music)]
    try:
        playlist.write_text("".join(f"file '{item.path.name}'\n" for item in segments), "ascii")
        _render_checked(
            [
                "-xerror", *inputs,
                "-filter_complex", _mix_filters(settings, frames, music is not None, is_silent),
                "-map", "0:v:0", "-map", "[audio]", "-c:v", "copy", *AUDIO_CODEC_ARGS,
                "-video_track_timescale", str(_timescale(rate)),
                *(() if target.suffix.lower() == ".mkv" else ("-movflags", "+faststart")),
            ],
            target, frames, rate, name="Hasil akhir",
            expected=[value for item in segments for value in item.hashes],
        )
    finally:
        with contextlib.suppress(OSError):
            playlist.unlink(missing_ok=True)


# --- Filter -------------------------------------------------------------------


def _picture_filters(settings: sb.Settings, job: _Job, assets: dict[str, Path]) -> str:
    info, rate = job.info, settings.frame_rate
    size = f"{settings.lebar}:{settings.tinggi}"
    is_cropped = settings.bingkai == "penuh"
    # Frame terakhir boleh diperpanjang sedikit untuk selisih pembulatan. Kalau
    # gambarnya kurang lebih banyak dari itu, jumlah frame tidak cukup dan ditolak.
    spare = 2 + math.ceil(2 * rate / max(info.fps, 1))
    parts = [
        f"fps=fps={rate}:start_time=0",
        f"tpad=stop_mode=clone:stop={spare}",
        "scale=iw*sar:ih,setsar=1",
        f"scale={size}:force_divisible_by=2:force_original_aspect_ratio="
        + ("increase" if is_cropped else "decrease"),
        _normalize_color(info),
    ]
    if is_cropped:
        parts.append(f"crop={size}")
    elif settings.bingkai == "tepi-buram":
        parts.append(
            f"split[depan][belakang];[belakang]scale={size}:force_original_aspect_ratio=increase,"
            f"crop={size},gblur=sigma={max(min(settings.lebar, settings.tinggi) / 40, 2):g}[buram];"
            "[buram][depan]overlay=(W-w)/2:(H-h)/2:shortest=1"
        )
    else:
        parts.append(f"pad={size}:(ow-iw)/2:(oh-ih)/2")
    if settings.warna.preset != "netral":
        parts += [PRESETS[settings.warna.preset].to_filter(), _TO_BT709]
    if "lut" in assets:
        parts += ["format=gbrp,lut3d=file=grade.cube", _TO_BT709]
    if "subtitle" in assets:
        # Waktu subtitle mengikuti video akhir, bukan klip ini.
        name = f"subtitle{assets['subtitle'].suffix.lower()}"
        parts.append(f"setpts=N+{job.offset},subtitles=filename={name},setpts=N")
    if job.caption is not None:
        parts.append(_BURN_CAPTION)
    if job.fade_in:
        parts.append(f"fade=t=in:s=0:n={job.fade_in}")
    if job.fade_out:
        parts.append(f"fade=t=out:s={job.frames - job.fade_out}:n={job.fade_out}")
    return ",".join([*parts, "setsar=1", "format=yuv420p"])


def _normalize_color(info: pj.VideoInfo) -> str:
    """Seragamkan ke BT.709 SDR, agar segmen dari kamera berbeda bisa disambung."""
    if info.is_hdr:
        return (
            f"zscale=tin={info.color_transfer}:pin=bt2020:min=bt2020nc:t=linear:npl=100,"
            "format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
            f"zscale=t=bt709:m=bt709:r=tv,format=yuv420p,{_TAG_BT709}"
        )
    # Tanpa keterangan, video HD lazimnya BT.709, sedangkan FFmpeg menganggap BT.601.
    is_untagged = info.color_matrix in (None, "unknown", "unspecified")
    matrix = "bt709" if is_untagged and min(info.width, info.height) >= 720 else "auto"
    return f"scale=in_color_matrix={matrix}:out_color_matrix=bt709:out_range=tv,format=yuv420p,{_TAG_BT709}"


def _sound_filters(job: _Job, rate: Fraction, trim: str) -> str:
    samples = _samples(job.frames, rate)
    if job.is_silent:
        source = f"anullsrc=r={AUDIO_RATE}:cl=stereo"
    else:
        # async mengisi jeda atau awal audio yang terlambat dengan hening.
        source = (
            f"[0:a:0]{trim}aresample={AUDIO_RATE}:async=1:first_pts=0,{_STEREO},"
            f"volume={job.shot.volume_db:g}dB,apad=whole_len={samples}"
        )
    return f"{source},atrim=end_sample={samples}[audio]"


def _mix_filters(settings: sb.Settings, frames: int, has_music: bool, is_silent: bool) -> str:
    seconds = float(frames / settings.frame_rate)
    samples = _samples(frames, settings.frame_rate)
    graph = f"[0:a:0]{_STEREO},apad=whole_len={samples},atrim=end_sample={samples}"
    if has_music:
        graph += (
            f"[suara];[1:a:0]volume={settings.musik.volume:g},{_STEREO}[musik];"
            "[suara][musik]amix=inputs=2:duration=first:normalize=0,"
            "alimiter=limit=0.95:level=false"
        )
    if settings.target_lufs is not None and not is_silent:
        # loudnorm salah menghitung waktu sekitar 3 detik terakhir, sehingga audio
        # terlambat sampai 0,1 detik. asetpts menghitung ulang waktunya dari jumlah sampel.
        graph += (
            f",loudnorm=I={settings.target_lufs:g}:TP=-1.5:LRA=11,"
            f"asetpts=N/SR/TB,aresample={AUDIO_RATE}"
        )
    if settings.fade_awal:
        graph += f",afade=t=in:d={settings.fade_awal:g}"
    if settings.fade_akhir:
        graph += f",afade=t=out:st={seconds - settings.fade_akhir:.6f}:d={settings.fade_akhir:g}"
    return f"{graph},apad=whole_len={samples},atrim=end_sample={samples}[audio]"


# --- Pemeriksaan hasil --------------------------------------------------------


def _render_checked(
    args: Sequence[str], output: Path, frames: int, rate: Fraction, name: str,
    cwd: Path | None = None, expected: list[str] | None = None,
) -> list[str]:
    """Render ke file calon, periksa, lalu baru menggantikan output."""
    candidate = output.with_name(f".{uuid.uuid4().hex}.periksa{output.suffix}")
    try:
        ffmpeg.render(args, candidate, cwd=cwd)
        hashes = verify_video(candidate, frames, rate, name)
        if expected is not None and hashes != expected:
            raise FFmpegError(
                f"{name}: gambar setelah disambung tidak sama dengan klipnya, jadi tidak "
                "disimpan. Jalankan clean lalu ulangi."
            )
        candidate.replace(output)
    except FFmpegError as error:
        if name in str(error):
            raise
        raise FFmpegError(f"{name} gagal dirender.\n{error}") from error
    finally:
        with contextlib.suppress(OSError):
            candidate.unlink(missing_ok=True)
    return hashes


def verify_video(path: Path, frames: int, rate: Fraction, name: str = "Video") -> list[str]:
    """Decode seluruh file dan cocokkan dengan yang diharapkan.

    Memeriksa jumlah frame, jarak antarframe, jeda audio, dan selisih panjang
    audio dengan gambar. Kembalikan sidik jari setiap gambar, sesuai urutan tayang.
    """
    output = ffmpeg._run([
        ffmpeg.find_tool("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "error", "-xerror",
        "-i", str(path), "-map", "0:v:0", "-map", "0:a:0", "-enc_time_base", "-1",
        "-c:v", "rawvideo", "-c:a", "pcm_s16le", "-f", "framecrc", "-",
    ])
    units: dict[str, Fraction] = {}
    pictures: list[tuple[float, str]] = []
    sound_start, sound_end, sound_gap = math.inf, 0.0, 0.0
    for line in output.splitlines():
        if match := re.match(r"#tb (\d+): (\d+)/(\d+)", line):
            units[match[1]] = Fraction(int(match[2]), int(match[3]))
        elif not line.startswith("#"):
            stream, _, pts, length, _, checksum, *_ = (item.strip() for item in line.split(","))
            time = float(int(pts) * units[stream])
            if stream == "0":
                pictures.append((time, checksum))
            else:
                if sound_start == math.inf:
                    sound_start = sound_end = time
                sound_gap = max(sound_gap, abs(time - sound_end))
                sound_end = time + float(int(length) * units[stream])

    def fail(reason: str) -> None:
        raise FFmpegError(f"{name} tidak lolos pemeriksaan, jadi tidak disimpan: {reason}")

    if len(pictures) != frames:
        fail(f"jumlah frame {len(pictures)}, seharusnya {frames}. Video sumber mungkin rusak.")
    # Pada .mkv, gambar dan audio bergeser bersama sekitar 0,02 dtk. Yang penting
    # adalah posisinya terhadap satu sama lain.
    begin = pictures[0][0]
    if abs(begin) > MAX_AUDIO_DRIFT:
        fail(f"gambar baru mulai di {begin:.3f} dtk.")
    for index, (time, _) in enumerate(pictures):
        expected = begin + float(index / rate)
        if abs(time - expected) > 0.002:
            fail(f"frame {index + 1} tayang di {time:.3f} dtk, bukan {expected:.3f} dtk.")
    drift = sound_end - begin - float(frames / rate)
    if abs(drift) > MAX_AUDIO_DRIFT or abs(sound_start - begin) > MAX_AUDIO_DRIFT:
        fail(f"panjang audio berbeda {drift:+.3f} dtk dari gambar.")
    if sound_gap > MAX_AUDIO_GAP:
        fail(f"ada jeda {sound_gap:.3f} dtk di tengah audio.")
    return [checksum for _, checksum in pictures]


# --- Cache dan disk -----------------------------------------------------------


def _cache_key(
    project: pj.Project, job: _Job, codec: Sequence[str], prints: dict[str, str]
) -> str:
    """Semua hal yang memengaruhi isi segmen. Urutan klip tidak termasuk,
    kecuali bila ada subtitle atau fade. Tanpa caption, kuncinya sama seperti dulu."""
    settings = project.board.pengaturan
    source = project.board.sumber[job.shot.sumber]
    data = [
        _CACHE_VERSION, ffmpeg.tool_version("ffmpeg"), *codec, *_SEGMENT_ARGS,
        source.sidik_jari, source.ukuran, job.shot.mulai, job.frames, job.shot.volume_db,
        job.shot.bisu, settings.lebar, settings.tinggi, str(settings.frame_rate),
        settings.bingkai, PRESETS[settings.warna.preset].to_filter(), prints.get("lut"),
        prints.get("subtitle"), job.offset if "subtitle" in prints else None,
        job.fade_in, job.fade_out,
    ]
    if job.caption is not None and job.font is not None:
        data += [job.caption, pj.fingerprint(job.font)]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()[:40]


def _load_segment(cache: Path, key: str) -> _Segment | None:
    """Segmen dari cache, atau None bila belum ada atau isinya sudah berubah."""
    segment = cache / f"{key}.mov"
    try:
        data = json.loads(segment.with_suffix(".json").read_bytes())
        if data["isi"] == pj.fingerprint(segment):
            return _Segment(segment, data["frame"])
    except (OSError, EditorError, ValueError, KeyError, TypeError):
        pass
    return None


def _check_disk(
    cache: Path, target: Path, settings: sb.Settings, missing: int, total: int
) -> None:
    """Tolak lebih awal bila ruang disk jelas tidak cukup (perkiraan kasar)."""
    per_frame = settings.lebar * settings.tinggi / 32  # sekitar 0,25 bit per piksel
    per_frame += AUDIO_RATE * 4 / float(settings.frame_rate)
    folder = next(parent for parent in target.parents if parent.exists())
    needs = {cache: missing * per_frame, folder: total * per_frame}
    if cache.stat().st_dev == folder.stat().st_dev:
        needs = {folder: sum(needs.values())}
    for place, needed in needs.items():
        free = shutil.disk_usage(place).free
        if free < needed:
            raise EditorError(
                f"Ruang disk di {place} tidak cukup: perkiraan kebutuhan "
                f"{needed / 1e6:.0f} MB, tersedia {free / 1e6:.0f} MB."
            )


# --- Pembantu -----------------------------------------------------------------


def _copy_assets(assets: dict[str, Path], workspace: Path) -> None:
    # Nama sederhana, karena filter FFmpeg salah membaca path bertanda khusus.
    if "lut" in assets:
        shutil.copyfile(assets["lut"], workspace / "grade.cube")
    if "subtitle" in assets:
        file = assets["subtitle"]
        shutil.copyfile(file, workspace / f"subtitle{file.suffix.lower()}")


def _copy_caption(job: _Job, workspace: Path) -> None:
    assert job.caption is not None and job.font is not None
    fonts = workspace / "font"
    fonts.mkdir(exist_ok=True)
    shutil.copyfile(job.font, fonts / f"huruf{job.font.suffix.lower()}")
    (workspace / "caption.ass").write_text(job.caption, "utf-8")


def _protected_files(project: pj.Project) -> list[Path]:
    """File yang tidak boleh ditimpa hasil render, walaupun memakai --overwrite."""
    settings = project.board.pengaturan
    locations = [source.lokasi for source in project.board.sumber.values()]
    locations += [settings.warna.lut, settings.musik.file, settings.subtitle, pj.PROJECT_FILE]
    paths = [project.path_of(location) for location in locations if location is not None]
    return [path for path in paths if path.exists()]


def _has_filter(name: str) -> bool:
    output = ffmpeg._run([ffmpeg.find_tool("ffmpeg"), "-hide_banner", "-filters"])
    return any(line.split()[1:2] == [name] for line in output.splitlines())


def _samples(frames: int, rate: Fraction) -> int:
    return round(frames * AUDIO_RATE / rate)


def _timescale(rate: Fraction) -> int:
    """Satuan waktu yang bisa mencatat setiap frame dengan tepat."""
    return rate.numerator if rate.numerator >= 10000 else rate.numerator * 1000
