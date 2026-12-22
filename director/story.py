"""Permintaan cerita untuk AI dan pemeriksaan jawabannya.

Modul ini hanya menyusun teks dan memeriksa jawaban; tidak ada yang dikirim.
Jawaban AI selalu dianggap data yang belum tentu benar: label, waktu, dan pilihan
diperiksa dulu, dan hanya nilai yang dikenal yang dipakai.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from editor.color import PRESETS
from editor.errors import EditorError, ValidationError
from editor.validation import check_input_file

from . import project as pj
from . import storyboard as sb
from .ai import manual
from .ai.base import AnswerError, Request, read_answer
from .analysis import MIN_CLIP, Analysis, Scene, scene_label, snap_cuts, usable_span
from .frames import make_sheets, pick_frames

STORY_FILE = "cerita.json"
SPEECH_EXTENSIONS = (".srt", ".vtt")
MAX_VIDEOS = 200
MAX_NOTE = 500

_PROMPTS = Path(__file__).resolve().parents[1] / "prompts"
_VERSION = 1
_MAX_SPEECH = 600  # karakter ucapan per adegan
_CONFIDENCE = ("tinggi", "sedang", "rendah")
_CUE = re.compile(
    r"(?:(\d+):)?(\d{1,2}):(\d{2})[,.](\d{1,3})\s*-->\s*(?:(\d+):)?(\d{1,2}):(\d{2})[,.](\d{1,3})"
)


@dataclass(frozen=True)
class Note:
    """Keterangan pengguna untuk satu video."""

    teks: str = ""
    ucapan: tuple[tuple[float, float, str], ...] = ()  # mulai, selesai, teks


@dataclass(frozen=True)
class Style:
    nama: str
    tempo: float
    warna: str
    durasi: float
    musik: str


@dataclass(frozen=True)
class Findings:
    """Jawaban permintaan 1 yang sudah diperiksa."""

    adegan: Mapping[str, Mapping[str, str]]  # label -> isi, subjek, shot
    jenis: str
    alasan_jenis: str
    keyakinan: str
    gaya: tuple[Style, ...]
    kurang: tuple[str, ...]


@dataclass(frozen=True)
class Choice:
    """Persetujuan pertama: jenis dan gaya yang dipilih pengguna."""

    jenis: str
    gaya: Style
    durasi: float
    arahan: str = ""
    boleh_ulang: bool = False


@dataclass(frozen=True)
class Story:
    """Keadaan mode salin manual, disimpan terpisah dari proyek.json."""

    catatan: Mapping[str, Note] = field(default_factory=dict)
    dicoret: tuple[str, ...] = ()  # adegan yang tidak boleh dikirim
    dasar: str = ""  # sidik adegan saat permintaan 1 dibuat
    kode_analisis: str = ""
    temuan: Findings | None = None
    pilihan: Choice | None = None
    kode_storyboard: str = ""


@dataclass(frozen=True)
class Offer:
    """Satu adegan yang ditawarkan ke AI, tanpa bagian hitam atau beku."""

    label: str
    sumber: str
    mulai: float
    selesai: float
    adegan: Scene


# --- Simpan dan buka ----------------------------------------------------------


def load_story(folder: Path) -> Story:
    file = folder / STORY_FILE
    try:
        data = json.loads(file.read_bytes())
    except FileNotFoundError:
        return Story()
    except OSError as error:
        raise EditorError(f"Gagal membaca {file}: {error.strerror}") from error
    except (ValueError, RecursionError):
        data = None
    try:
        if data["versi"] != _VERSION:
            raise ValidationError(f"{file} dibuat oleh versi aplikasi yang berbeda.")
        choice = data["pilihan"]
        return Story(
            catatan={
                str(key): Note(_text(note["teks"], MAX_NOTE), tuple(
                    (float(start), float(end), _text(text, 500))
                    for start, end, text in note["ucapan"]
                ))
                for key, note in data["catatan"].items()
            },
            dicoret=tuple(map(str, data["dicoret"])),
            dasar=str(data["dasar"]),
            kode_analisis=str(data["kode_analisis"]),
            temuan=None if data["temuan"] is None else _check_findings(data["temuan"], None),
            pilihan=None if choice is None else _check_choice(
                Choice(**{**choice, "gaya": Style(**choice["gaya"])})
            ),
            kode_storyboard=str(data["kode_storyboard"]),
        )
    except (KeyError, TypeError, ValueError, AttributeError, AnswerError) as error:
        raise ValidationError(
            f"{file} rusak. Hapus file itu untuk mengulang langkah AI; storyboard tidak terpengaruh."
        ) from error


def save_story(folder: Path, story: Story) -> None:
    data: dict[str, Any] = {"versi": _VERSION, **asdict(story)}
    if story.temuan is not None:
        data["temuan"]["adegan"] = [
            {"label": label, **scene} for label, scene in story.temuan.adegan.items()
        ]
    file = folder / STORY_FILE
    try:
        pj._write_safely(file, json.dumps(data, ensure_ascii=False, indent=2).encode())
    except OSError as error:
        raise EditorError(f"Gagal menyimpan {file}: {error.strerror}") from error


# --- Catatan pengguna ---------------------------------------------------------


def set_note(
    board: sb.Storyboard, story: Story, source_id: str,
    text: str | None = None, speech: str | None = None,
) -> Story:
    """Ubah catatan atau ucapan (isi file SRT/VTT) satu video. Teks kosong menghapusnya."""
    if source_id not in board.sumber:
        raise ValidationError(f"Video tidak ditemukan di proyek: {source_id}")
    note = story.catatan.get(source_id, Note())
    if text is not None:
        if len(text) > MAX_NOTE:
            raise ValidationError(f"Catatan paling panjang {MAX_NOTE} karakter.")
        note = replace(note, teks=_text(text, MAX_NOTE))
    if speech is not None:
        cues = parse_speech(speech) if speech.strip() else ()
        length = board.sumber[source_id].durasi
        if cues and cues[0][0] >= length:
            raise ValidationError(f"Waktu di file ucapan melewati durasi {source_id}.")
        note = replace(note, ucapan=cues)
    return replace(story, catatan={**story.catatan, source_id: note})


def parse_speech(content: str) -> tuple[tuple[float, float, str], ...]:
    """Baca isi SRT atau VTT menjadi (mulai, selesai, teks)."""
    cues = []
    for block in re.split(r"\n\s*\n", content.replace("\r\n", "\n").replace("\r", "\n")):
        lines = block.strip().split("\n")
        for index, line in enumerate(lines[:2]):  # baris pertama biasanya nomor urut
            if match := _CUE.match(line.strip()):
                start, end = _seconds(match.groups()[:4]), _seconds(match.groups()[4:])
                text = _text(re.sub(r"<[^>]*>|\{[^}]*\}", "", " ".join(lines[index + 1:])), 500)
                if text and end > start:
                    cues.append((start, end, text))
                break
    if not cues:
        raise ValidationError("Tidak ada ucapan yang terbaca. Pakai file .srt atau .vtt.")
    return tuple(sorted(cues))


def read_speech_file(path: str) -> str:
    file = check_input_file(path, SPEECH_EXTENSIONS)
    try:
        return file.read_text("utf-8-sig")
    except OSError as error:
        raise EditorError(f"Gagal membaca {file}: {error.strerror}") from error
    except ValueError:
        raise ValidationError(f"{file.name} bukan file teks UTF-8.") from None


def _seconds(parts: Sequence[str | None]) -> float:
    hours, minutes, seconds, fraction = parts
    return round(
        int(hours or 0) * 3600 + int(minutes or 0) * 60 + int(seconds or 0)
        + float(f"0.{fraction}"), 3,
    )


# --- Permintaan ---------------------------------------------------------------


def list_offers(results: Mapping[str, Analysis], skip: Sequence[str] = ()) -> list[Offer]:
    """Adegan yang bisa dipakai. Video rusak dan adegan yang dicoret tidak ikut."""
    offers = []
    for source_id, result in results.items():
        if result.rusak:
            continue
        for index, scene in enumerate(result.adegan):
            label = scene_label(source_id, index)
            start, length = usable_span(scene, result)
            # Dibulatkan ke dalam, agar pilihan AI tidak keluar dari adegan.
            start, end = math.ceil(start * 100 - 1e-6) / 100, math.floor(
                (start + length) * 100 + 1e-6) / 100
            if label not in skip and end - start >= MIN_CLIP:
                offers.append(Offer(label, source_id, start, end, scene))
    return offers


def ask_analysis(
    project: pj.Project, story: Story, results: Mapping[str, Analysis],
    skip: Sequence[str] | None = None,
) -> tuple[Story, Request]:
    """Buat permintaan 1: lembar kontak dan data adegan."""
    skip = tuple(sorted(set(story.dicoret if skip is None else skip)))
    known = {
        scene_label(key, index) for key, result in results.items()
        for index in range(len(result.adegan))
    }
    if unknown := set(skip) - known:
        raise ValidationError(f"Adegan tidak ditemukan: {', '.join(sorted(unknown))}")
    offers = list_offers(results, skip)
    if not offers:
        raise ValidationError("Tidak ada adegan yang bisa dikirim ke AI.")
    used = {offer.sumber for offer in offers}
    if len(used) > MAX_VIDEOS:
        raise ValidationError(f"Mode AI mendukung paling banyak {MAX_VIDEOS} video per proyek.")

    kinds = load_kinds()
    results = {key: result for key, result in results.items() if key in used}
    hidden = known - {offer.label for offer in offers}
    picks, similar = pick_frames(results, skip=hidden)
    shown = {pick.label for pick in picks}
    infos = {key: pj.inspect_video(project.path_of(project.board.sumber[key].lokasi))
             for key in used}

    def describe(offer: Offer) -> list[str]:
        info = infos[offer.sumber]
        picture = "ada" if offer.label in shown else (
            f"mirip {similar[offer.label]}" if offer.label in similar else "tidak ada")
        return ["tegak" if info.height > info.width else "mendatar", f"gambar: {picture}"]

    total = sum(offer.selesai - offer.mulai for offer in offers)
    text, code = _fill("analisis.md", {
        "JENIS": "\n\n".join(f"Nama jenis: {name}\n{body}" for name, body in kinds.items()),
        "NAMA_JENIS": ", ".join(kinds),
        "WARNA": ", ".join(PRESETS),
        "TOTAL": f"{total:.1f}",
        "ADEGAN": _describe_offers(offers, story, describe),
    })
    sheets = make_sheets(project, results, skip=hidden, folder_name=manual.REQUEST_FOLDER)
    basis = _basis(project, offers)
    if (code, basis) != (story.kode_analisis, story.dasar):
        story = replace(story, temuan=None, pilihan=None, kode_storyboard="")
    story = replace(story, dicoret=skip, dasar=basis, kode_analisis=code)
    return story, Request(1, code, text, tuple(sheets))


def ask_storyboard(
    project: pj.Project, story: Story, results: Mapping[str, Analysis], choice: Choice
) -> tuple[Story, Request]:
    """Buat permintaan 2 dari pilihan pengguna. Hanya teks, tanpa gambar."""
    offers = _current_offers(project, story, results)
    if story.temuan is None:
        raise ValidationError("Masukkan jawaban permintaan 1 dulu.")
    findings = story.temuan
    _check_choice(choice)
    kinds = load_kinds()
    if choice.jenis not in kinds:
        raise ValidationError(f"Jenis harus salah satu dari: {', '.join(kinds)}")

    def describe(offer: Offer) -> list[str]:
        scene = findings.adegan.get(offer.label)
        if scene is None:
            return ["isi: tidak dijelaskan"]
        return [f"{key}: {value}" for key, value in scene.items() if value]

    style = choice.gaya
    lines = [
        f"- Jenis: {choice.jenis}", f"- Gaya: {style.nama}",
        f"- Tempo: sekitar {style.tempo:g} detik per klip",
        f"- Target durasi: {choice.durasi:g} detik", f"- Suasana musik: {style.musik or 'bebas'}",
    ]
    if choice.arahan:
        lines.append(f"- Arahan pengguna: {choice.arahan}")
    text, code = _fill("storyboard.md", {
        "PILIHAN": "\n".join(lines),
        "KERANGKA": kinds[choice.jenis],
        "DURASI": f"{choice.durasi:g}",
        "ULANG": "Adegan yang sama boleh dipakai lebih dari sekali." if choice.boleh_ulang
        else "Setiap label hanya boleh dipakai satu kali.",
        "ADEGAN": _describe_offers(offers, story, describe),
    })
    return replace(story, pilihan=choice, kode_storyboard=code), Request(2, code, text)


def load_kinds() -> dict[str, str]:
    """Kerangka cerita per jenis konten: nama file -> isi."""
    try:
        kinds = {
            file.stem: file.read_text("utf-8").strip()
            for file in sorted((_PROMPTS / "jenis").glob("*.md"))
        }
    except (OSError, ValueError) as error:
        raise EditorError(f"Gagal membaca kerangka cerita: {error}") from error
    if not kinds:
        raise EditorError(f"Tidak ada kerangka cerita di {_PROMPTS / 'jenis'}")
    return kinds


def _fill(name: str, values: Mapping[str, str]) -> tuple[str, str]:
    """Isi templat. Kode permintaan diturunkan dari seluruh isinya."""
    try:
        template = (_PROMPTS / name).read_text("utf-8")
    except (OSError, ValueError) as error:
        raise EditorError(f"Gagal membaca {_PROMPTS / name}: {error}") from error
    content = json.dumps([template, dict(values)], sort_keys=True)
    code = hashlib.sha256(content.encode()).hexdigest()[:8]
    values = {**values, "KODE": code}
    # Satu kali jalan, agar catatan yang berisi "{{...}}" tidak ikut diganti.
    text = re.sub(r"\{\{(\w+)\}\}", lambda match: values.get(match[1], match[0]), template)
    return text, code


def _describe_offers(offers: Sequence[Offer], story: Story, describe: Any) -> str:
    """Satu baris per adegan. Nama file asli sengaja tidak disebut."""
    lines, current = [], None
    for offer in offers:
        note = story.catatan.get(offer.sumber, Note())
        if offer.sumber != current:
            current = offer.sumber
            if note.teks:
                lines.append(f"{current} catatan pengguna: {note.teks}")
        scene = offer.adegan
        lines.append(" | ".join([
            offer.label, f"{offer.mulai:.2f}-{offer.selesai:.2f}", f"nilai {scene.nilai}",
            "bersuara" if scene.bersuara else "hening", *describe(offer),
        ]))
        speech = "; ".join(
            f"[{start:.1f}-{end:.1f}] {text}" for start, end, text in note.ucapan
            if start < offer.selesai and end > offer.mulai
        )
        if speech:
            lines.append(f"  ucapan: {_text(speech, _MAX_SPEECH)}")
    return "\n".join(lines)


def _basis(project: pj.Project, offers: Sequence[Offer]) -> str:
    data = [
        (offer.label, project.board.sumber[offer.sumber].sidik_jari, offer.mulai, offer.selesai)
        for offer in offers
    ]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()[:16]


def _current_offers(
    project: pj.Project, story: Story, results: Mapping[str, Analysis]
) -> list[Offer]:
    if not story.dasar:
        raise ValidationError("Buat permintaan 1 dulu.")
    offers = list_offers(results, story.dicoret)
    if _basis(project, offers) != story.dasar:
        raise ValidationError("Daftar video berubah sejak permintaan 1 dibuat. Buat ulang dulu.")
    return offers


# --- Jawaban ------------------------------------------------------------------


def take_answer(
    project: pj.Project, story: Story, results: Mapping[str, Analysis], text: str
) -> tuple[Story, sb.Storyboard | None, list[str]]:
    """Periksa jawaban AI untuk permintaan mana pun, dikenali dari kodenya.

    Kembalikan storyboard baru bila yang dijawab permintaan 2, atau None.
    """
    offers = _current_offers(project, story, results)
    data = read_answer(text)
    code = data["permintaan"]
    if code == story.kode_analisis:
        findings = _check_findings(data, [offer.label for offer in offers])
        missing = [offer.label for offer in offers if offer.label not in findings.adegan]
        notes = [f"Tidak dijelaskan AI: {', '.join(missing)}"] if missing else []
        if findings != story.temuan:
            story = replace(story, temuan=findings, pilihan=None, kode_storyboard="")
        return story, None, notes
    if story.kode_storyboard and code == story.kode_storyboard and story.pilihan is not None:
        board, notes = _build_board(project.board, story.pilihan, offers, results, data)
        return story, board, notes
    raise ValidationError(
        "Jawaban ini bukan untuk permintaan terbaru. Kirim permintaan terbaru ke AI, "
        "lalu salin jawabannya."
    )


def pick_style(
    findings: Findings, number: int = 1, kind: str | None = None, length: float | None = None,
    direction: str = "", can_repeat: bool = False,
) -> Choice:
    """Susun pilihan pengguna dari saran AI. number dimulai dari 1."""
    if type(number) is not int or not 1 <= number <= len(findings.gaya):
        raise ValidationError(f"Gaya harus antara 1 dan {len(findings.gaya)}.")
    style = findings.gaya[number - 1]
    if not isinstance(direction, str) or len(direction) > MAX_NOTE:
        raise ValidationError(f"Arahan harus berupa teks, paling panjang {MAX_NOTE} karakter.")
    return _check_choice(Choice(
        jenis=findings.jenis if kind is None else kind, gaya=style,
        durasi=style.durasi if length is None else length,
        arahan=_text(direction, MAX_NOTE), boleh_ulang=can_repeat,
    ))


def _check_choice(choice: Choice) -> Choice:
    sb._check_text("Jenis", choice.jenis)
    sb._check_number("Tempo", choice.gaya.tempo, MIN_CLIP, 60)
    sb._check_number("Target durasi", choice.durasi, 1, 36000)
    sb._check_bool("Boleh ulang", choice.boleh_ulang)
    sb._check_choice("Warna", choice.gaya.warna, PRESETS)
    return choice


def _check_findings(data: Mapping[str, Any], labels: Sequence[str] | None) -> Findings:
    """Periksa jawaban permintaan 1. labels None berarti label sudah pernah diperiksa."""
    problems: list[str] = []
    scenes: dict[str, dict[str, str]] = {}
    for item in _items(data, "adegan", problems):
        label = item.get("label")
        if not isinstance(label, str) or (labels is not None and label not in labels):
            problems.append(f"Label {_quote(label)} tidak ada di daftar adegan.")
        elif label in scenes:
            problems.append(f"Label {label} dijelaskan dua kali.")
        else:
            scenes[label] = {
                "isi": _text(item.get("isi"), 300), "subjek": _text(item.get("subjek"), 100),
                "shot": _text(item.get("shot"), 40),
            }
    kind, kinds = data.get("jenis"), load_kinds()
    if labels is not None and (not isinstance(kind, str) or kind not in kinds):
        problems.append(f'"jenis" harus salah satu dari: {", ".join(kinds)}.')
    confidence = data.get("keyakinan")
    if confidence not in _CONFIDENCE:
        problems.append(f'"keyakinan" harus salah satu dari: {", ".join(_CONFIDENCE)}.')

    styles = []
    for number, item in enumerate(_items(data, "gaya", problems), start=1):
        color = item.get("warna")
        if not isinstance(color, str) or color not in PRESETS:
            problems.append(f'"warna" pada gaya {number} harus salah satu dari: '
                            f'{", ".join(PRESETS)}.')
            continue
        tempo = _time(item.get("tempo"), MIN_CLIP, 60)
        length = _time(item.get("durasi"), 1, 36000)
        if tempo is None or length is None:
            problems.append(f'"tempo" dan "durasi" pada gaya {number} harus berupa angka detik '
                            "yang wajar.")
            continue
        styles.append(Style(_text(item.get("nama"), 60) or f"Gaya {number}", tempo, color,
                            length, _text(item.get("musik"), 120)))
    if not 1 <= len(styles) <= 5 and not problems:
        problems.append('"gaya" harus berisi 2 atau 3 pilihan.')
    if problems:
        raise AnswerError(problems)
    return Findings(scenes, str(kind), _text(data.get("alasan_jenis"), 400), str(confidence),
                    tuple(styles), _texts(data.get("kurang")))


def _build_board(
    board: sb.Storyboard, choice: Choice, offers: Sequence[Offer],
    results: Mapping[str, Analysis], data: Mapping[str, Any],
) -> tuple[sb.Storyboard, list[str]]:
    """Periksa jawaban permintaan 2, lalu ubah menjadi storyboard baru."""
    problems: list[str] = []
    known = {offer.label: offer for offer in offers}
    clips: list[tuple[Offer, float, float, str]] = []
    seen: set[str] = set()
    for number, item in enumerate(_items(data, "klip", problems), start=1):
        label = item.get("label")
        offer = known.get(label) if isinstance(label, str) else None
        if offer is None:
            problems.append(f"Klip {number}: label {_quote(label)} tidak ada di daftar adegan.")
            continue
        if label in seen and not choice.boleh_ulang:
            problems.append(f"Klip {number}: {label} sudah dipakai di klip lain.")
            continue
        seen.add(offer.label)
        # Selisih pembulatan kecil dimaafkan, lalu dirapikan ke batas adegan.
        start = _time(item.get("mulai"), offer.mulai - 0.05, offer.selesai + 0.05)
        end = _time(item.get("selesai"), offer.mulai - 0.05, offer.selesai + 0.05)
        if start is None or end is None:
            problems.append(f"Klip {number}: waktu harus berada di dalam {label}, yaitu "
                            f"{offer.mulai:.2f} sampai {offer.selesai:.2f} detik.")
            continue
        start, end = max(start, offer.mulai), min(end, offer.selesai)
        if end - start < MIN_CLIP - 1e-6:
            problems.append(f"Klip {number}: durasi {label} minimal {MIN_CLIP:g} detik.")
            continue
        clips.append((offer, start, end, _text(item.get("alasan"), 200)))
    if not clips and not problems:
        problems.append('"klip" tidak boleh kosong.')
    if problems:
        raise AnswerError(problems)

    notes = []
    total = sum(end - start for _, start, end, _ in clips)
    scale = 1.0
    if total > choice.durasi * 1.1:
        scale = choice.durasi / total
        notes.append(f"Susunan AI {total:.1f} dtk, jadi tiap klip dipendekkan mendekati "
                     f"{choice.durasi:g} dtk.")
    result = replace(board, shots=(), persetujuan=None)
    for offer, start, end, reason in clips:
        end = start + max((end - start) * scale, MIN_CLIP)
        if offer.adegan.bersuara:
            start, end = snap_cuts(start, end, (offer.mulai, offer.selesai),
                                   results[offer.sumber])
        end = min(round(end, 3), board.sumber[offer.sumber].durasi)
        result = sb.add_shot(result, offer.sumber, round(start, 3), end)
        note = f"{offer.label}: {reason}" if reason else offer.label
        result = sb.change_shot(result, result.shots[-1].id, catatan=note)
    total = sum(shot.durasi for shot in result.shots)
    if total < choice.durasi * 0.9:
        notes.append(f"Durasinya {total:.1f} dari target {choice.durasi:g} dtk.")
    color = replace(board.pengaturan.warna, preset=choice.gaya.warna)
    result = sb.change_settings(result, warna=color)
    if summary := _text(data.get("ringkasan"), 500):
        notes.insert(0, f"Alur: {summary}")
    notes += [f"Kurang: {item}" for item in _texts(data.get("kurang"))]
    return result, notes


# --- Pemeriksaan nilai --------------------------------------------------------


def _items(data: Mapping[str, Any], name: str, problems: list[str]) -> list[dict[str, Any]]:
    value = data.get(name)
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        problems.append(f'"{name}" harus berupa daftar objek.')
        return []
    if len(value) > 2000:
        problems.append(f'"{name}" terlalu panjang.')
        return []
    return value


def _time(value: object, minimum: float, maximum: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    # NaN gagal pada perbandingan ini, jadi ikut ditolak.
    return float(value) if minimum <= value <= maximum else None


def _text(value: object, limit: int) -> str:
    """Teks satu baris tanpa karakter kendali, dipotong bila terlalu panjang."""
    if not isinstance(value, str):
        return ""
    text = "".join(char if char.isprintable() else " " for char in value)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _texts(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(text for item in value[:10] if (text := _text(item, 200)))


def _quote(value: object) -> str:
    return json.dumps(_text(value, 40) if isinstance(value, str) else None, ensure_ascii=False)
