"""Halaman review lokal: server kecil dari modul bawaan Python.

Hanya menerima koneksi dari komputer ini, memakai kode akses acak per sesi, dan
hanya menyajikan gambar serta hasil render milik satu proyek. Pekerjaan berat
dijalankan sebagai proses studio.py terpisah, sama seperti lewat terminal.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from editor.color import PRESETS
from editor.errors import EditorError, ValidationError

from .. import analysis, caption_ass, captions, speech, story, timeline
from .. import project as pj
from .. import storyboard as sb
from ..ai import manual
from ..ai.base import AnswerError
from ..frames import extract_frame

HOST = "127.0.0.1"
RESULT_FILE = "hasil.mp4"

_HERE = Path(__file__).resolve().parent
_STUDIO = _HERE.parents[1] / "studio.py"
_STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
_MAX_BODY = 2 * 1024 * 1024  # jawaban AI dan file ucapan bisa panjang
_MAX_UNDO = 50
_CAPTION_FILES = (captions.CAPTION_FILE, speech.SPEECH_FILE)  # ikut diurungkan
_LABEL = re.compile(r"V\d+-S\d+")
_SHEET = re.compile(r"/lembar/((?:tegak|mendatar)-\d{2}\.jpg)")
_MAX_FRAMES = 400  # gambar kecil yang disimpan di memori
_FRAME_SIZES = {"tegak": (270, 480), "mendatar": (480, 270)}
_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
        "media-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
}


class ConflictError(EditorError):
    """Storyboard sudah berubah sejak halaman dimuat."""


# --- Pekerjaan latar ----------------------------------------------------------


class Job:
    """Satu perintah studio.py di proses terpisah, dengan kemajuan dan pembatalan."""

    def __init__(self, kind: str, args: list[str], on_done: Callable[[Job], None]) -> None:
        self.kind = kind
        self.lines: list[str] = []
        self.is_stopped = False
        self._process = subprocess.Popen(
            [sys.executable, str(_STUDIO), *args],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"},
            # Grup sendiri, agar Ctrl+C di terminal ditangani server secara tertib.
            **({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
               else {"start_new_session": True}),
        )
        self._on_done = on_done
        self._thread = threading.Thread(target=self._follow, daemon=True)
        self._thread.start()

    @property
    def is_running(self) -> bool:
        return self._thread.is_alive()

    @property
    def has_failed(self) -> bool:
        return self._process.returncode not in (None, 0)

    def stop(self, timeout: float = 15) -> None:
        """Hentikan dengan tertib, agar file sementara ikut dibersihkan."""
        if self._process.poll() is None:
            self.is_stopped = True
            self._process.send_signal(
                signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGTERM
            )
            try:
                self._process.wait(timeout)
            except subprocess.TimeoutExpired:
                self._process.kill()
        self.wait(timeout)

    def wait(self, timeout: float | None = None) -> None:
        self._thread.join(timeout)

    def _follow(self) -> None:
        assert self._process.stdout is not None
        with self._process.stdout as stream:
            for line in stream:
                self.lines.append(line.rstrip())
        self._process.wait()
        self._on_done(self)

    def to_dict(self) -> dict[str, Any]:
        text = "\n".join(self.lines)
        if self.is_running:
            state, message = "berjalan", self.lines[-1] if self.lines else "Memulai"
        elif self.is_stopped:
            state, message = "dihentikan", "Dihentikan."
        elif self.has_failed:
            state, message = "gagal", text[text.rfind("Error: "):].removeprefix("Error: ")
        else:
            notes = [line for line in self.lines if line.startswith(("Catatan: ", "Peringatan: "))]
            state, message = "selesai", "\n".join(notes)
        found = re.match(r"Klip (\d+)/(\d+)", message) if state == "berjalan" else None
        progress = (int(found[1]) - 1) / int(found[2]) if found else None
        return {"jenis": self.kind, "status": state, "pesan": message, "kemajuan": progress}


# --- Proyek yang sedang direview ----------------------------------------------


@dataclass(frozen=True)
class _Snapshot:
    """Keadaan sebelum satu edit, untuk diurungkan."""

    board: sb.Storyboard
    files: tuple[bytes | None, ...]  # isi _CAPTION_FILES; None: filenya belum ada


class Review:
    """Keadaan satu sesi review. Setiap edit dibaca dari dan ditulis ke proyek.json."""

    def __init__(self, folder: Path) -> None:
        self.folder = pj.open_project(folder).folder
        self._lock = threading.RLock()
        self._undo: list[_Snapshot] = []
        self._last_version: str | None = None
        self._job: Job | None = None
        self._preview_of: str | None = None  # isi storyboard pada pratinjau sesi ini
        self._frames: OrderedDict[tuple, bytes] = OrderedDict()
        self._sample_folder = tempfile.TemporaryDirectory()
        self._sample: tuple | None = None  # contoh bergerak yang terakhir dibuat
        self._sample_lock = threading.Lock()
        self._frame_slots = threading.BoundedSemaphore(2)

    def close(self) -> None:
        if self._job is not None:
            self._job.stop()
        self._sample_folder.cleanup()

    # Keadaan untuk halaman

    def state(self) -> dict[str, Any]:
        with self._lock:
            project = self._open()
            board = project.board
            status = pj.source_status(project)
            data = sb.board_to_dict(board)
            preview = self.folder / timeline.PREVIEW_FILE
            result = self.folder / RESULT_FILE
            return {
                "versi": _version(project),
                "nama": board.nama,
                "folder": str(self.folder),
                "sumber": [
                    {"id": key, "nama": Path(source.lokasi).name, "durasi": source.durasi,
                     "status": status[key], "adegan": self._scenes(project, key)}
                    for key, source in board.sumber.items()
                ],
                "shots": data["shots"],
                "pengaturan": data["pengaturan"],
                "pilihan": {"bingkai": list(sb.FRAME_MODES), "warna": list(PRESETS)},
                "durasi": sum(board.frame_counts()) / float(board.pengaturan.frame_rate),
                "disetujui": self._is_approved(project, status),
                "bisa_urungkan": bool(self._undo),
                "pratinjau": self._media(preview) and {
                    **self._media(preview),
                    "cocok": None if self._preview_of is None
                    else self._preview_of == _content(project),
                },
                "hasil": self._media(result),
                "pekerjaan": self._job and self._job.to_dict(),
                "cerita": self._story(),
                "caption": self._caption(project),
            }

    @staticmethod
    def _caption(project: pj.Project) -> dict[str, Any]:
        """Caption tiap klip beserta katanya. Masalah di sini tidak menutup halaman lain."""
        board = project.board
        try:
            style = captions.load_style(project.folder)
            book = speech.load_speech(project.folder)
        except EditorError as error:
            return {"kesalahan": str(error)}
        look = asdict(style)
        font = look.pop("font")
        state = {
            "gaya": look, "font": Path(font).name if font else "Inter Bold",
            "huruf": list(captions.LETTERS), "siap_pakai": list(captions.PRESETS),
            "pilihan_gerak": {"masuk": list(caption_ass.ENTRANCES),
                              "kata": list(caption_ass.WORD_MOTIONS),
                              "keluar": list(caption_ass.EXITS)},
            "variasi_terbanyak": captions.MAX_VARIANTS, "klip": [], "kesalahan": None,
            "belum": [key for key in board.sumber if key not in book.sumber],
        }
        try:
            shots, offset = captions.shot_captions(project, style), 0
            for shot, frames, found in zip(board.shots, board.frame_counts(), shots):
                words = book.sumber[shot.sumber].kata if found else ()
                state["klip"].append({
                    "id": shot.id, "sumber": shot.sumber, "bisu": shot.bisu,
                    "awal": float(offset / board.pengaturan.frame_rate),
                    "caption": [
                        {"mulai": item.mulai, "selesai": item.selesai,
                         # Semua katanya sudah tampil, dan hurufnya belum merapat.
                         "lihat": max(item.selesai - 0.2, (item.kata[-1].mulai + item.selesai) / 2),
                         "kata": [{"nomor": piece.nomor, **asdict(words[piece.nomor - 1])}
                                  for piece in item.kata]}
                        for item in found
                    ],
                })
                offset += frames
            captions.make_scripts(project)
        except EditorError as error:
            state["kesalahan"] = str(error)
        return state

    def _story(self) -> dict[str, Any]:
        """Keadaan mode salin manual. Masalah di sini tidak menutup halaman lain."""
        try:
            state = story.load_story(self.folder)
            found = state.temuan
            return {
                "catatan": {
                    key: {"teks": note.teks, "ucapan": len(note.ucapan)}
                    for key, note in state.catatan.items()
                },
                "dicoret": list(state.dicoret),
                "permintaan": [
                    manual.read_request(self.folder, step) if code else None
                    for step, code in ((1, state.kode_analisis), (2, state.kode_storyboard))
                ],
                "folder": str(self.folder / manual.REQUEST_FOLDER),
                "lembar": sorted(
                    [file.name, file.stat().st_mtime_ns // 1_000_000]
                    for file in (self.folder / manual.REQUEST_FOLDER).glob("*.jpg")
                    if _SHEET.fullmatch(f"/lembar/{file.name}")
                ) if state.kode_analisis else [],
                "temuan": found and {**asdict(found), "gaya": [asdict(s) for s in found.gaya]},
                "pilihan": state.pilihan and asdict(state.pilihan),
                "jenis": list(story.load_kinds()),
            }
        except (EditorError, OSError) as error:
            return {"kesalahan": str(error)}

    def _open(self) -> pj.Project:
        project = pj.open_project(self.folder)
        version = _version(project)
        if version != self._last_version:
            # Diubah lewat terminal atau editor teks; urungan lama tidak berlaku lagi.
            if self._last_version is not None:
                self._undo.clear()
            self._last_version = version
        return project

    @staticmethod
    def _is_approved(project: pj.Project, status: dict[str, str]) -> bool:
        try:
            return sb.is_approved(project.board, pj.asset_prints(project)) and all(
                status[shot.sumber] == pj.OK for shot in project.board.shots
            )
        except EditorError:  # file musik, LUT, atau subtitle hilang
            return False

    @staticmethod
    def _media(file: Path) -> dict[str, Any] | None:
        try:
            return {"ubah": file.stat().st_mtime_ns // 1_000_000}
        except OSError:
            return None

    @staticmethod
    def _scenes(project: pj.Project, source_id: str) -> list[dict[str, Any]] | None:
        """Adegan dari analisis yang sudah ada di cache, atau None."""
        key = analysis._cache_key(project.board.sumber[source_id])
        result = analysis._load(project.cache, key)
        return result and [
            {"label": analysis.scene_label(source_id, index), "mulai": scene.mulai,
             "selesai": scene.selesai, "nilai": scene.nilai,
             "gambar": scene.wakil[0].waktu if scene.wakil else scene.mulai}
            for index, scene in enumerate(result.adegan)
        ]

    # Edit

    def edit(self, request: dict[str, Any]) -> None:
        """Terapkan satu edit. versi harus sama dengan yang terakhir dilihat pengguna."""
        with self._lock:
            project = self._open()
            self._check_free(request, "auto")
            action = request.get("aksi")
            if action == "urungkan":
                self._check_free(request, "transcribe")
                if not self._undo:
                    raise ValidationError("Tidak ada perubahan yang bisa diurungkan.")
                self._restore(project, self._undo[-1])
                self._undo.pop()
                return
            before = _snapshot(project)
            board = _apply(project, action, request.get("data"))
            if board != project.board:
                self._save(project, board)
                self._push_undo(before)

    def edit_caption(self, request: dict[str, Any]) -> None:
        """Ubah tampilan caption atau satu kata."""
        with self._lock:
            project = self._open()
            action = request.get("aksi")
            # Transkripsi yang berjalan menulis ke file kata yang sama.
            self._check_free(request, "auto", *(["transcribe"] if action == "kata" else []))
            before = _snapshot(project)
            _apply_caption(project, action, request.get("data"))
            if _snapshot(project) != before:
                self._last_version = _version(project)
                self._push_undo(before)

    def _check_free(self, request: dict[str, Any], *blocking: str) -> None:
        if request.get("versi") != self._last_version:
            raise ConflictError("Storyboard sudah berubah di tempat lain. Halaman dimuat ulang.")
        if self._job is not None and self._job.is_running and self._job.kind in blocking:
            raise ConflictError("Tunggu sampai pekerjaan yang berjalan selesai.")

    def tell_story(self, request: dict[str, Any]) -> list[str]:
        """Satu langkah mode salin manual. Kembalikan catatan untuk pengguna."""
        with self._lock:
            project = self._open()
            self._check_free(request, "auto", "ask")
            action, data = request.get("aksi"), request.get("data")
            if not isinstance(data, dict):
                raise ValidationError("Data harus berupa objek.")
            state = story.load_story(self.folder)
            notes: list[str] = []
            if action == "catatan":
                for name in ("sumber", "teks", "ucapan"):
                    if not isinstance(data.get(name), (str, type(None))):
                        raise ValidationError(f"Bagian {name} harus berupa teks.")
                state = story.set_note(
                    project.board, state, data.get("sumber"), data.get("teks"), data.get("ucapan")
                )
            elif action == "gaya":
                if state.temuan is None:
                    raise ValidationError("Masukkan jawaban permintaan 1 dulu.")
                choice = story.pick_style(
                    state.temuan, data.get("gaya"), data.get("jenis"), data.get("durasi"),
                    data.get("arahan", ""), data.get("boleh_ulang", False),
                )
                state, letter = story.ask_storyboard(
                    project, state, analysis.load_results(project), choice
                )
                manual.write_request(self.folder, letter)
            elif action == "jawaban":
                text = data.get("teks")
                if not isinstance(text, str) or len(text) > manual.MAX_ANSWER:
                    raise ValidationError("Jawaban harus berupa teks dan tidak terlalu panjang.")
                state, board, notes = story.take_answer(
                    project, state, analysis.load_results(project), text
                )
                if board is not None and board != project.board:
                    before = _snapshot(project)
                    self._save(project, board)
                    self._push_undo(before)
            else:
                raise ValidationError("Aksi tidak dikenal.")
            story.save_story(self.folder, state)
            return notes

    def _save(self, project: pj.Project, board: sb.Storyboard) -> None:
        self._last_version = _version(pj.save_project(project, board))

    def _restore(self, project: pj.Project, before: _Snapshot) -> None:
        try:
            for name, old, now in zip(_CAPTION_FILES, before.files, _snapshot(project).files):
                if old is None:
                    (self.folder / name).unlink(missing_ok=True)
                elif old != now:
                    pj._write_safely(self.folder / name, old)
        except OSError as error:
            raise EditorError(f"Gagal mengurungkan: {error.strerror}") from error
        self._save(project, before.board)

    def _push_undo(self, before: _Snapshot) -> None:
        self._undo.append(before)
        del self._undo[:-_MAX_UNDO]

    # Pekerjaan

    def start(self, request: dict[str, Any]) -> None:
        with self._lock:
            if self._job is not None and self._job.is_running:
                raise ConflictError("Masih ada pekerjaan yang berjalan.")
            project = self._open()
            if request.get("versi") != self._last_version:
                raise ConflictError("Storyboard sudah berubah di tempat lain. Halaman dimuat ulang.")
            kind, folder, before = request.get("jenis"), str(self.folder), _snapshot(project)
            content = _content(project)

            def done(job: Job) -> None:
                with self._lock:
                    if kind == "preview" and not job.has_failed:
                        self._preview_of = content
                    if kind == "auto" and not job.has_failed:
                        self._last_version = _version(pj.open_project(self.folder))
                        self._push_undo(before)

            if kind in ("preview", "analyze"):
                args = [kind, folder]
            elif kind == "ask":
                labels = request.get("coret")
                if not isinstance(labels, list) or not all(
                    isinstance(label, str) and _LABEL.fullmatch(label) for label in labels
                ):
                    raise ValidationError("Daftar adegan yang dicoret tidak terbaca.")
                args = ["ask", folder, "--coret", *labels]
            elif kind == "transcribe":
                language = request.get("bahasa")
                if not isinstance(language, str) or not re.fullmatch(r"[a-z]{2,3}", language):
                    raise ValidationError("Bahasa tidak dikenal.")
                args = ["transcribe", folder, "--bahasa", language]
            elif kind == "auto":
                length = request.get("durasi")
                args = ["auto", folder]
                if length is not None:
                    if isinstance(length, bool) or not isinstance(length, (int, float)):
                        raise ValidationError("Durasi target harus berupa angka.")
                    args.append(f"--durasi={length:g}")
            elif kind == "render":
                args = ["render", folder, "-o", str(self.folder / RESULT_FILE)]
                if request.get("timpa") is True:
                    args.append("--overwrite")
            else:
                raise ValidationError("Pekerjaan tidak dikenal.")
            self._job = Job(kind, args, done)

    def stop_job(self) -> None:
        job = self._job  # tanpa kunci: penutup pekerjaan juga membutuhkannya
        if job is not None:
            job.stop()

    # Gambar

    def frame(self, source_id: str, time: float) -> bytes:
        """Gambar JPEG kecil dari satu titik waktu di video sumber."""
        project = pj.open_project(self.folder)
        source = project.board.sumber.get(source_id)
        if source is None or not math.isfinite(time) or not 0 <= time <= source.durasi:
            raise ValidationError("Gambar tidak ditemukan.")
        time = round(time, 2)
        key = (source.sidik_jari, source.ukuran, time)
        with self._lock:
            if key in self._frames:
                self._frames.move_to_end(key)
                return self._frames[key]
        path = project.path_of(source.lokasi)
        with self._frame_slots, tempfile.TemporaryDirectory() as folder:
            info = pj.inspect_video(path)
            size = _FRAME_SIZES["tegak" if info.height > info.width else "mendatar"]
            # Di ujung video tidak ada gambar lagi; ambil yang terakhir.
            latest = max(info.duration - 1.5 / max(info.fps, 1), 0)
            image = extract_frame(
                path, info, min(time, latest), size, Path(folder, "frame.jpg")
            ).read_bytes()
        with self._lock:
            self._frames[key] = image
            while len(self._frames) > _MAX_FRAMES:
                self._frames.popitem(last=False)
        return image


    def caption_frame(self, shot_id: str, time: float) -> bytes:
        """Gambar JPEG satu klip beserta captionnya, sama seperti di pratinjau."""
        with self._frame_slots, tempfile.TemporaryDirectory() as folder:
            return timeline.render_caption_sample(
                pj.open_project(self.folder), shot_id, time, Path(folder, "caption.jpg")
            ).read_bytes()

    def caption_video(self, shot_id: str, start: float, end: float) -> Path:
        """Contoh bergerak. Browser meminta file yang sama berkali-kali, jadi disimpan."""
        project = pj.open_project(self.folder)
        key = (_version(project), shot_id, start, end)
        file = Path(self._sample_folder.name, "contoh.mp4")
        with self._sample_lock:
            if self._sample != key:
                self._sample = None
                timeline.render_caption_sample(project, shot_id, start, file, end)
                self._sample = key
        return file


def _apply_caption(project: pj.Project, action: object, data: object) -> None:
    if not isinstance(data, dict):
        raise ValidationError("Data edit harus berupa objek.")
    if action == "gaya":
        style = captions.load_style(project.folder)
        # Font dipilih lewat terminal, sama seperti musik dan file pendukung lain.
        if "font" in data:
            raise ValidationError("Tidak bisa diubah: font")
        changed = captions.change_style(style, data)
        if changed != style:
            captions.save_style(project.folder, changed)
    elif action == "kata":
        kinds = {"sumber": str, "nomor": int, "teks": str, "mulai": (int, float),
                 "selesai": (int, float), "tekan": bool, "baru": bool}
        for name, value in data.items():
            if name not in kinds:
                raise ValidationError(f"Tidak bisa diubah: {name}")
            if not isinstance(value, kinds[name]) or (
                isinstance(value, bool) and kinds[name] is not bool
            ):
                raise ValidationError(f"Isian {name} tidak terbaca.")
        source_id = data.get("sumber", "")
        book = speech.load_speech(project.folder)
        found = speech.words_of(project, book, source_id)
        changed = speech.edit_words(
            found, data.get("nomor", 0), text=data.get("teks"), start=data.get("mulai"),
            end=data.get("selesai"), duration=project.board.sumber[source_id].durasi,
            emphasis=data.get("tekan"), opens=data.get("baru"),
        )
        speech.save_speech(
            project.folder, replace(book, sumber={**book.sumber, source_id: changed})
        )
    else:
        raise ValidationError("Aksi tidak dikenal.")


def _apply(project: pj.Project, action: object, data: object) -> sb.Storyboard:
    """Jalankan satu aksi edit. Nilainya diperiksa oleh modul storyboard."""
    board = project.board
    if not isinstance(data, dict):
        raise ValidationError("Data edit harus berupa objek.")

    def only(*allowed: str) -> dict[str, Any]:
        if unknown := data.keys() - set(allowed):
            raise ValidationError(f"Tidak bisa diubah: {', '.join(sorted(unknown))}")
        return data

    if action == "pindah":
        only("id", "urutan")
        return sb.move_shot(board, data.get("id"), data.get("urutan"))
    if action == "buang":
        only("id")
        return sb.remove_shot(board, data.get("id"))
    if action == "tambah":
        only("sumber", "mulai", "selesai", "urutan")
        if not isinstance(data.get("sumber"), str):
            raise ValidationError("Video tidak ditemukan di proyek.")
        return sb.add_shot(board, data.get("sumber"), data.get("mulai", 0.0),
                           data.get("selesai"), data.get("urutan"))
    if action == "klip":
        changes = dict(only("id", "mulai", "selesai", "volume_db", "bisu", "catatan"))
        return sb.change_shot(board, changes.pop("id", None), **changes)
    if action == "pengaturan":
        changes = dict(only("lebar", "tinggi", "fps", "bingkai", "target_lufs", "fade_awal",
                            "fade_akhir", "warna", "volume_musik"))
        settings = board.pengaturan
        if "warna" in changes:
            changes["warna"] = sb.ColorChoice(changes["warna"], settings.warna.lut)
        if "volume_musik" in changes:
            changes["musik"] = sb.Music(settings.musik.file, changes.pop("volume_musik"))
        return sb.change_settings(board, **changes)
    if action == "setujui":
        only()
        timeline.check_project(project)
        time = datetime.now().astimezone().isoformat(timespec="seconds")
        return sb.approve(board, pj.asset_prints(project), time)
    raise ValidationError("Aksi tidak dikenal.")


def _snapshot(project: pj.Project) -> _Snapshot:
    files = []
    for name in _CAPTION_FILES:
        try:
            files.append((project.folder / name).read_bytes())
        except FileNotFoundError:
            files.append(None)
        except OSError as error:
            raise EditorError(f"Gagal membaca {name}: {error.strerror}") from error
    return _Snapshot(project.board, tuple(files))


def _version(project: pj.Project) -> str:
    parts = (project.saved, *_snapshot(project).files)
    return hashlib.sha256(b"".join(
        hashlib.sha256(part or b"").digest() for part in parts
    )).hexdigest()[:16]


def _content(project: pj.Project) -> str:
    """Isi yang terlihat di pratinjau, untuk tahu apakah pratinjau masih sesuai."""
    try:
        caption = captions.caption_print(project)
    except EditorError:
        caption = "rusak"
    return sb.content_hash(project.board, {} if caption is None else {"caption": caption})


# --- Server -------------------------------------------------------------------


class ReviewServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, folder: Path, port: int = 0) -> None:
        self.review = Review(folder)
        self.code = secrets.token_urlsafe(24)
        super().__init__((HOST, port), _Handler)
        self.origin = f"http://{HOST}:{self.server_port}"
        self.cookie = f"kode_{self.server_port}"

    @property
    def url(self) -> str:
        return f"{self.origin}/masuk?kode={self.code}"

    def server_bind(self) -> None:
        # HTTPServer mencari nama komputer lewat DNS di sini. Itu tidak diperlukan.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = HOST, self.server_address[1]

    def server_close(self) -> None:
        super().server_close()
        self.review.close()

    def handle_error(self, request: object, client_address: object) -> None:
        # Browser yang menutup koneksi lebih awal bukan kesalahan.
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            super().handle_error(request, client_address)


class _Handler(BaseHTTPRequestHandler):
    server: ReviewServer
    protocol_version = "HTTP/1.1"
    server_version = "studio"
    sys_version = ""
    timeout = 60

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        if not self._is_local():
            return
        if url.path == "/masuk":
            self._sign_in(query.get("kode", [""])[0])
            return
        if not self._is_signed_in():
            return
        review = self.server.review
        if url.path in _STATIC:
            name, kind = _STATIC[url.path]
            self._send(HTTPStatus.OK, (_HERE / name).read_bytes(), kind)
        elif url.path == "/api/keadaan":
            self._answer(lambda: None)
        elif url.path == "/gambar":
            self._send_frame(query, review.frame, "sumber")
        elif url.path == "/caption.jpg":
            self._send_frame(query, review.caption_frame, "klip")
        elif url.path == "/caption.mp4":
            self._send_sample(query)
        elif match := _SHEET.fullmatch(url.path):
            self._send_sheet(match[1])
        elif url.path in ("/pratinjau.mp4", "/hasil.mp4"):
            name = timeline.PREVIEW_FILE if url.path == "/pratinjau.mp4" else RESULT_FILE
            self._send_video(review.folder / name)
        else:
            self._error(HTTPStatus.NOT_FOUND, "Tidak ditemukan.")

    def do_POST(self) -> None:
        if not self._is_local() or not self._is_signed_in():
            return
        # Halaman dari situs lain tidak boleh mengirim perintah lewat browser pengguna.
        if (self.headers.get("Origin") != self.server.origin
                or self.headers.get_content_type() != "application/json"):
            self._error(HTTPStatus.FORBIDDEN, "Permintaan ditolak.")
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if not 0 <= length <= _MAX_BODY:
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Permintaan terlalu besar.")
            return
        try:
            data = json.loads(self.rfile.read(length))
        except (ValueError, RecursionError):
            data = None
        if not isinstance(data, dict):
            self._error(HTTPStatus.BAD_REQUEST, "Permintaan tidak terbaca.")
            return
        review = self.server.review
        path = urlsplit(self.path).path
        if path == "/api/edit":
            self._answer(lambda: review.edit(data))
        elif path == "/api/caption":
            self._answer(lambda: review.edit_caption(data))
        elif path == "/api/cerita":
            self._answer(lambda: review.tell_story(data))
        elif path == "/api/mulai":
            self._answer(lambda: review.start(data))
        elif path == "/api/hentikan":
            self._answer(review.stop_job)
        else:
            self._error(HTTPStatus.NOT_FOUND, "Tidak ditemukan.")

    # Pemeriksaan akses

    def _is_local(self) -> bool:
        # Mencegah situs lain menyamar lewat nama domain yang diarahkan ke komputer ini.
        if self.headers.get("Host") == self.server.origin.removeprefix("http://"):
            return True
        self._error(HTTPStatus.FORBIDDEN, "Alamat tidak dikenal.")
        return False

    def _is_signed_in(self) -> bool:
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get(self.server.cookie)
        except CookieError:
            cookie = None
        if cookie is not None and self._is_code(cookie.value):
            return True
        self._error(HTTPStatus.FORBIDDEN, "Buka halaman lewat alamat yang tampil di terminal.")
        return False

    def _is_code(self, value: str) -> bool:
        return secrets.compare_digest(value.encode(), self.server.code.encode())

    def _sign_in(self, code: str) -> None:
        if not self._is_code(code):
            self._error(HTTPStatus.FORBIDDEN, "Kode akses salah.")
            return
        # Pindah ke alamat tanpa kode, agar kodenya tidak tertinggal di layar.
        self._send(HTTPStatus.SEE_OTHER, b"", "text/plain", {
            "Location": "/",
            "Set-Cookie": f"{self.server.cookie}={code}; HttpOnly; SameSite=Strict; Path=/",
        })

    # Jawaban

    def _answer(self, action: Callable[[], list[str] | None]) -> None:
        """Jalankan aksi, lalu kirim keadaan terbaru."""
        review = self.server.review
        try:
            notes = action()
            body, status = {**review.state(), "catatan": notes or []}, HTTPStatus.OK
        except ConflictError as error:
            body, status = {"kesalahan": str(error)}, HTTPStatus.CONFLICT
        except AnswerError as error:
            body = {"kesalahan": str(error), "perbaikan": error.perbaikan}
            status = HTTPStatus.BAD_REQUEST
        except EditorError as error:
            body, status = {"kesalahan": str(error)}, HTTPStatus.BAD_REQUEST
        self._send(status, json.dumps(body, ensure_ascii=False).encode(), "application/json")

    def _send_sheet(self, name: str) -> None:
        try:
            image = (self.server.review.folder / manual.REQUEST_FOLDER / name).read_bytes()
        except OSError:
            self._error(HTTPStatus.NOT_FOUND, "Gambar tidak ditemukan.")
            return
        self._send(HTTPStatus.OK, image, "image/jpeg")

    def _send_frame(
        self, query: dict[str, list[str]], make: Callable[[str, float], bytes], name: str
    ) -> None:
        try:
            time = float(query.get("waktu", [""])[0])
            image = make(query.get(name, [""])[0], time)
        except (ValueError, EditorError):
            self._error(HTTPStatus.NOT_FOUND, "Gambar tidak ditemukan.")
            return
        self._send(HTTPStatus.OK, image, "image/jpeg", {"Cache-Control": "private, max-age=3600"})

    def _send_sample(self, query: dict[str, list[str]]) -> None:
        try:
            start, end = (float(query.get(name, [""])[0]) for name in ("mulai", "selesai"))
            file = self.server.review.caption_video(query.get("klip", [""])[0], start, end)
        except (ValueError, EditorError):
            self._error(HTTPStatus.NOT_FOUND, "Contoh tidak bisa dibuat.")
            return
        self._send_video(file)

    def _send_video(self, file: Path) -> None:
        """Kirim file video, sebagian bila diminta, agar bisa digeser di pemutar."""
        try:
            info = file.stat()
        except OSError:
            self._error(HTTPStatus.NOT_FOUND, "Video belum dibuat.")
            return
        size = info.st_size
        start, end, status = 0, size - 1, HTTPStatus.OK
        headers = {"Accept-Ranges": "bytes"}
        if match := re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "")):
            first, last = match.groups()
            if first:
                start, end = int(first), min(int(last or end), end)
            elif last:
                start = max(size - int(last), 0)
            if start > end:
                self._error(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, "Bagian tidak ada.",
                            {"Content-Range": f"bytes */{size}"})
                return
            status = HTTPStatus.PARTIAL_CONTENT
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        self._start(status, "video/mp4", end - start + 1, headers)
        while start <= end:
            # Dibuka sebentar per bagian: di Windows, file yang sedang terbuka tidak
            # bisa diganti oleh pratinjau atau render berikutnya.
            chunk = b""
            with contextlib.suppress(OSError), file.open("rb") as stream:
                now = os.fstat(stream.fileno())
                if (now.st_size, now.st_mtime_ns) == (size, info.st_mtime_ns):
                    stream.seek(start)
                    chunk = stream.read(min(end - start + 1, 1024 * 1024))
            if not chunk:  # sudah diganti; jangan campur isi dua video
                self.close_connection = True
                return
            self.wfile.write(chunk)
            start += len(chunk)

    def _error(self, status: HTTPStatus, message: str, headers: dict[str, str] | None = None) -> None:
        self.close_connection = True  # isi permintaan mungkin belum dibaca
        body = json.dumps({"kesalahan": message}, ensure_ascii=False).encode()
        self._send(status, body, "application/json", {**(headers or {}), "Connection": "close"})

    def _send(
        self, status: HTTPStatus, body: bytes, kind: str, headers: dict[str, str] | None = None
    ) -> None:
        self._start(status, kind, len(body), headers or {})
        self.wfile.write(body)

    def _start(self, status: HTTPStatus, kind: str, length: int, headers: dict[str, str]) -> None:
        self.send_response(status)
        for name, value in {
            **_HEADERS, "Cache-Control": "no-store", "Content-Type": kind,
            "Content-Length": str(length), **headers,
        }.items():
            self.send_header(name, value)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        """Permintaan tidak dicatat; alamat masuk berisi kode akses."""
