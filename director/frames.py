"""Memilih frame penting dan menyusunnya menjadi lembar kontak berlabel.

Lembar kontak adalah gambar ringkasan yang bisa dilihat sendiri. Tidak ada yang
dikirim ke mana pun.
"""

from __future__ import annotations

import contextlib
import re
import tempfile
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

from editor import ffmpeg
from editor.errors import EditorError

from . import project as pj
from .analysis import Analysis, Frame, is_similar, scene_label
from .timeline import _normalize_color

SHEET_FOLDER = "lembar-kontak"
MAX_FRAMES = 200
FRAMES_PER_SHEET = 10

_SHEET_NAME = re.compile(r"(tegak|mendatar)-\d{2}\.jpg")
_LAYOUTS = {  # lebar dan tinggi frame, kolom, baris
    "tegak": (252, 448, 5, 2),
    "mendatar": (448, 252, 2, 5),
}


@dataclass(frozen=True)
class Pick:
    label: str
    sumber: str
    waktu: float


def pick_frames(
    results: Mapping[str, Analysis], limit: int = MAX_FRAMES, skip: Collection[str] = ()
) -> tuple[list[Pick], dict[str, str]]:
    """Frame wakil tiap adegan, tanpa gambar yang hampir sama di video yang sama.

    Kembalikan juga adegan yang tidak mendapat gambar sendiri beserta label
    adegan yang mirip dengannya. Bila melebihi limit, jatah dibagi per video.
    Adegan dengan label di skip tidak ikut.
    """
    picks: dict[str, list[Pick]] = {}
    similar: dict[str, str] = {}
    for source_id, result in results.items():
        kept: list[tuple[str, Frame]] = []
        for index, scene in enumerate(result.adegan):
            label, is_shown, twin = scene_label(source_id, index), False, None
            if label in skip:
                continue
            for frame in scene.wakil:
                match = next((name for name, old in kept if is_similar(old, frame)), None)
                if match is None:
                    kept.append((label, frame))
                    is_shown = True
                else:
                    twin = match
            if not is_shown and twin is not None:
                similar[label] = twin
        picks[source_id] = [Pick(label, source_id, frame.waktu) for label, frame in kept]

    # Kurangi dari video dengan gambar terbanyak; tiap video tetap punya satu.
    while sum(map(len, picks.values())) > limit:
        longest = max(picks, key=lambda source_id: len(picks[source_id]))
        items = picks[longest]
        if len(items) <= 1:
            break
        picks[longest] = _spread(items, len(items) - 1)
    return [pick for items in picks.values() for pick in items], similar


def _spread(items: list[Pick], count: int) -> list[Pick]:
    """Sisakan count gambar yang tersebar merata."""
    if count == 1:
        return [items[len(items) // 2]]
    step = (len(items) - 1) / (count - 1)
    return [items[round(index * step)] for index in range(count)]


def make_sheets(
    project: pj.Project, results: Mapping[str, Analysis],
    skip: Collection[str] = (), folder_name: str = SHEET_FOLDER,
) -> list[Path]:
    """Buat lembar kontak di folder proyek, menggantikan lembar lama."""
    infos = {
        source_id: pj.inspect_video(project.path_of(project.board.sumber[source_id].lokasi))
        for source_id in results
    }
    groups: dict[str, list[Pick]] = {name: [] for name in _LAYOUTS}
    for pick in pick_frames(results, skip=skip)[0]:
        info = infos[pick.sumber]
        groups["tegak" if info.height > info.width else "mendatar"].append(pick)

    folder = project.folder / folder_name
    try:
        with tempfile.TemporaryDirectory() as temporary:
            workspace, ready = Path(temporary), []
            for name, picks in groups.items():
                for start in range(0, len(picks), FRAMES_PER_SHEET):
                    sheet = workspace / f"{name}-{start // FRAMES_PER_SHEET + 1:02d}.jpg"
                    _make_sheet(project, infos, picks[start:start + FRAMES_PER_SHEET], sheet)
                    ready.append(sheet)
            # Lembar lama baru dihapus setelah semua lembar baru berhasil dibuat.
            folder.mkdir(exist_ok=True)
            for sheet in ready:
                pj._write_safely(folder / sheet.name, sheet.read_bytes())
            for old in folder.iterdir():
                if _SHEET_NAME.fullmatch(old.name) and old.name not in {s.name for s in ready}:
                    old.unlink()
    except OSError as error:
        raise EditorError(f"Gagal membuat lembar kontak: {error}") from error
    return [folder / sheet.name for sheet in ready]


def extract_frame(
    path: Path, info: pj.VideoInfo, time: float, size: tuple[int, int], output: Path
) -> Path:
    """Simpan satu frame sebagai gambar, dengan tepi hitam bila rasionya berbeda."""
    width, height = size
    # Sedikit lebih awal, agar pembulatan tidak melompati frame yang dituju.
    time = max(time - 0.002, 0)
    source, trim = ["-ss", f"{time:.6f}", "-i", str(path)], ""
    if not info.is_seekable:
        source, trim = ["-i", str(path)], f"trim=start={time:.6f},"
    return ffmpeg.render(
        [*source, "-map", f"0:{info.index}", "-vf",
         f"{trim}scale=iw*sar:ih,setsar=1,"
         f"scale={width}:{height}:force_original_aspect_ratio=decrease"
         f":force_divisible_by=2,{_normalize_color(info)},"
         f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2",
         "-frames:v", "1", "-update", "1"],
        output,
    )


def _make_sheet(
    project: pj.Project, infos: Mapping[str, pj.VideoInfo], picks: list[Pick], output: Path
) -> None:
    width, height, columns, rows = _LAYOUTS[output.name.partition("-")[0]]
    workspace = output.parent
    try:
        for index, pick in enumerate(picks):
            path = project.path_of(project.board.sumber[pick.sumber].lokasi)
            extract_frame(path, infos[pick.sumber], pick.waktu, (width, height),
                          workspace / f"frame{index}.png")
        labels = [
            (pick.label, index % columns * width, index // columns * height)
            for index, pick in enumerate(picks)
        ]
        (workspace / "label.ass").write_text(
            _labels(labels, width * columns, height * rows), "utf-8"
        )
        ffmpeg.render(
            ["-framerate", "1", "-start_number", "0", "-i", "frame%d.png", "-vf",
             f"tile={columns}x{rows}:nb_frames={len(picks)},subtitles=filename=label.ass",
             "-frames:v", "1", "-update", "1", "-q:v", "3"],
            output, cwd=workspace,
        )
    finally:
        for index in range(len(picks)):
            with contextlib.suppress(OSError):
                (workspace / f"frame{index}.png").unlink(missing_ok=True)


def _labels(labels: list[tuple[str, int, int]], width: int, height: int) -> str:
    """Label di pojok kiri atas tiap frame, digambar lewat mesin subtitle FFmpeg."""
    lines = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {width}", f"PlayResY: {height}",
        "", "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, BackColour, Bold, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV",
        "Style: Label,Arial,26,&H00FFFFFF,&H00000000,&H00000000,1,3,4,0,7,0,0,0",
        "", "[Events]", "Format: Start, End, Style, Text",
    ]
    lines += [
        f"Dialogue: 0:00:00.00,1:00:00.00,Label,{{\\pos({x + 8},{y + 8})}}{text}"
        for text, x, y in labels
    ]
    return "\n".join(lines) + "\n"
