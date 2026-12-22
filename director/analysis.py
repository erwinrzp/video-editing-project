"""Analisis video lokal: adegan, kualitas gambar, dan jeda hening.

Semua pengukuran memakai filter FFmpeg di komputer pengguna, tanpa AI. Hasilnya
disimpan di cache per isi video, jadi setiap video hanya dianalisis satu kali.
"""

from __future__ import annotations

import hashlib
import json
import math
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from statistics import median

from editor import ffmpeg
from editor.errors import EditorError, FFmpegError, ValidationError
from editor.validation import check_range

from . import project as pj
from . import storyboard as sb
from .timeline import _has_filter, _normalize_color

MIN_SCENE = 1.0  # detik; adegan yang lebih pendek digabung ke tetangganya
LONG_SCENE = 8.0  # adegan panjang dibagi menjadi bagian sekitar ini
MIN_CLIP = 0.5
MIN_QUALITY = 25  # adegan di bawah nilai ini tidak dipakai penyusunan otomatis
SAME_PICTURE = 5  # jumlah bit berbeda (dari 64) yang masih dianggap gambar sama
# Video lebih panjang dari ini diperiksa lewat keyframe saja. Dari keyframe, gerakan
# kamera dan pergantian adegan tidak bisa dibedakan, jadi video hanya dibagi rata.
QUICK_ABOVE = 1800.0

# Hasil ukur pada rekaman ponsel: pergantian adegan 17-33, kamera bergerak < 2.
_CUT_SCORE = 8.0
_FROZEN_KEYFRAME = 0.05  # selisih antar-keyframe pada gambar yang benar-benar diam
_CUT_MARGIN = 0.15  # frame sedekat ini dengan pergantian adegan tidak diambil
_MIN_BLACK = 0.2
_MIN_PAUSE = 0.25
_SOUND_STEP = 0.05
_SNAP = 0.4  # jarak terjauh menggeser titik potong ke jeda hening
_CACHE_VERSION = 1

Report = Callable[[str], None]
Span = tuple[float, float]


@dataclass(frozen=True)
class Frame:
    """Satu frame contoh beserta hasil ukurnya."""

    waktu: float
    nilai: int  # 0-100
    gerak: float
    pola: int  # sidik jari 64 bit untuk mencari gambar yang mirip


@dataclass(frozen=True)
class Scene:
    mulai: float
    selesai: float
    nilai: int
    bersuara: bool
    lanjutan: bool  # bagian dari adegan panjang yang sama dengan sebelumnya
    wakil: tuple[Frame, ...]  # satu frame terbaik, atau dua bila banyak gerakan

    @property
    def durasi(self) -> float:
        return self.selesai - self.mulai


@dataclass(frozen=True)
class Analysis:
    adegan: tuple[Scene, ...]
    frame: tuple[Frame, ...]
    jeda: tuple[Span, ...]  # bagian hening
    cacat: tuple[Span, ...]  # bagian hitam atau beku
    cepat: bool  # hanya keyframe yang diperiksa, tanpa deteksi adegan
    rusak: bool  # sebagian gambar tidak bisa dibaca


def scene_label(source_id: str, index: int) -> str:
    """Nama adegan, misalnya V03-S2 untuk video 3 adegan 2."""
    return f"{source_id}-S{index + 1}"


# --- Analisis -----------------------------------------------------------------


def analyze_project(
    project: pj.Project, report: Report = print
) -> tuple[dict[str, Analysis], list[str]]:
    """Analisis semua video di proyek. Video bermasalah dilewati dengan peringatan."""
    for name in ("scdet", "blurdetect"):
        if not _has_filter(name):
            raise ValidationError(f"FFmpeg di komputer ini tidak punya filter {name}. "
                                  "Pasang FFmpeg 5.1 atau lebih baru.")
    results: dict[str, Analysis] = {}
    warnings: list[str] = []
    status = pj.source_status(project)
    for source_id, source in project.board.sumber.items():
        name = f"{source_id} ({Path(source.lokasi).name})"
        if status[source_id] != pj.OK:
            warnings.append(f"{name} dilewati: video {status[source_id]}")
            continue
        key = _cache_key(source)
        result = _load(project.cache, key)
        if result is None:
            report(f"{name}: menganalisis {source.durasi:.1f} dtk")
            try:
                result = analyze_video(project.path_of(source.lokasi))
            except EditorError as error:
                warnings.append(f"{name} dilewati: {str(error).splitlines()[0]}")
                continue
            _store(project.cache, key, result)
        else:
            report(f"{name}: memakai cache")
        if result.rusak:
            warnings.append(f"{name}: ada bagian gambar yang rusak")
        results[source_id] = result
    if not results:
        raise ValidationError("\n".join(["Tidak ada video yang bisa dianalisis.", *warnings]))
    return results, warnings


def load_results(project: pj.Project) -> dict[str, Analysis]:
    """Hasil analisis yang sudah ada di cache, tanpa menganalisis apa pun."""
    status = pj.source_status(project)
    found = {
        source_id: _load(project.cache, _cache_key(source))
        for source_id, source in project.board.sumber.items() if status[source_id] == pj.OK
    }
    return {source_id: result for source_id, result in found.items() if result is not None}


def analyze_video(path: Path, quick_above: float = QUICK_ABOVE) -> Analysis:
    """Ukur satu video. Video hanya dibaca."""
    path = path.resolve()  # FFmpeg dijalankan dari folder sementara
    info = pj.inspect_video(path)
    if info.is_hdr and not _has_filter("zscale"):
        raise ValidationError(f"{path.name} adalah video HDR, dan FFmpeg ini tanpa filter zscale.")
    is_quick = info.duration > quick_above
    try:
        with tempfile.TemporaryDirectory() as folder:
            workspace = Path(folder)
            try:
                _measure_picture(path, info, is_quick, workspace, strict=True)
                is_damaged = False
            except FFmpegError:
                _measure_picture(path, info, is_quick, workspace, strict=False)
                is_damaged = True
            rows = _read_metadata(workspace / "semua.txt")
            samples = _read_metadata(workspace / "contoh.txt")
            patterns = (workspace / "pola.raw").read_bytes()
            levels = _measure_sound(path, workspace) if info.has_audio else []
    except OSError as error:
        raise EditorError(f"Gagal menganalisis {path.name}: {error}") from error
    if not samples or len(patterns) != 72 * len(samples):
        raise FFmpegError(f"Gambar {path.name} tidak terbaca.")

    # FFmpeg bisa berhenti di tengah file rusak tanpa melaporkan kegagalan.
    is_damaged = is_damaged or (not is_quick and rows[-1][0] < info.duration - 1)
    frozen = (
        _frozen_keyframes(rows) if is_quick
        else _spans(rows, "freezedetect.freeze", info.duration)
    )
    defects = frozen + [
        span for span in _spans(rows, "black", info.duration) if span[1] - span[0] >= _MIN_BLACK
    ]
    defects.sort()
    frames = [
        _judge_frame(time, values, patterns[index * 72:(index + 1) * 72], defects)
        for index, (time, values) in enumerate(samples)
    ]
    cuts = [
        time for time, values in rows
        if not is_quick and _value(values, "scd.score") >= _CUT_SCORE
    ]
    quiet = _quiet_below(levels)
    pauses = _pauses(levels, quiet)
    return Analysis(
        adegan=tuple(
            _describe_scene(span, is_rest, frames, defects, cuts, levels, quiet)
            for span, is_rest in _split_scenes(cuts, pauses, info.duration)
        ),
        frame=tuple(frames),
        jeda=tuple(pauses),
        cacat=tuple(defects),
        cepat=is_quick,
        rusak=is_damaged,
    )


def _measure_picture(
    path: Path, info: pj.VideoInfo, is_quick: bool, workspace: Path, strict: bool
) -> None:
    graph = ",".join([
        # Gambar diperkecil dulu: lebih cepat, dan gerakan kecil tidak terbaca
        # sebagai pergantian adegan.
        "scale=360:360:force_original_aspect_ratio=increase:force_divisible_by=2",
        _normalize_color(info),
        # Jarak antar-keyframe akan salah dianggap sebagai gambar beku.
        *(() if is_quick else ("freezedetect=n=0.003:d=1",)), "blackdetect=d=0", "scdet=threshold=100",
        "metadata=mode=print:file=semua.txt",
        "select='isnan(prev_selected_t)+gte(t-prev_selected_t,0.499)'",
        "blurdetect", "signalstats", "metadata=mode=print:file=contoh.txt",
        "scale=9:8:flags=area", "format=gray",
    ])
    for name in ("semua.txt", "contoh.txt"):
        (workspace / name).unlink(missing_ok=True)
    ffmpeg._run([
        ffmpeg.find_tool("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
        *(("-xerror",) if strict else ()), *(("-skip_frame", "nokey") if is_quick else ()),
        "-i", str(path), "-map", f"0:{info.index}", "-vf", graph,
        "-fps_mode", "passthrough", "-f", "rawvideo", "pola.raw",
    ], cwd=workspace)


def _measure_sound(path: Path, workspace: Path) -> list[float]:
    """Kenyaringan (dB) setiap 0,05 detik."""
    window = round(16000 * _SOUND_STEP)
    ffmpeg._run([
        ffmpeg.find_tool("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "error",
        "-i", str(path), "-map", "0:a:0", "-af",
        "aresample=16000:async=1:first_pts=0,aformat=channel_layouts=mono,"
        f"asetnsamples=n={window}:p=0,astats=metadata=1:reset=1,"
        "ametadata=mode=print:key=lavfi.astats.Overall.RMS_level:file=suara.txt",
        "-f", "null", "-",
    ], cwd=workspace)
    return [
        max(_value(values, "astats.Overall.RMS_level", -120), -120)
        for _, values in _read_metadata(workspace / "suara.txt")
    ]


def _read_metadata(file: Path) -> list[tuple[float, dict[str, str]]]:
    """Baca keluaran filter metadata: satu pasang (waktu, nilai) per frame."""
    rows: list[tuple[float, dict[str, str]]] = []
    if not file.is_file():
        return rows
    for line in file.read_text("utf-8", "replace").splitlines():
        if line.startswith("frame:"):
            rows.append((_number(line.rpartition("pts_time:")[2]), {}))
        elif rows:
            name, _, value = line.partition("=")
            rows[-1][1][name.removeprefix("lavfi.")] = value
    return rows


def _spans(
    rows: Sequence[tuple[float, dict[str, str]]], name: str, duration: float
) -> list[Span]:
    """Rentang waktu dari pasangan penanda _start dan _end."""
    result, start = [], None
    for _, values in rows:
        # Pada satu frame, akhir rentang lama ditulis bersama awal rentang baru.
        if f"{name}_end" in values and start is not None:
            result.append((start, _number(values[f"{name}_end"])))
            start = None
        if f"{name}_start" in values:
            start = _number(values[f"{name}_start"])
    if start is not None and start < duration:  # berlanjut sampai akhir video
        result.append((start, duration))
    return result


def _frozen_keyframes(rows: Sequence[tuple[float, dict[str, str]]]) -> list[Span]:
    return [
        (before[0], after[0]) for before, after in zip(rows, rows[1:])
        if _value(after[1], "scd.mafd", 100) < _FROZEN_KEYFRAME
    ]


def _judge_frame(
    time: float, values: dict[str, str], pixels: bytes, defects: Sequence[Span]
) -> Frame:
    """Nilai 0-100: 60% ketajaman dan 40% pencahayaan."""
    # Pada ukuran analisis, gambar tajam terukur sekitar 4,5-5,2 dan yang jelas
    # buram 8 ke atas. Gambar tanpa tepi sama sekali tidak menghasilkan angka.
    sharp = _ramp(_value(values, "blur", 10), 10, 4)
    light = _value(values, "signalstats.YAVG", 0)
    exposure = min(_ramp(light, 25, 90), _ramp(light, 232, 180))
    is_bad = any(start <= time < end for start, end in defects)
    pattern = 0
    for row in range(8):
        for column in range(8):
            at = row * 9 + column
            pattern = pattern << 1 | (pixels[at] > pixels[at + 1])
    return Frame(
        waktu=time,
        nilai=0 if is_bad else round(100 * (0.6 * sharp + 0.4 * exposure)),
        gerak=round(_value(values, "signalstats.YDIF", 0), 1),
        pola=pattern,
    )


def _split_scenes(
    cuts: Sequence[float], pauses: Sequence[Span], duration: float
) -> list[tuple[Span, bool]]:
    """Bagi video per pergantian adegan, lalu bagi lagi adegan yang panjang.

    Penanda True berarti bagian itu lanjutan dari bagian sebelumnya.
    """
    edges = [0.0]
    for cut in cuts:
        if cut - edges[-1] >= MIN_SCENE and duration - cut >= MIN_SCENE:
            edges.append(cut)
    edges.append(duration)
    result = []
    for start, end in zip(edges, edges[1:]):
        count = max(round((end - start) / LONG_SCENE), 1)
        points = [start]
        for index in range(1, count):
            point = start + (end - start) * index / count
            points.append(_snap(point, pauses, 1.5))
        points.append(end)
        result += [
            ((round(a, 3), round(b, 3)), index > 0)
            for index, (a, b) in enumerate(zip(points, points[1:]))
        ]
    return result


def _describe_scene(
    span: Span, is_rest: bool, frames: Sequence[Frame], defects: Sequence[Span],
    cuts: Sequence[float], levels: Sequence[float], quiet: float,
) -> Scene:
    start, end = span
    inside = [frame for frame in frames if start <= frame.waktu < end]
    clean = [
        frame for frame in inside
        if frame.nilai > 0 and all(abs(frame.waktu - cut) >= _CUT_MARGIN for cut in cuts)
    ]
    good = [frame for frame in inside if frame.nilai > 0]
    broken = sum(max(min(end, b) - max(start, a), 0) for a, b in defects)
    usable = max(1 - broken / (end - start), 0)
    quality = round(median(frame.nilai for frame in good) * usable) if good else 0
    sound = levels[int(start / _SOUND_STEP):math.ceil(end / _SOUND_STEP)]
    return Scene(
        mulai=start, selesai=end, nilai=quality,
        bersuara=bool(sound) and sum(level >= quiet for level in sound) > 0.2 * len(sound),
        lanjutan=is_rest,
        wakil=_pick_frames(clean or inside),
    )


def _pick_frames(frames: Sequence[Frame]) -> tuple[Frame, ...]:
    """Satu frame terbaik; ditambah satu lagi yang berbeda bila banyak gerakan."""
    if not frames:
        return ()
    middle = (frames[0].waktu + frames[-1].waktu) / 2
    best = max(frames, key=lambda frame: (frame.nilai, -abs(frame.waktu - middle)))
    if median(frame.gerak for frame in frames) < 20:
        return (best,)
    others = [
        frame for frame in frames
        if not is_similar(frame, best) and frame.nilai >= 0.8 * best.nilai
        and abs(frame.waktu - best.waktu) >= 1
    ]
    if not others:
        return (best,)
    other = max(others, key=lambda frame: ((frame.pola ^ best.pola).bit_count(), frame.nilai))
    return tuple(sorted((best, other), key=lambda frame: frame.waktu))


def is_similar(first: Frame, second: Frame) -> bool:
    return (first.pola ^ second.pola).bit_count() <= SAME_PICTURE


def _quiet_below(levels: Sequence[float]) -> float:
    """Batas hening menyesuaikan rekaman: 20 dB di bawah bagian yang ramai."""
    if not levels:
        return 0.0
    loud = sorted(levels)[int(len(levels) * 0.9)]
    return min(max(loud - 20, -50), -30)


def _pauses(levels: Sequence[float], quiet: float) -> list[Span]:
    result, start = [], None
    for index, level in enumerate([*levels, 0.0]):  # penutup agar rentang terakhir tercatat
        if level < quiet:
            start = index if start is None else start
        elif start is not None:
            if (index - start) * _SOUND_STEP >= _MIN_PAUSE - 1e-9:
                result.append((round(start * _SOUND_STEP, 3), round(index * _SOUND_STEP, 3)))
            start = None
    return result


def _snap(point: float, pauses: Sequence[Span], reach: float) -> float:
    """Geser ke jeda hening terdekat, bila ada dalam jangkauan."""
    best = point
    for start, end in pauses:
        # Beri jarak kecil dari suara di kedua sisi jeda.
        near = min(max(point, start + 0.1), end - 0.1)
        if abs(near - point) <= reach:
            if best == point or abs(near - point) < abs(best - point):
                best = near
            if near == point:
                return point
    return best


# --- Storyboard otomatis tanpa AI ---------------------------------------------


def arrange(
    board: sb.Storyboard, results: Mapping[str, Analysis],
    target: float | None = None, per_clip: float = 3.0,
) -> tuple[sb.Storyboard, list[str]]:
    """Susun ulang klip dari adegan yang layak, urut menurut video dan waktunya.

    Tanpa target, semua adegan layak dipakai utuh. Dengan target, dipilih adegan
    terbaik; setiap video mendapat jatah lebih dulu selama jumlahnya cukup.
    """
    check_range("Durasi per klip", per_clip, MIN_CLIP, 60)
    if target is not None:
        check_range("Durasi target", target, MIN_CLIP, 36000)
    notes: list[str] = []
    scenes: list[tuple[str, int, Scene]] = []
    for source_id, result in results.items():
        if result.rusak:
            notes.append(f"{source_id} tidak dipakai karena ada bagian gambar yang rusak.")
            continue
        for index, scene in enumerate(result.adegan):
            if scene.nilai >= MIN_QUALITY and usable_span(scene, result)[1] >= MIN_CLIP:
                scenes.append((source_id, index, scene))
            else:
                notes.append(
                    f"{scene_label(source_id, index)} tidak dipakai (nilai {scene.nilai})."
                )
    if not scenes:
        raise ValidationError("\n".join(["Tidak ada adegan yang layak dipakai.", *notes]))

    clips: list[tuple[str, float, float, str]] = []
    if target is None:
        for source_id, index, scene in scenes:
            start, length = usable_span(scene, results[source_id])
            label, end = scene_label(source_id, index), start + length
            # Adegan panjang yang tadi dibagi untuk dinilai disatukan lagi.
            if scene.lanjutan and clips and clips[-1][0] == source_id and (
                abs(clips[-1][2] - start) < 0.002
            ):
                before = clips[-1]
                clips[-1] = (source_id, before[1], end, f"{before[3]}, {label}")
            else:
                clips.append((source_id, start, end, label))
    else:
        count = max(round(target / per_clip), 1)
        chosen = _choose(scenes, count)
        lengths = _share(target, [usable_span(s, results[i])[1] for i, _, s in chosen])
        for (source_id, index, scene), length in zip(chosen, lengths):
            start, end = _best_window(scene, results[source_id], length)
            clips.append((source_id, start, end, scene_label(source_id, index)))

    result_board = replace(board, shots=(), persetujuan=None)
    for source_id, start, end, label in clips:
        end = min(round(end, 3), board.sumber[source_id].durasi)
        result_board = sb.add_shot(result_board, source_id, round(start, 3), end)
        result_board = sb.change_shot(result_board, result_board.shots[-1].id, catatan=label)
    total = sum(shot.durasi for shot in result_board.shots)
    if target is not None and total < target - 1:
        notes.append(f"Rekaman yang layak hanya cukup untuk {total:.1f} dari {target:g} dtk.")
    return result_board, notes


def usable_span(scene: Scene, result: Analysis) -> Span:
    """(mulai, panjang) bagian terpanjang di dalam adegan yang tidak hitam atau beku."""
    best, position = (scene.mulai, 0.0), scene.mulai
    for start, end in [*result.cacat, (scene.selesai, scene.selesai)]:
        if end < position:
            continue
        if min(start, scene.selesai) - position > best[1]:
            best = (position, min(start, scene.selesai) - position)
        position = max(position, end)
        if position >= scene.selesai:
            break
    return best


def _choose(scenes: Sequence[tuple[str, int, Scene]], count: int) -> list[tuple[str, int, Scene]]:
    ranked = sorted(scenes, key=lambda item: -item[2].nilai)
    first_of_video = {}
    for item in ranked:
        first_of_video.setdefault(item[0], item)
    leaders = list(first_of_video.values())
    order = leaders + [item for item in ranked if item not in leaders]
    chosen = order[:count]
    return [item for item in scenes if item in chosen]


def _share(target: float, limits: Sequence[float]) -> list[float]:
    """Bagi durasi serata mungkin tanpa melewati panjang tiap adegan."""
    lengths = [0.0] * len(limits)
    left = target
    order = sorted(range(len(limits)), key=lambda index: limits[index])
    for done, index in enumerate(order):
        lengths[index] = min(limits[index], left / (len(order) - done))
        left -= lengths[index]
    return [max(length, min(MIN_CLIP, limit)) for length, limit in zip(lengths, limits)]


def _best_window(scene: Scene, result: Analysis, length: float) -> Span:
    """Potongan dengan nilai rata-rata tertinggi, lalu digeser ke jeda hening."""
    low, available = usable_span(scene, result)
    high = low + available
    length = min(length, available)
    frames = [frame for frame in result.frame if low <= frame.waktu < high]

    def score(start: float) -> tuple[float, float]:
        inside = [f.nilai for f in frames if start <= f.waktu < start + length]
        average = sum(inside) / len(inside) if inside else 0
        return round(average), -abs(start + length / 2 - (low + high) / 2)

    starts = [low, high - length, (low + high - length) / 2]
    starts += [frame.waktu for frame in frames if frame.waktu + length <= high]
    start = max(starts, key=score)
    end = start + length
    return snap_cuts(start, end, (low, high), result) if scene.bersuara else (start, end)


def snap_cuts(start: float, end: float, limits: Span, result: Analysis) -> Span:
    """Geser kedua titik potong ke jeda hening terdekat, tetap di dalam limits."""
    low, high = limits
    new_start = start if start == low else max(_snap(start, result.jeda, _SNAP), low)
    new_end = end if end == high else min(_snap(end, result.jeda, _SNAP), high)
    return (new_start, new_end) if new_end - new_start >= MIN_CLIP else (start, end)


# --- Cache --------------------------------------------------------------------


def _cache_key(source: sb.Source) -> str:
    data = ["analisis", _CACHE_VERSION, ffmpeg.tool_version("ffmpeg"),
            source.sidik_jari, source.ukuran]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()[:40]


def _store(cache: Path, key: str, result: Analysis) -> None:
    try:
        cache.mkdir(exist_ok=True)
        pj._write_safely(cache / f"{key}.json", json.dumps(asdict(result)).encode())
    except OSError as error:
        raise EditorError(f"Gagal menyimpan hasil analisis: {error}") from error


def _load(cache: Path, key: str) -> Analysis | None:
    """Hasil dari cache, atau None bila belum ada atau tidak terbaca."""
    try:
        data = json.loads((cache / f"{key}.json").read_bytes())
        return Analysis(
            adegan=tuple(
                Scene(**{**scene, "wakil": tuple(Frame(**item) for item in scene["wakil"])})
                for scene in data["adegan"]
            ),
            frame=tuple(Frame(**item) for item in data["frame"]),
            jeda=tuple((start, end) for start, end in data["jeda"]),
            cacat=tuple((start, end) for start, end in data["cacat"]),
            cepat=data["cepat"],
            rusak=data["rusak"],
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


# --- Pembantu -----------------------------------------------------------------


def _ramp(value: float, zero: float, one: float) -> float:
    """0 pada titik zero, 1 pada titik one, dan garis lurus di antaranya."""
    return min(max((value - zero) / (one - zero), 0), 1)


def _value(values: Mapping[str, str], name: str, default: float = 0.0) -> float:
    return _number(values.get(name), default)


def _number(value: object, default: float = 0.0) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default
