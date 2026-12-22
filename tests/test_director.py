"""Pengujian editor proyek (tahap 1) dengan render sungguhan pada video buatan."""

import array
import contextlib
import http.client
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import studio  # noqa: E402
from director import analysis as an  # noqa: E402
from director import frames as fr  # noqa: E402
from director import project as pj  # noqa: E402
from director import storyboard as sb  # noqa: E402
from director import timeline as tl  # noqa: E402
from director import story as st  # noqa: E402
from director import web  # noqa: E402
from director.ai import base, manual  # noqa: E402
from editor import ffmpeg  # noqa: E402
from editor.errors import EditorError, FFmpegError, ValidationError  # noqa: E402

SRT = "1\n00:00:00,000 --> 00:00:09,000\nHalo dunia\n"
# Mesin menyeragamkan warna ke BT.709, jadi video acuan dikonversi dengan cara sama.
TO_BT709 = "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p"
IDENTITY_LUT = "LUT_3D_SIZE 2\n" + "".join(
    f"{r} {g} {b}\n" for b in (0, 1) for g in (0, 1) for r in (0, 1)
)


def ffmpeg_raw(*args):
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-y", *map(str, args)],
        check=True, capture_output=True,
    ).stdout


def make_video(path, size="320x240", duration=2, fps=25, tone=440, sound=None, extra=()):
    """Video uji bergerak. sound = durasi audio bila berbeda dari gambar."""
    args = ["-f", "lavfi", "-i", f"testsrc2=s={size}:r={fps}:d={duration}"]
    if tone:
        args += ["-f", "lavfi", "-i", f"sine=f={tone}:d={sound or duration}"]
    ffmpeg_raw(*args, "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
               *extra, path)
    return path


def make_board(**settings):
    """Storyboard contoh: V01 (4 dtk) dipakai shot-01, V02 (2 dtk) dipakai shot-02."""
    board = sb.Storyboard("contoh", sb.Settings(lebar=320, tinggi=240, fps=25, **settings))
    for name, duration in (("a", 4.0), ("b", 2.0)):
        board, source_id = sb.add_source(board, sb.Source(f"{name}.mp4", 10, name, duration))
        board = sb.add_shot(board, source_id)
    return board


def order(board):
    return [shot.id for shot in board.shots]


class StoryboardTests(unittest.TestCase):
    def setUp(self):
        self.board = make_board()

    def test_add_source_reuses_same_content(self):
        same = sb.Source("lain/a.mp4", 10, "a", 4.0)
        board, source_id = sb.add_source(self.board, same)
        self.assertEqual((board, source_id), (self.board, "V01"))
        board, source_id = sb.add_source(self.board, replace(same, sidik_jari="c"))
        self.assertEqual((source_id, len(board.sumber)), ("V03", 3))

    def test_add_shot(self):
        board = sb.add_shot(self.board, "V01", 1, 2, position=1)
        self.assertEqual(order(board), ["shot-03", "shot-01", "shot-02"])
        self.assertEqual((board.shots[0].mulai, board.shots[0].selesai), (1, 2))
        for args in (("V09",), ("V01", 3, 5), ("V01", 2, 1), ("V01", 0, 1, 0), ("V01", 0, 1, 4)):
            with self.subTest(args), self.assertRaises(ValidationError):
                sb.add_shot(self.board, *args)

    def test_new_shot_id_is_never_a_duplicate(self):
        board = sb.add_shot(sb.remove_shot(self.board, "shot-01"), "V01")
        self.assertEqual(order(board), ["shot-02", "shot-03"])

    def test_remove_shot_keeps_source(self):
        board = sb.remove_shot(self.board, "shot-01")
        self.assertEqual(order(board), ["shot-02"])
        self.assertIn("V01", board.sumber)
        with self.assertRaises(ValidationError):
            sb.remove_shot(board, "shot-01")

    def test_move_shot(self):
        board = sb.add_shot(self.board, "V01")
        self.assertEqual(order(sb.move_shot(board, "shot-03", 1)), ["shot-03", "shot-01", "shot-02"])
        self.assertEqual(order(sb.move_shot(board, "shot-01", 3)), ["shot-02", "shot-03", "shot-01"])
        for position in (0, 4, -1, 1.5, True):
            with self.subTest(position), self.assertRaises(ValidationError):
                sb.move_shot(board, "shot-01", position)

    def test_change_shot(self):
        board = sb.change_shot(self.board, "shot-01", mulai=1.5, volume_db=-3, bisu=True)
        self.assertEqual((board.shots[0].durasi, board.shots[0].bisu), (2.5, True))
        for changes in ({"mulai": 4}, {"selesai": 4.5}, {"mulai": -1}, {"mulai": float("nan")},
                        {"volume_db": 99}, {"bisu": 1}, {"catatan": None}, {"mulai": "1"}):
            with self.subTest(changes), self.assertRaises(ValidationError):
                sb.change_shot(self.board, "shot-01", **changes)

    def test_change_settings(self):
        board = sb.change_settings(self.board, bingkai="penuh", fade_akhir=0.5)
        self.assertEqual((board.pengaturan.bingkai, board.pengaturan.fade_akhir), ("penuh", 0.5))
        for changes in ({"lebar": 321}, {"lebar": 0}, {"tinggi": 240.0}, {"fps": 0}, {"fps": True},
                        {"bingkai": "x"}, {"target_lufs": 0}, {"fade_awal": -1}, {"subtitle": ""}):
            with self.subTest(changes), self.assertRaises(ValidationError):
                sb.change_settings(self.board, **changes)
        with self.assertRaises(ValidationError):
            sb.ColorChoice(preset="ungu")
        with self.assertRaises(ValidationError):
            sb.Music(volume=3)

    def test_rejected_edit_leaves_board_untouched(self):
        before = sb.board_to_dict(self.board)
        with self.assertRaises(ValidationError):
            sb.change_shot(self.board, "shot-02", selesai=99)
        self.assertEqual(sb.board_to_dict(self.board), before)

    def test_frame_rate_and_counts(self):
        for fps, expected in ((25, Fraction(25)), (29.97, Fraction(30000, 1001)),
                              (23.976, Fraction(24000, 1001)), (59.94, Fraction(60000, 1001)),
                              (12.5, Fraction(25, 2))):
            with self.subTest(fps):
                settings = replace(self.board.pengaturan, fps=fps)
                self.assertEqual(settings.frame_rate, expected)
        board = sb.change_shot(self.board, "shot-01", mulai=1, selesai=2.02)
        self.assertEqual(board.frame_counts(), [26, 50])

    def test_check_renderable(self):
        sb.check_renderable(make_board(fade_awal=4, fade_akhir=2))
        single = sb.remove_shot(make_board(fade_awal=1.5, fade_akhir=1), "shot-01")
        empty = sb.remove_shot(single, "shot-02")
        for board in (empty, single, make_board(fade_awal=5), make_board(fade_akhir=3)):
            with self.subTest(board), self.assertRaises(ValidationError):
                sb.check_renderable(board)

    def test_content_hash(self):
        base = sb.content_hash(self.board, {})
        moved = {**self.board.sumber, "V01": replace(self.board.sumber["V01"], lokasi="x/a.mp4")}
        approved = replace(self.board, persetujuan=sb.Approval(base, "kini"))
        self.assertEqual(sb.content_hash(replace(self.board, sumber=moved), {}), base)
        self.assertEqual(sb.content_hash(approved, {}), base)
        for board, assets in (
            (sb.move_shot(self.board, "shot-01", 2), {}),
            (sb.change_shot(self.board, "shot-01", mulai=0.5), {}),
            (sb.change_settings(self.board, fps=30), {}),
            (self.board, {"musik": "lain"}),
        ):
            self.assertNotEqual(sb.content_hash(board, assets), base)

    def test_approval(self):
        board = sb.approve(self.board, {"musik": "a"}, "kini")
        self.assertTrue(sb.is_approved(board, {"musik": "a"}))
        self.assertFalse(sb.is_approved(self.board, {"musik": "a"}))
        self.assertFalse(sb.is_approved(board, {"musik": "b"}))
        self.assertFalse(sb.is_approved(sb.move_shot(board, "shot-01", 2), {"musik": "a"}))
        with self.assertRaises(ValidationError):
            sb.approve(make_board(fade_awal=9), {}, "kini")

    def test_json_round_trip(self):
        board = sb.change_settings(
            self.board, fps=29.97, bingkai="tepi-buram",
            warna=sb.ColorChoice("hangat", "/x/gaya.cube"), musik=sb.Music("/x/lagu.mp3", 0.35),
            subtitle="/x/teks.srt", target_lufs=None, fade_awal=0.25, fade_akhir=0.5,
        )
        board = sb.change_shot(board, "shot-02", mulai=0.1 + 0.2, volume_db=-4.5, catatan="é 🎬")
        board = replace(sb.move_shot(board, "shot-02", 1), persetujuan=sb.Approval("h", "kini"))
        self.assertEqual(sb.board_from_dict(json.loads(json.dumps(sb.board_to_dict(board)))), board)

    def test_bad_json_is_rejected(self):
        def broken(change):
            data = json.loads(json.dumps(sb.board_to_dict(self.board)))
            change(data)
            return data

        changes = {
            "versi baru": lambda d: d.update(versi=2),
            "versi salah": lambda d: d.update(versi="1"),
            "kunci asing": lambda d: d.update(lain=1),
            "kunci kurang": lambda d: d["shots"][0].pop("mulai"),
            "shots bukan daftar": lambda d: d.update(shots={}),
            "sumber bukan objek": lambda d: d.update(sumber=[]),
            "klip bukan objek": lambda d: d["shots"].append(1),
            "warna bukan objek": lambda d: d["pengaturan"].update(warna=None),
            "sumber tak dikenal": lambda d: d["shots"][0].update(sumber="V09"),
            "id ganda": lambda d: d["shots"][0].update(id="shot-02"),
            "melewati durasi": lambda d: d["shots"][0].update(selesai=9),
            "angka raksasa": lambda d: d["shots"][0].update(selesai=10**400),
            "ukuran raksasa": lambda d: d["pengaturan"].update(lebar=10**400),
            "nama kosong": lambda d: d.update(nama=" "),
        }
        for name, change in changes.items():
            with self.subTest(name), self.assertRaises(ValidationError):
                sb.board_from_dict(broken(change))
        for data in ([], None, {}, "x"):
            with self.subTest(data), self.assertRaises(ValidationError):
                sb.board_from_dict(data)


class DirectorTestCase(unittest.TestCase):
    """Folder sementara per tes, dan video uji yang dipakai bersama."""

    @classmethod
    def setUpClass(cls):
        cls.shared = Path(tempfile.mkdtemp()).resolve()
        cls.addClassCleanup(shutil.rmtree, cls.shared)
        cls.a = make_video(cls.shared / "klip2.mp4")
        cls.b = make_video(cls.shared / "klip10.mp4", "240x320", 1, 30, tone=880)

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.dir)
        self.folder = self.dir / "proyek"

    def new(self, *videos, **settings):
        project, _ = pj.create_project(self.folder, "uji", videos or (self.a, self.b))
        return self.save(project, sb.change_settings(project.board, **settings))

    def save(self, project, board):
        return pj.save_project(project, board)


class ProjectTests(DirectorTestCase):
    def test_create_from_folder(self):
        broken = self.shared / "rusak.mp4"
        broken.write_bytes(b"bukan video" * 100)
        self.addCleanup(broken.unlink)
        project, warnings = pj.create_project(self.folder, "uji", [self.shared])
        board = project.board
        self.assertEqual([Path(s.lokasi).name for s in board.sumber.values()],
                         ["klip2.mp4", "klip10.mp4"])
        self.assertEqual([(s.mulai, s.selesai) for s in board.shots], [(0, 2), (0, 1)])
        settings = board.pengaturan
        self.assertEqual((settings.lebar, settings.tinggi, settings.fps), (320, 240, 25))
        self.assertEqual(len(warnings), 1)
        self.assertIn("rusak.mp4", warnings[0])

    def test_create_refuses(self):
        self.new()
        broken = self.dir / "rusak.mp4"
        broken.write_bytes(b"x" * 100)
        empty = self.dir / "kosong"
        empty.mkdir()
        blocker = self.dir / "file"
        blocker.touch()
        for folder, video in ((self.folder, self.a), (self.dir / "x", broken),
                              (self.dir / "x", empty), (self.dir / "x", self.dir / "hilang.mp4"),
                              (blocker, self.a)):
            with self.subTest(folder=folder, video=video), self.assertRaises(EditorError):
                pj.create_project(folder, "uji", [video])
        self.assertFalse((self.dir / "x").exists())

    def test_reopen_in_new_process_is_identical(self):
        project = self.new(fps=29.97, bingkai="penuh", fade_akhir=0.5, target_lufs=None)
        board = sb.change_shot(project.board, "shot-01", mulai=0.1 + 0.2, catatan="é 🎬")
        project = self.save(project, sb.move_shot(board, "shot-02", 1))
        code = (
            "import sys; from director import project as p; "
            "sys.stdout.buffer.write(repr(p.open_project(sys.argv[1]).board).encode())"
        )
        result = subprocess.run([sys.executable, "-c", code, str(self.folder)], cwd=ROOT,
                                check=True, capture_output=True)
        self.assertEqual(result.stdout.decode(), repr(project.board))
        self.assertEqual(pj.open_project(self.folder / pj.PROJECT_FILE).board, project.board)

    def test_backup_keeps_previous_version(self):
        project = self.new()
        before = (self.folder / pj.PROJECT_FILE).read_bytes()
        project = self.save(project, sb.move_shot(project.board, "shot-01", 2))
        self.assertEqual((self.folder / pj.BACKUP_FILE).read_bytes(), before)
        self.save(project, project.board)  # tanpa perubahan, cadangan tidak tergeser
        self.assertEqual((self.folder / pj.BACKUP_FILE).read_bytes(), before)

    def test_failed_save_keeps_old_project(self):
        project = self.new()
        before = (self.folder / pj.PROJECT_FILE).read_bytes()
        changed = sb.move_shot(project.board, "shot-01", 2)
        for target in ("os.fsync", "pathlib.Path.replace"):
            with self.subTest(target), mock.patch(target, side_effect=OSError(28, "Disk penuh")):
                with self.assertRaises(EditorError):
                    pj.save_project(project, changed)
            self.assertEqual((self.folder / pj.PROJECT_FILE).read_bytes(), before)
            self.assertEqual(list(self.folder.glob("*.partial")) + list(self.folder.glob(".*")), [])

    def test_save_refuses_when_file_changed_outside(self):
        project = self.new()
        self.save(project, sb.move_shot(project.board, "shot-01", 2))
        with self.assertRaises(EditorError):
            self.save(project, sb.remove_shot(project.board, "shot-01"))
        self.assertEqual(len(pj.open_project(self.folder).board.shots), 2)

    def test_broken_project_is_refused_and_untouched(self):
        self.new()
        file = self.folder / pj.PROJECT_FILE
        newer = json.dumps({**json.loads(file.read_text("utf-8")), "versi": 99}).encode()
        for content in (b"", b"{", b"\xff\xfe", b"[" * 100000, newer):
            file.write_bytes(content)
            with self.subTest(content[:10]), self.assertRaises(ValidationError):
                pj.open_project(self.folder)
            self.assertEqual(file.read_bytes(), content)
        with self.assertRaises(ValidationError):
            pj.open_project(self.dir / "tidak-ada")

    def test_missing_video_and_relink(self):
        video = shutil.copy(self.a, self.dir / "asal.mp4")
        project = self.new(video)
        project = self.save(project, sb.approve(project.board, {}, "kini"))
        Path(video).rename(self.dir / "pindah.mp4")
        project = pj.open_project(self.folder)
        self.assertEqual(pj.source_status(project), {"V01": pj.MISSING})
        with self.assertRaises(ValidationError):
            pj.relink(project, "V01", self.b)
        project = self.save(project, pj.relink(project, "V01", self.dir / "pindah.mp4"))
        self.assertEqual(pj.source_status(project), {"V01": pj.OK})
        self.assertTrue(sb.is_approved(project.board, {}))
        with self.assertRaises(ValidationError):
            pj.relink(project, "V09", self.b)

    def test_changed_video(self):
        video = self.dir / "asal.mp4"
        shutil.copy(self.b, video)
        project = self.new(video)
        project = self.save(project, sb.approve(project.board, {}, "kini"))
        shutil.copy(self.a, video)
        self.assertEqual(pj.source_status(project), {"V01": pj.CHANGED})
        board = pj.relink(project, "V01", video, accept_changed=True)
        self.assertEqual((board.persetujuan, board.sumber["V01"].durasi), (None, 2))
        # Video pengganti yang lebih pendek daripada titik potong ditolak.
        long = self.save(project, board)
        long = self.save(long, sb.change_shot(board, "shot-01", selesai=2))
        with self.assertRaises(ValidationError):
            pj.relink(long, "V01", self.b, accept_changed=True)

    def test_project_folder_can_move_with_videos(self):
        base = self.dir / "semua"
        base.mkdir()
        shutil.copy(self.a, base)
        pj.create_project(base / "proyek", "uji", [base / self.a.name])
        base.rename(self.dir / "baru")
        moved = pj.open_project(self.dir / "baru" / "proyek")
        self.assertEqual(moved.board.sumber["V01"].lokasi, "../klip2.mp4")
        self.assertEqual(pj.source_status(moved), {"V01": pj.OK})

    def test_location_on_another_drive_is_absolute(self):
        with mock.patch("os.path.relpath", side_effect=ValueError):
            self.assertEqual(pj.to_location(self.dir, self.a), self.a.as_posix())

    def test_add_video(self):
        project = self.new(self.a)
        board = pj.add_video(project, self.b, 0.2, 0.8, position=1)
        self.assertEqual([shot.sumber for shot in board.shots], ["V02", "V01"])
        board = pj.add_video(project, self.a)
        self.assertEqual([shot.sumber for shot in board.shots], ["V01", "V01"])

    def test_fingerprint(self):
        file = self.dir / "besar"
        for size in (10, 5 * 1024 * 1024):
            data = bytearray(size)
            file.write_bytes(data)
            prints = {pj.fingerprint(file)}
            for position in (0, size // 2, size - 1):
                data[position] ^= 1
                file.write_bytes(data)
                prints.add(pj.fingerprint(file))
            self.assertEqual(len(prints), 4)
        with self.assertRaises(EditorError):
            pj.fingerprint(self.dir / "hilang")

    def test_duration_is_where_the_picture_ends(self):
        for name in ("panjang.mp4", "panjang.mkv"):
            video = make_video(self.dir / name, duration=1, sound=2)
            with self.subTest(name):
                self.assertAlmostEqual(pj.inspect_video(video).duration, 1, delta=0.03)

    def test_inspect_video_reads_hdr(self):
        hdr = make_video(self.dir / "hdr.mp4", duration=1, extra=(
            "-x264-params", "colorprim=bt2020:transfer=arib-std-b67:colormatrix=bt2020nc"))
        self.assertTrue(pj.inspect_video(hdr).is_hdr)
        self.assertFalse(pj.inspect_video(self.a).is_hdr)

    def test_default_rate_is_rounded_to_common_rate(self):
        info = pj.inspect_video(self.a)
        for fps, expected in ((59.97, 59.94), (30.01, 30), (15, 15), (240, 30), (0, 30)):
            with self.subTest(fps):
                self.assertEqual(pj._default_settings(replace(info, fps=fps)).fps, expected)

    def test_assets(self):
        lut = self.dir / "gaya.cube"
        lut.write_text(IDENTITY_LUT)
        location = pj.to_location(self.folder, lut)
        project = self.new(warna=sb.ColorChoice("netral", location))
        self.assertEqual(pj.assets_of(project), {"lut": lut})
        before = pj.asset_prints(project)
        lut.write_text(IDENTITY_LUT + "\n")
        self.assertNotEqual(pj.asset_prints(project), before)
        lut.unlink()
        with self.assertRaises(ValidationError):
            pj.assets_of(project)


def pixel(path, at, x, y, matrix="bt709"):
    """Warna RGB satu titik. at=None untuk file gambar."""
    seek = () if at is None else ("-ss", at)
    raw = ffmpeg_raw(*seek, "-i", path, "-frames:v", 1, "-vf",
                     f"scale=in_color_matrix={matrix},format=rgb24,crop=4:4:{x}:{y}",
                     "-f", "rawvideo", "-")
    return tuple(raw[:3])


def samples(path):
    """Audio mono 48 kHz."""
    raw = ffmpeg_raw("-i", path, "-vn", "-ac", 1, "-ar", 48000, "-f", "s16le", "-")
    return array.array("h", raw)


def level(path, start, end):
    part = samples(path)[int(start * 48000):int(end * 48000)]
    return sum(map(abs, part)) / len(part)


def ssim(first, second):
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-i", str(first), "-i", str(second),
         "-filter_complex", "[0:v]settb=1/90000,setpts=N*3000[a];"
         "[1:v]settb=1/90000,setpts=N*3000[b];[a][b]ssim", "-f", "null", "-"],
        check=True, capture_output=True, text=True,
    )
    return float(re.search(r"All:([\d.]+)", result.stderr)[1])


def solid(path, color, size="320x240", extra=(), pixels="yuv420p", **options):
    """Video satu warna, dengan nada bila tone diisi."""
    args = ["-f", "lavfi", "-i", f"color={color}:s={size}:r=25:d=1"]
    ffmpeg_raw(*args, "-vf", options.get("vf", "null"), "-c:v", "libx264", "-preset",
               "ultrafast", "-crf", 5, "-pix_fmt", pixels, *extra, path)
    return path


class RenderTestCase(DirectorTestCase):
    def setUp(self):
        super().setUp()
        self.out = self.dir / "hasil.mp4"
        self.log = []

    def render(self, project, out=None, overwrite=True):
        board = sb.approve(project.board, pj.asset_prints(project), "kini")
        project = self.save(project, board)
        tl.render_final(project, out or self.out, overwrite, self.log.append)
        return project

    def rendered(self):
        """ID klip yang benar-benar dirender, bukan dari cache."""
        found = [match[1] for line in self.log if (match := re.search(r"\((.+)\): merender", line))]
        self.log.clear()
        return found

    def assert_color(self, actual, expected, delta=12):
        for one, other in zip(actual, expected, strict=True):
            self.assertAlmostEqual(one, other, delta=delta, msg=f"{actual} != {expected}")


class TimelineTests(RenderTestCase):
    def test_render_matches_storyboard(self):
        """Jumlah frame, durasi, ukuran, dan isi tiap klip sesuai susunan."""
        project = self.new(target_lufs=None)
        board = sb.change_shot(project.board, "shot-01", mulai=0.5, selesai=1.3)
        project = self.render(self.save(project, sb.move_shot(board, "shot-02", 1)))
        tl.verify_video(self.out, 45, Fraction(25))
        info = ffmpeg.probe(self.out)
        self.assertEqual((info.width, info.height, info.fps), (320, 240, 25))
        self.assertAlmostEqual(info.duration, 1.8, delta=0.03)
        direct = self.dir / "acuan.mp4"
        ffmpeg_raw("-i", self.a, "-vf", f"trim=start_frame=12:end_frame=32,setpts=PTS-STARTPTS,{TO_BT709}",
                   "-an", "-c:v", "libx264", "-qp", 0, direct)
        joined = self.dir / "klip.mp4"
        ffmpeg_raw("-i", self.out, "-vf", "trim=start_frame=25,setpts=PTS-STARTPTS",
                   "-an", "-c:v", "libx264", "-qp", 0, joined)
        self.assertGreater(ssim(joined, direct), 0.97)

    def test_cut_between_frames_does_not_stutter(self):
        """Titik potong di tengah frame tidak menampilkan frame yang sama dua kali."""
        for name in ("a.mp4", "a.ts"):
            clip = make_video(self.dir / name, duration=3)
            self.folder = self.dir / name.replace(".", "-")
            project = self.new(clip, target_lufs=None)
            for start in (0, 0.01, 0.5, 0.51, 0.53, 1.015):
                with self.subTest(name, start=start):
                    project = self.save(project, sb.change_shot(
                        project.board, "shot-01", mulai=start, selesai=start + 0.8))
                    project = self.render(project)
                    self.assertEqual(len(set(tl.verify_video(self.out, 20, Fraction(25)))), 20)

    def test_quality_equals_single_direct_render(self):
        """SSIM paling banyak 0,002 di bawah satu render langsung bersetelan sama."""
        self.render(self.new(self.a, self.a, target_lufs=None))
        graph = f"[0:v][1:v]concat=n=2:v=1:a=0,{TO_BT709}"
        source, direct = self.dir / "acuan.mkv", self.dir / "langsung.mp4"
        ffmpeg_raw("-i", self.a, "-i", self.a, "-filter_complex", graph, "-c:v", "libx264",
                   "-qp", 0, source)
        ffmpeg_raw("-i", self.a, "-i", self.a, "-filter_complex", graph,
                   *ffmpeg.VIDEO_CODEC_ARGS, direct)
        self.assertGreaterEqual(ssim(self.out, source), ssim(direct, source) - 0.002)

    def test_sources_never_change(self):
        before = self.a.read_bytes(), self.b.read_bytes()
        self.render(self.new())
        self.assertEqual((self.a.read_bytes(), self.b.read_bytes()), before)

    def test_mixed_rates_and_formats(self):
        """Fps pecahan, audio hilang, audio terlambat, file tanpa indeks, dan rotasi."""
        silent = make_video(self.dir / "bisu.mp4", fps=15, duration=1, tone=None)
        stream = make_video(self.dir / "siaran.ts", duration=2, extra=("-g", 50))
        rotated = self.dir / "putar.mp4"
        ffmpeg_raw("-display_rotation", 90, "-i", self.a, "-t", 1, "-c", "copy", rotated)
        project = self.new(self.a, silent, stream, rotated, fps=29.97)
        project = self.save(project, sb.change_shot(project.board, "shot-03", mulai=0.7))
        for suffix in (".mp4", ".mov", ".mkv"):
            with self.subTest(suffix):
                out = self.dir / f"hasil{suffix}"
                project = self.render(project, out)
                frames = sum(project.board.frame_counts())
                tl.verify_video(out, frames, Fraction(30000, 1001))

    def test_audio_stays_in_sync(self):
        """Bunyi dan kilat yang bersamaan di sumber tetap bersamaan di hasil."""
        clip = self.dir / "klik.mp4"
        ffmpeg_raw("-f", "lavfi", "-i", "color=black:s=320x240:r=25:d=3",
                   "-f", "lavfi", "-i", "aevalsrc='0.02*sin(2*PI*200*t)+0.8*between(t,2,2.004)'"
                   ":s=48000:d=3", "-vf", "drawbox=c=white:t=fill:enable='between(n,50,52)'",
                   "-pix_fmt", "yuv420p", "-c:v", "libx264", clip)
        self.render(self.new(clip, clip, clip))
        sound = samples(self.out)
        raw = ffmpeg_raw("-i", self.out, "-vf", "scale=1:1,format=gray", "-f", "rawvideo", "-")
        flashes = [i for i in range(1, len(raw)) if raw[i] > 128 >= raw[i - 1]]
        self.assertEqual(flashes, [50, 125, 200])
        for index in flashes:
            first = int((index / 25 - 0.5) * 48000)
            window = sound[first:first + 48000]
            peak = max(range(len(window)), key=lambda i: abs(window[i]))
            self.assertAlmostEqual((first + peak) / 48000, index / 25, delta=0.02)

    def test_volume_and_mute(self):
        project = self.new(self.a, self.a, self.a, target_lufs=None)
        board = sb.change_shot(project.board, "shot-02", volume_db=-20)
        self.render(self.save(project, sb.change_shot(board, "shot-03", bisu=True)))
        normal = level(self.out, 0.5, 1.5)
        self.assertAlmostEqual(level(self.out, 2.5, 3.5) / normal, 0.1, delta=0.01)
        self.assertLess(level(self.out, 4.5, 5.5), 2)

    def test_music_loops_and_loudness_is_normalized(self):
        music = self.dir / "musik.wav"
        ffmpeg_raw("-f", "lavfi", "-i", "sine=f=880:d=0.4", music)
        silent = make_video(self.dir / "bisu.mp4", tone=None, duration=4)
        project = self.new(silent, musik=sb.Music(pj.to_location(self.folder, music), 0.5),
                           target_lufs=None)
        self.render(project)
        self.assertGreater(level(self.out, 3.2, 3.8), 500)
        self.render(self.save(project := pj.open_project(self.folder), sb.change_settings(
            project.board, target_lufs=-20.0)))
        report = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostdin", "-i", str(self.out), "-af", "ebur128",
             "-f", "null", "-"], capture_output=True, text=True, check=True).stderr
        loudness = float(re.findall(r"I:\s+(-[\d.]+) LUFS", report)[-1])
        self.assertAlmostEqual(loudness, -20, delta=1.5)

    def test_all_silent_project(self):
        silent = make_video(self.dir / "bisu.mp4", tone=None, duration=1)
        self.render(self.new(silent))
        self.assertEqual(level(self.out, 0, 0.9), 0)

    def test_frame_modes(self):
        tall = solid(self.dir / "tegak.mp4", "red", "120x240")
        for mode, edge in (("tepi-hitam", (0, 0, 0)), ("tepi-buram", (253, 0, 0)),
                           ("penuh", (253, 0, 0))):
            with self.subTest(mode):
                self.folder = self.dir / mode
                self.render(self.new(tall, lebar=320, tinggi=240, bingkai=mode))
                self.assert_color(pixel(self.out, 0.5, 10, 120), edge)
                self.assert_color(pixel(self.out, 0.5, 160, 120), (253, 0, 0))

    def test_colors_stay_true(self):
        """Warna tidak bergeser oleh konversi ruang warna dan LUT netral."""
        lut = self.dir / "netral.cube"
        lut.write_text(IDENTITY_LUT)
        orange = (200, 120, 40)
        for name, matrix, size in (("sd", "smpte170m", "320x240"), ("hd", "bt709", "1280x720"),
                                   ("hd-tanpa-label", None, "1280x720")):
            tags = ("-colorspace", matrix) if matrix else ()
            clip = solid(self.dir / f"{name}.mp4", "0xC87828", size, tags, vf=(
                f"scale=out_color_matrix={'bt601' if matrix == 'smpte170m' else 'bt709'}"
                ":out_range=tv,format=yuv420p"))
            for location in (None, pj.to_location(self.dir / "p", lut)):
                with self.subTest(name, lut=location):
                    self.folder = self.dir / f"{name}{bool(location)}"
                    self.render(self.new(clip, warna=sb.ColorChoice("netral", location)))
                    self.assert_color(pixel(self.out, 0.5, 100, 100), orange, delta=5)

    def test_color_preset(self):
        clip = solid(self.dir / "abu.mp4", "0xC87828")
        self.render(self.new(clip, warna=sb.ColorChoice("hitam-putih")))
        red, green, blue = pixel(self.out, 0.5, 100, 100)
        self.assertLess(max(red, green, blue) - min(red, green, blue), 6)
        self.render(self.save(project := pj.open_project(self.folder), sb.change_settings(
            project.board, warna=sb.ColorChoice("hangat"))))
        warm = pixel(self.out, 0.5, 100, 100)
        self.assertGreater(warm[0] - warm[2], 160)

    def test_subtitle_follows_final_timeline(self):
        black = solid(self.dir / "hitam.mp4", "black")
        text = self.dir / "teks, 'uji'.srt"
        text.write_text("1\n00:00:01,200 --> 00:00:01,800\nHALO\n", "utf-8")
        self.render(self.new(black, black, subtitle=pj.to_location(self.folder, text)))
        raw = ffmpeg_raw("-i", self.out, "-vf", "format=gray", "-f", "rawvideo", "-")
        size = 320 * 240
        visible = [i for i in range(50) if max(raw[i * size:(i + 1) * size]) > 150]
        self.assertEqual(visible, list(range(30, 45)))

    def test_fades(self):
        white = solid(self.dir / "putih.mp4", "white")
        self.render(self.new(white, white, fade_awal=0.4, fade_akhir=0.4))
        light = [pixel(self.out, at, 100, 100)[0] for at in (0, 0.2, 0.6, 1.0, 1.4, 1.8, 1.96)]
        self.assertLess(light[0], 20)
        self.assertTrue(80 < light[1] < 180 and 80 < light[5] < 180, light)
        self.assertGreater(min(light[2:5]), 240)
        self.assertLess(light[6], 60)

    def test_hdr_becomes_sdr(self):
        if not tl._has_filter("zscale"):
            self.skipTest("FFmpeg tanpa zscale")
        hdr = solid(self.dir / "hdr.mp4", "gray", pixels="yuv420p10le", extra=(
            "-x264-params", "colorprim=bt2020:transfer=arib-std-b67:colormatrix=bt2020nc"))
        project = self.new(hdr)
        self.render(project)
        stream = pj.ffprobe_json(self.out, "-show_streams")["streams"][0]
        self.assertEqual((stream["pix_fmt"], stream["color_transfer"]), ("yuv420p", "bt709"))
        red, green, blue = pixel(self.out, 0.5, 100, 100)
        self.assertTrue(40 < red < 230 and max(red, green, blue) - min(red, green, blue) < 8)
        with mock.patch.object(tl, "_has_filter", return_value=False):
            with self.assertRaisesRegex(ValidationError, "zscale"):
                tl.check_project(project)

    def test_reorder_does_not_encode_picture_again(self):
        project = self.render(self.new())
        self.assertEqual(self.rendered(), ["shot-01", "shot-02"])
        project = self.render(self.save(project, sb.move_shot(project.board, "shot-01", 2)))
        self.assertEqual(self.rendered(), [])
        project = self.render(self.save(project, sb.change_shot(project.board, "shot-02", selesai=0.6)))
        self.assertEqual(self.rendered(), ["shot-02"])
        project = self.render(self.save(project, sb.change_settings(project.board, fade_akhir=0.2)))
        self.assertEqual(self.rendered(), ["shot-01"])
        self.render(self.save(project, sb.change_settings(project.board, target_lufs=-16.0)))
        self.assertEqual(self.rendered(), [])

    def test_damaged_cache_is_rendered_again(self):
        project = self.render(self.new())
        self.rendered()
        for segment in project.cache.glob("*.mov"):
            data = bytearray(segment.read_bytes())
            data[len(data) // 2] ^= 255
            segment.write_bytes(data)
        self.render(project)
        self.assertEqual(len(self.rendered()), 2)

    def test_render_needs_approval(self):
        project = self.new()
        with self.assertRaisesRegex(ValidationError, "disetujui"):
            tl.render_final(project, self.out)
        project = self.save(project, sb.approve(project.board, {}, "kini"))
        project = self.save(project, sb.change_shot(project.board, "shot-01", mulai=0.5))
        with self.assertRaisesRegex(ValidationError, "disetujui"):
            tl.render_final(project, self.out)
        self.assertFalse(self.out.exists())

    def test_output_is_protected(self):
        project = self.new()
        project = self.save(project, sb.approve(project.board, {}, "kini"))
        self.out.write_text("lama")
        with self.assertRaises(ValidationError):
            tl.render_final(project, self.out)
        with self.assertRaises(ValidationError):
            tl.render_final(project, self.a, overwrite=True)
        self.assertEqual(self.out.read_text(), "lama")

    def test_check_project_reports_problems(self):
        video = Path(shutil.copy(self.a, self.dir / "asal.mp4"))
        project = self.new(video)
        tl.check_project(project)
        empty = replace(project, board=sb.remove_shot(project.board, "shot-01"))
        lost = replace(project, board=sb.change_settings(project.board, subtitle="hilang.srt"))
        for broken in (empty, lost):
            with self.assertRaises(ValidationError):
                tl.check_project(broken)
        video.unlink()
        with self.assertRaisesRegex(ValidationError, "V01 hilang"):
            tl.check_project(project)

    def test_preview_is_small_and_separate(self):
        big = make_video(self.dir / "besar.mp4", "1280x720", 1)
        project = self.new(big)
        out = tl.render_preview(project, self.log.append)
        info = ffmpeg.probe(out)
        self.assertEqual((out.name, info.width, info.height), ("pratinjau.mp4", 960, 540))
        self.rendered()
        self.render(project)
        self.assertEqual(self.rendered(), ["shot-01"])
        self.assertEqual(ffmpeg.probe(self.out).height, 720)

    def test_clean_cache_keeps_foreign_files(self):
        project = self.render(self.new(self.a))
        own = project.cache / "catatan.txt"
        own.write_text("milik pengguna")
        self.assertGreater(tl.clean_cache(project), 0)
        self.assertEqual(list(project.cache.iterdir()), [own])
        own.unlink()
        self.assertEqual(tl.clean_cache(project), 0)
        self.assertFalse(project.cache.exists())
        self.assertEqual(tl.clean_cache(project), 0)
        self.assertTrue(self.out.exists())

    def test_disk_space_is_checked_first(self):
        project = self.new()
        usage = shutil.disk_usage(self.dir)._replace(free=1000)
        with mock.patch("shutil.disk_usage", return_value=usage):
            with self.assertRaisesRegex(EditorError, "Ruang disk"):
                self.render(project)
        self.assertFalse(self.out.exists())


class FailureTests(RenderTestCase):
    """Render yang gagal tidak merusak proyek, hasil lama, atau folder."""

    def setUp(self):
        super().setUp()
        self.project = self.render(self.new())
        self.before = self.snapshot()

    def snapshot(self):
        return {
            path: path.read_bytes()
            for path in (self.out, self.folder / pj.PROJECT_FILE)
        }

    def assert_nothing_broken(self):
        self.assertEqual(self.snapshot(), self.before)
        leftovers = [p for p in self.dir.rglob(".*")]
        self.assertEqual(leftovers, [])

    def retry(self):
        tl.render_final(self.project, self.out, True, self.log.append)

    def test_join_fails(self):
        with mock.patch.object(tl, "_mix_filters", return_value="tidakada[audio]"):
            with self.assertRaises(FFmpegError):
                self.retry()
        self.assert_nothing_broken()

    def test_stopped_by_user(self):
        for target in ("ffmpeg.render", "verify_video"):
            with self.subTest(target), mock.patch(f"director.timeline.{target}",
                                                  side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    self.retry()
            self.assert_nothing_broken()

    def test_result_that_differs_from_segments_is_rejected(self):
        real = tl._load_segment
        def altered(cache, key):
            segment = real(cache, key)
            return replace(segment, hashes=["0x0", *segment.hashes[1:]])
        with mock.patch.object(tl, "_load_segment", altered):
            with self.assertRaisesRegex(FFmpegError, "tidak sama"):
                self.retry()
        self.assert_nothing_broken()

    def test_damaged_source_is_rejected(self):
        """FFmpeg melaporkan sukses untuk file ini, tetapi sebagian gambarnya hilang."""
        good = make_video(self.dir / "utuh.mp4", "640x360", 4, 30, extra=("-crf", 5))
        data = bytearray(good.read_bytes())
        middle = len(data) // 2
        data[middle:middle + 20000] = bytes(i * 37 % 256 for i in range(20000))
        broken = self.dir / "rusak.mp4"
        broken.write_bytes(data)
        self.folder = self.dir / "proyek2"
        out = self.dir / "lain.mp4"
        project = self.new(broken)
        with self.assertRaises(FFmpegError):
            self.render(project, out)
        self.assertFalse(out.exists())
        self.assertEqual(list(project.cache.glob("*")), [])


class VerifyTests(DirectorTestCase):
    """Pemeriksa menolak video cacat yang oleh FFmpeg dianggap sah."""

    def check(self, frames=50, rate=25, *args):
        out = self.dir / "uji.mp4"
        ffmpeg_raw("-i", self.a, *args, "-pix_fmt", "yuv420p", out)
        return tl.verify_video(out, frames, Fraction(rate))

    def test_good_video(self):
        self.assertEqual(len(set(self.check())), 50)

    def test_missing_frame(self):
        with self.assertRaisesRegex(FFmpegError, "jumlah frame 40"):
            self.check(50, 25, "-vf", "select='not(between(n,20,29))'", "-fps_mode", "passthrough")

    def test_gap_between_frames(self):
        with self.assertRaisesRegex(FFmpegError, "tayang di"):
            self.check(40, 25, "-vf", "select='not(between(n,20,29))'", "-fps_mode", "passthrough")

    def test_short_audio(self):
        with self.assertRaisesRegex(FFmpegError, "panjang audio"):
            self.check(50, 25, "-af", "atrim=end=1.8")

    def test_gap_inside_audio(self):
        with self.assertRaisesRegex(FFmpegError, "jeda"):
            self.check(50, 25, "-af", "aselect='not(between(t,0.8,1.2))'")

    def test_truncated_file(self):
        out = self.dir / "potong.mkv"
        ffmpeg_raw("-i", self.a, "-c", "copy", out)
        out.write_bytes(out.read_bytes()[:-out.stat().st_size // 3])
        with self.assertRaises(FFmpegError):
            tl.verify_video(out, 50, Fraction(25))


# Memutus semua jalur jaringan di dalam Python, lalu menjalankan studio.py.
OFFLINE = """
import runpy, socket, sys
def blocked(*args, **kwargs):
    raise SystemExit("mencoba memakai jaringan")
socket.socket = socket.create_connection = socket.getaddrinfo = blocked
sys.argv = ["studio.py", *sys.argv[1:]]
runpy.run_path("studio.py", run_name="__main__")
"""


class CommandLineTests(RenderTestCase):
    def run_cli(self, *args):
        """Jalankan perintah; kembalikan (kode keluar, stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = studio.main([str(arg) for arg in args])
            except SystemExit as stop:
                code = stop.code
        return code, out.getvalue(), err.getvalue()

    def ok(self, *args):
        code, out, err = self.run_cli(*args)
        self.assertEqual(code, 0, err)
        return out

    def board(self):
        return pj.open_project(self.folder).board

    def test_whole_flow_offline_without_api_key(self):
        """Dari new sampai render, tiap perintah di proses sendiri tanpa jaringan."""
        env = {key: value for key, value in os.environ.items()
               if key in ("PATH", "HOME", "TMPDIR", "SYSTEMROOT", "TEMP", "TMP")}
        for args in (
            ("new", self.folder, self.a, self.b), ("analyze", self.folder),
            ("sheet", self.folder), ("ask", self.folder), ("move", self.folder, "shot-02", 1),
            ("trim", self.folder, "shot-01", "--selesai", "0.8"), ("preview", self.folder),
            ("approve", self.folder), ("render", self.folder, "-o", self.out),
            ("show", self.folder),
        ):
            result = subprocess.run([sys.executable, "-c", OFFLINE, *map(str, args)], cwd=ROOT,
                                    env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("disetujui 20", result.stdout)
        tl.verify_video(self.out, 45, Fraction(25))

    def test_no_network_or_new_packages_in_code(self):
        allowed = {"__future__", "argparse", "array", "collections", "contextlib",
                   "dataclasses", "datetime", "director", "editor", "fractions", "hashlib", "json", "main",
                   "math", "os", "pathlib", "re", "shutil", "signal", "statistics",
                   "struct", "sys", "tempfile", "typing", "uuid", "webbrowser"}
        for file in (ROOT / "studio.py", *(ROOT / "director").glob("*.py"),
                     *(ROOT / "director/ai").glob("*.py")):
            names = re.findall(r"^\s*(?:from|import) (\w+)", file.read_text("utf-8"), re.M)
            self.assertLessEqual(set(names), allowed, file.name)

    def test_web_page_is_self_contained(self):
        """Server hanya mendengarkan komputer ini, dan halaman tidak memuat apa pun dari luar."""
        self.assertEqual(web.HOST, "127.0.0.1")
        code = (ROOT / "director/web/__init__.py").read_text("utf-8")
        self.assertNotRegex(code, r"urlopen|urllib\.request|http\.client|import socket")
        for name in ("index.html", "app.js", "style.css"):
            text = (ROOT / "director/web" / name).read_text("utf-8")
            self.assertNotRegex(text, r"https?://|@import|innerHTML|eval\(", name)

    def test_edit_commands(self):
        out = self.ok("new", self.folder, self.shared, "--nama", "liburan")
        self.assertIn("liburan", out)
        self.ok("add", self.folder, self.a, "--mulai", "00:01", "--selesai", 1.5, "--urutan", 1)
        self.ok("add", self.folder, "V02")
        self.assertEqual(order(self.board()), ["shot-03", "shot-01", "shot-02", "shot-04"])
        self.ok("move", self.folder, "shot-03", 2)
        self.ok("remove", self.folder, "shot-04")
        self.ok("trim", self.folder, "shot-01", "--mulai", 0.4)
        self.assertEqual(order(self.board()), ["shot-01", "shot-03", "shot-02"])
        self.assertEqual(self.board().shots[0].mulai, 0.4)
        self.assertIn("0.4 - 2 dtk", self.ok("show", self.folder))

    def test_set_command(self):
        self.ok("new", self.folder, self.a)
        lut, text = self.dir / "gaya.cube", self.dir / "teks.srt"
        lut.write_text(IDENTITY_LUT)
        text.write_text(SRT)
        self.ok("set", self.folder, "--ukuran", "240x320", "--fps", 30, "--bingkai", "penuh",
                "--warna", "hangat", "--lut", lut, "--musik", self.b, "--volume-musik", 0.5,
                "--subtitle", text, "--lufs", "-16", "--fade-awal", 0.1, "--fade-akhir", 0.2,
                "--klip", "shot-01", "--volume", "-5", "--bisu", "ya", "--catatan", "pembuka")
        board = self.board()
        settings = board.pengaturan
        self.assertEqual((settings.lebar, settings.tinggi, settings.fps), (240, 320, 30))
        self.assertEqual(settings.warna, sb.ColorChoice("hangat", "../gaya.cube"))
        self.assertEqual(settings.musik.volume, 0.5)
        self.assertEqual((settings.subtitle, settings.target_lufs), ("../teks.srt", -16))
        shot = board.shots[0]
        self.assertEqual((shot.volume_db, shot.bisu, shot.catatan), (-5, True, "pembuka"))
        self.ok("set", self.folder, "--lut", "tidak", "--musik", "tidak", "--subtitle", "tidak",
                "--lufs", "tidak", "--klip", "shot-01", "--bisu", "tidak")
        settings = self.board().pengaturan
        self.assertEqual((settings.warna.lut, settings.musik.file, settings.subtitle,
                          settings.target_lufs), (None, None, None, None))
        self.assertEqual((settings.warna.preset, self.board().shots[0].bisu), ("hangat", False))

    def test_analysis_commands(self):
        self.ok("new", self.folder, self.a, self.b)
        self.ok("approve", self.folder)
        before = self.board()
        out = self.ok("analyze", self.folder)
        self.assertRegex(out, r"V01-S1 +0\.00 - 2\.00 dtk +nilai +\d+ +bersuara")
        self.assertIn("lembar-kontak", self.ok("sheet", self.folder))
        self.assertEqual(self.board(), before)  # keduanya tidak mengubah storyboard
        self.ok("auto", self.folder, "--durasi", "2", "--per-klip", 1)
        after = self.board()
        self.assertEqual((after.persetujuan, len(after.shots)), (None, 2))
        self.assertAlmostEqual(sum(shot.durasi for shot in after.shots), 2, delta=0.1)
        saved = json.loads((self.folder / pj.BACKUP_FILE).read_bytes())
        self.assertEqual(sb.board_from_dict(saved), before)
        self.ok("approve", self.folder)
        self.ok("render", self.folder, "-o", self.out)
        self.assertEqual(self.run_cli("auto", self.folder, "--durasi", "0")[0], 1)
        self.assertEqual(self.board().shots, after.shots)

    def test_bad_input_changes_nothing(self):
        self.ok("new", self.folder, self.a)
        before = (self.folder / pj.PROJECT_FILE).read_bytes()
        silent = make_video(self.dir / "bisu.mp4", duration=1, tone=None)
        for args in (
            ("set", self.folder), ("set", self.folder, "--ukuran", "besar"),
            ("set", self.folder, "--fps", 999), ("set", self.folder, "--lufs", "x"),
            ("set", self.folder, "--musik", silent), ("set", self.folder, "--lut", self.a),
            ("set", self.folder, "--volume", 3), ("set", self.folder, "--klip", "shot-01"),
            ("trim", self.folder, "shot-01"), ("trim", self.folder, "shot-01", "--mulai", 9),
            ("move", self.folder, "shot-09", 1), ("add", self.folder, "hilang.mp4"),
            ("new", self.folder, self.a), ("render", self.folder, "-o", self.out),
        ):
            with self.subTest(args[0], options=args[2:]):
                code, _, err = self.run_cli(*args)
                self.assertEqual(code, 1)
                self.assertTrue(err.startswith("Error: "), err)
        self.assertEqual(self.run_cli("set", self.folder, "--fps", "abc")[0], 2)
        self.assertEqual((self.folder / pj.PROJECT_FILE).read_bytes(), before)
        self.assertFalse(self.out.exists())

    def test_relink_check_and_clean(self):
        video = Path(shutil.copy(self.a, self.dir / "asal.mp4"))
        self.ok("new", self.folder, video)
        self.ok("approve", self.folder)
        moved = video.rename(self.dir / "baru.mp4")
        out = self.ok("show", self.folder)
        self.assertIn("[HILANG]", out)
        self.assertIn("tidak berlaku lagi", out)
        self.assertEqual(self.run_cli("check", self.folder)[0], 1)
        self.assertEqual(self.run_cli("relink", self.folder, "V01", self.b)[0], 1)
        self.assertIn("disetujui 20", self.ok("relink", self.folder, "V01", moved))
        self.ok("check", self.folder)
        self.ok("render", self.folder)
        self.assertTrue((self.folder / "hasil.mp4").is_file())
        self.assertIn("MB", self.ok("clean", self.folder))
        self.assertFalse((self.folder / "cache").exists())

    @unittest.skipIf(os.name == "nt", "sinyal POSIX")
    def test_stop_signals_clean_up(self):
        """Render sungguhan yang dihentikan tidak merusak apa pun."""
        big = make_video(self.dir / "besar.mp4", "1920x1080", 8, 30, extra=("-g", 30))
        project = self.new(big)
        self.save(project, sb.approve(project.board, {}, "kini"))
        before = (self.folder / pj.PROJECT_FILE).read_bytes()
        self.out.write_text("lama")
        for number, expected in ((signal.SIGINT, 130), (signal.SIGTERM, 143)):
            with self.subTest(number):
                process = subprocess.Popen(
                    [sys.executable, "studio.py", "render", str(self.folder), "-o", str(self.out),
                     "--overwrite"], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    # Shell bisa mewariskan SIGINT yang diabaikan ke proses latar.
                    preexec_fn=lambda: signal.signal(signal.SIGINT, signal.default_int_handler),
                )
                deadline = time.monotonic() + 20
                while not list(self.folder.glob("cache/.*")) and time.monotonic() < deadline:
                    time.sleep(0.05)
                process.send_signal(number)
                process.communicate(timeout=20)
                self.assertEqual(process.returncode, expected)
                self.assertEqual(self.out.read_text(), "lama")
                self.assertEqual((self.folder / pj.PROJECT_FILE).read_bytes(), before)
                self.assertEqual(list(self.folder.glob("cache/*")), [])


def join_parts(path, *parts, extra=()):
    """Gabungkan beberapa gambar buatan 320x240 menjadi satu video."""
    inputs = [arg for part in parts for arg in ("-f", "lavfi", "-i", part)]
    ffmpeg_raw(*inputs, "-filter_complex", f"concat=n={len(parts)}:v=1,format=yuv420p",
               "-c:v", "libx264", "-preset", "ultrafast", *extra, path)
    return path


BARS = "smptebars=s=320x240:r=25:d={},noise=alls=12:allf=t"
MOTION = "testsrc2=s=320x240:r=25:d={}"
FRACTAL = "mandelbrot=s=320x240:r=25:start_scale=0.5,trim=duration={},setpts=PTS-STARTPTS"
BLACK = "color=black:s=320x240:r=25:d={}"


class AnalysisTests(DirectorTestCase):
    def test_relative_path(self):
        relative = Path(os.path.relpath(self.a))
        self.assertEqual(an.analyze_video(relative), an.analyze_video(self.a))

    def test_scene_changes(self):
        clip = join_parts(self.dir / "x.mp4", MOTION.format(2), BARS.format(3), FRACTAL.format(2))
        scenes = an.analyze_video(clip).adegan
        self.assertEqual([(s.mulai, s.selesai) for s in scenes], [(0, 2), (2, 5), (5, 7)])
        self.assertTrue(all(scene.wakil and not scene.lanjutan for scene in scenes))

    def test_camera_motion_is_not_a_scene_change(self):
        still, pan = self.dir / "diam.png", self.dir / "geser.mp4"
        ffmpeg_raw("-f", "lavfi", "-i", FRACTAL.replace("320x240", "1280x480").format(0.04),
                   "-frames:v", 1, still)
        ffmpeg_raw("-loop", 1, "-framerate", 25, "-t", 4, "-i", still, "-vf",
                   "crop=320:240:x='480+470*sin(t*3)':y=100,format=yuv420p", pan)
        self.assertEqual(len(an.analyze_video(pan).adegan), 1)

    def test_split_scenes(self):
        def spans(*args):
            return [span for span, _ in an._split_scenes(*args)]
        # Adegan di bawah satu detik digabung ke tetangganya.
        self.assertEqual(spans([0.4, 3, 3.5, 7.8], [], 8), [(0, 3), (3, 8)])
        # Adegan panjang dibagi, dan titik baginya digeser ke jeda hening.
        self.assertEqual(an._split_scenes([], [(8.5, 9.5)], 16),
                         [((0, 8.6), False), ((8.6, 16), True)])
        self.assertEqual(spans([], [], 9), [(0, 9)])

    def test_black_and_frozen_parts(self):
        clip = join_parts(self.dir / "x.mp4", MOTION.format(2), BLACK.format(1),
                          MOTION.format(2), "color=gray:s=320x240:r=25:d=3")
        result = an.analyze_video(clip)
        for start, end in ((2, 3), (5, 8)):
            self.assertTrue(any(abs(a - start) < 0.1 and abs(b - end) < 0.1
                                for a, b in result.cacat), result.cacat)
        self.assertEqual(result.adegan[-1].nilai, 0)
        bad = [frame for frame in result.frame if 2.1 < frame.waktu < 2.9 or frame.waktu > 5.1]
        self.assertEqual({frame.nilai for frame in bad}, {0})

    def test_quality_drops_for_blur_and_darkness(self):
        def score(name, effect):
            clip = self.dir / name
            ffmpeg_raw("-f", "lavfi", "-i", "mandelbrot=s=1280x720:r=25:start_scale=0.5",
                       "-t", 1, "-vf", f"{effect},format=yuv420p", "-preset", "ultrafast", clip)
            return an.analyze_video(clip).adegan[0].nilai
        good = score("baik.mp4", "null")
        self.assertGreater(good, score("buram.mp4", "gblur=sigma=8") + 15)
        self.assertGreater(good, score("gelap.mp4", "eq=brightness=-0.5") + 15)

    def test_pauses(self):
        clip = self.dir / "x.mp4"
        ffmpeg_raw("-i", self.a, "-af", "volume=0:enable='between(t,0.8,1.3)'", "-c:v", "copy", clip)
        result = an.analyze_video(clip)
        self.assertEqual(len(result.jeda), 1)
        self.assertAlmostEqual(result.jeda[0][0], 0.8, delta=0.1)
        self.assertAlmostEqual(result.jeda[0][1], 1.3, delta=0.1)
        self.assertTrue(result.adegan[0].bersuara)
        silent = make_video(self.dir / "bisu.mp4", tone=None)
        result = an.analyze_video(silent)
        self.assertEqual((result.adegan[0].bersuara, result.jeda), (False, ()))

    def test_snap(self):
        pauses = [(1, 2), (5, 5.4)]
        for point, expected in ((1.5, 1.5), (0.8, 1.1), (2.2, 1.9), (3.5, 3.5), (4.9, 5.1)):
            with self.subTest(point):
                self.assertAlmostEqual(an._snap(point, pauses, 0.4), expected)

    def test_quick_mode_reads_keyframes_only(self):
        clip = join_parts(self.dir / "x.mp4", MOTION.format(4), FRACTAL.format(4),
                          "color=gray:s=320x240:r=25:d=4", extra=("-g", 50))
        quick = an.analyze_video(clip, quick_above=1)
        self.assertTrue(quick.cepat)
        self.assertLess(len(quick.frame), len(an.analyze_video(clip).frame))
        # Video 12 detik dibagi rata; pergantian di detik 4 dan 8 sengaja tidak dicari.
        self.assertEqual([(s.mulai, s.selesai) for s in quick.adegan], [(0, 6), (6, 12)])
        # Jarak 2 detik antar-keyframe bukan gambar beku; warna polos yang diam memang beku.
        self.assertGreater(min(frame.nilai for frame in quick.frame if frame.waktu < 8), 30)
        self.assertEqual(quick.cacat, ((8, 10),))

    def test_unusual_sources(self):
        """Tanpa indeks keyframe, fps rendah, tegak, dan HDR."""
        clips = [make_video(self.dir / "a.ts"), make_video(self.dir / "b.mp4", fps=1, duration=3),
                 self.b, solid(self.dir / "hdr.mp4", "gray", pixels="yuv420p10le", extra=(
                     "-x264-params", "colorprim=bt2020:transfer=arib-std-b67:colormatrix=bt2020nc"))]
        for clip in clips:
            with self.subTest(clip.name):
                result = an.analyze_video(clip)
                duration = pj.inspect_video(clip).duration
                self.assertFalse(result.rusak)
                self.assertEqual((result.adegan[0].mulai, result.adegan[-1].selesai), (0, duration))

    def test_damaged_video_is_marked(self):
        good = make_video(self.dir / "utuh.mp4", "640x360", 4, 30, extra=("-crf", 5))
        data = bytearray(good.read_bytes())
        middle = len(data) // 2
        data[middle:middle + 20000] = bytes(i * 37 % 256 for i in range(20000))
        broken = self.dir / "rusak.mp4"
        broken.write_bytes(data)
        self.assertTrue(an.analyze_video(broken).rusak)
        self.assertFalse(an.analyze_video(good).rusak)

    def test_project_analysis_uses_cache(self):
        project, log = self.new(), []
        before = self.a.read_bytes()
        first, _ = an.analyze_project(project, log.append)
        self.assertEqual(len([line for line in log if "menganalisis" in line]), 2)
        log.clear()
        again, _ = an.analyze_project(project, log.append)
        self.assertEqual(again, first)
        self.assertEqual(len([line for line in log if "cache" in line]), 2)
        for file in project.cache.glob("*.json"):
            file.write_text("{")  # cache rusak dianggap tidak ada
        self.assertEqual(an.analyze_project(project, log.append)[0], first)
        self.assertGreater(tl.clean_cache(project), 0)
        self.assertFalse(project.cache.exists())
        self.assertEqual(self.a.read_bytes(), before)

    def test_problem_videos_are_skipped_with_warning(self):
        lost = Path(shutil.copy(self.b, self.dir / "asal.mp4"))
        project = self.new(self.a, lost)
        lost.unlink()
        results, warnings = an.analyze_project(project, lambda text: None)
        self.assertEqual((list(results), len(warnings)), (["V01"], 1))
        tl.clean_cache(project)
        with mock.patch.object(an, "analyze_video", side_effect=FFmpegError("gagal")):
            with self.assertRaises(ValidationError):
                an.analyze_project(project, lambda text: None)
        with mock.patch.object(an, "_has_filter", return_value=False):
            with self.assertRaisesRegex(ValidationError, "scdet"):
                an.analyze_project(project, lambda text: None)


def make_frame(time, score=80, pattern=0, motion=0.0):
    return an.Frame(waktu=time, nilai=score, gerak=motion, pola=pattern)


def make_analysis(*scenes, pauses=(), defects=(), damaged=False, rest=()):
    """Analisis buatan. scenes berisi (mulai, selesai, nilai)."""
    frames = [make_frame(start + i / 2, score, pattern=(1 << 8 * (number % 8 + 1)) - 1)
              for number, (start, end, score) in enumerate(scenes)
              for i in range(int((end - start) * 2))]
    return an.Analysis(
        adegan=tuple(
            an.Scene(start, end, score, True, number in rest,
                     tuple(f for f in frames if start <= f.waktu < end)[:1])
            for number, (start, end, score) in enumerate(scenes)
        ),
        frame=tuple(frames), jeda=tuple(pauses), cacat=tuple(defects), cepat=False, rusak=damaged,
    )


class ArrangeTests(unittest.TestCase):
    def setUp(self):
        board = sb.Storyboard("uji", sb.Settings(320, 240, 25.0, fade_akhir=0.5))
        for name in "abc":
            board, _ = sb.add_source(board, sb.Source(f"{name}.mp4", 10, name, 20.0))
        self.board = sb.add_shot(board, "V01")

    def arrange(self, results, *args):
        board, notes = an.arrange(self.board, results, *args)
        self.assertEqual(board.pengaturan, self.board.pengaturan)
        return [(s.sumber, round(s.mulai, 2), round(s.selesai, 2)) for s in board.shots], notes

    def test_without_target_keeps_all_good_scenes(self):
        results = {
            "V01": make_analysis((0, 5, 80), (5, 9, 10), (9, 14, 70), (14, 20, 70), rest=(3,)),
            "V02": make_analysis((0, 20, 90), damaged=True),
            "V03": make_analysis((0, 6, 60), defects=((0, 2),)),
        }
        shots, notes = self.arrange(results)
        self.assertEqual(shots, [("V01", 0, 5), ("V01", 9, 20), ("V03", 2, 6)])
        self.assertEqual(len(notes), 2)

    def test_target_gives_every_video_a_turn(self):
        results = {
            "V01": make_analysis((0, 10, 90), (10, 20, 95)),
            "V02": make_analysis((0, 10, 40)),
            "V03": make_analysis((0, 10, 60), (10, 20, 70)),
        }
        shots, notes = self.arrange(results, 9.0)
        self.assertEqual([shot[0] for shot in shots], ["V01", "V02", "V03"])
        self.assertAlmostEqual(sum(end - start for _, start, end in shots), 9, places=1)
        self.assertEqual((shots[0][1] >= 10, shots[2][1] >= 10, notes), (True, True, []))

    def test_target_longer_than_material(self):
        shots, notes = self.arrange({"V01": make_analysis((0, 4, 80), (4, 5, 80))}, 30.0)
        self.assertEqual(shots, [("V01", 0, 4), ("V01", 4, 5)])
        self.assertIn("hanya cukup untuk 5.0 dari 30", notes[0])

    def test_short_scene_gives_its_share_to_others(self):
        self.assertEqual(an._share(9, [1, 10, 10]), [1, 4, 4])
        self.assertEqual(an._share(100, [1, 2]), [1, 2])

    def test_cut_moves_to_pause(self):
        result = make_analysis((0, 10, 80), pauses=((3.0, 3.4), (6.6, 7.0)))
        shots, _ = self.arrange({"V01": result}, 3.0)
        self.assertEqual(shots, [("V01", 3.3, 6.7)])

    def test_window_prefers_better_frames(self):
        result = make_analysis((0, 10, 80))
        frames = tuple(replace(f, nilai=95 if f.waktu >= 6 else 30) for f in result.frame)
        start, end = an._best_window(result.adegan[0], replace(result, frame=frames), 3)
        self.assertTrue(start >= 6 and end <= 10)

    def test_nothing_usable(self):
        for results in ({"V01": make_analysis((0, 5, 5))},
                        {"V01": make_analysis((0, 5, 80), damaged=True)}):
            with self.assertRaises(ValidationError):
                self.arrange(results)
        for args in ((0,), (float("nan"),), (10.0, 0)):
            with self.subTest(args), self.assertRaises(ValidationError):
                self.arrange({"V01": make_analysis((0, 5, 80))}, *args)


class FrameTests(RenderTestCase):
    def test_pick_frames_per_scene(self):
        calm = [make_frame(i / 2, 50 + i) for i in range(6)]
        self.assertEqual(an._pick_frames(calm), (calm[-1],))
        busy = [make_frame(i / 2, 90, pattern=(1 << i * 9) - 1, motion=30) for i in range(6)]
        self.assertEqual(len(an._pick_frames(busy)), 2)
        self.assertEqual(an._pick_frames([]), ())

    def test_similar_frames_are_shown_once(self):
        result = make_analysis((0, 5, 80), (5, 10, 80))
        second = replace(result.adegan[1], wakil=result.adegan[0].wakil)
        picks, similar = fr.pick_frames({"V01": replace(result, adegan=(result.adegan[0], second))})
        self.assertEqual([pick.label for pick in picks], ["V01-S1"])
        self.assertEqual(similar, {"V01-S2": "V01-S1"})

    def test_limit_keeps_every_video(self):
        long = make_analysis(*((i * 2, i * 2 + 2, 80) for i in range(8)))
        picks, _ = fr.pick_frames({"V01": long, "V02": make_analysis((0, 2, 80))}, limit=4)
        self.assertEqual([pick.sumber for pick in picks], ["V01"] * 3 + ["V02"])
        self.assertEqual((picks[0].label, picks[2].label), ("V01-S1", "V01-S8"))

    def test_sheets(self):
        red = solid(self.dir / "merah.mp4", "red")
        tall = solid(self.dir / "biru.mp4", "blue", "240x320")
        stream = make_video(self.dir / "c.ts")
        project = self.new(red, tall, stream)
        results = {source_id: make_analysis((0, 1, 80)) for source_id in ("V01", "V02", "V03")}
        folder = project.folder / fr.SHEET_FOLDER
        folder.mkdir()
        old, own = folder / "tegak-09.jpg", folder / "catatan.txt"
        for file in (old, own):
            file.write_text("lama")
        sheets = fr.make_sheets(project, results)
        self.assertEqual([sheet.name for sheet in sheets], ["tegak-01.jpg", "mendatar-01.jpg"])
        self.assertEqual({file.name for file in folder.iterdir()},
                         {"tegak-01.jpg", "mendatar-01.jpg", "catatan.txt"})
        sizes = [(ffmpeg.probe(s).width, ffmpeg.probe(s).height) for s in sheets]
        self.assertEqual(sizes, [(1260, 896), (896, 1260)])
        self.assert_color(pixel(sheets[1], None, 224, 126, "bt601"), (253, 0, 0), delta=25)
        self.assert_color(pixel(sheets[0], None, 126, 224, "bt601"), (0, 0, 253), delta=25)
        # Label putih di kotak hitam pada pojok kiri atas.
        raw = ffmpeg_raw("-i", sheets[1], "-vf", "crop=90:36:4:4,format=gray", "-f", "rawvideo", "-")
        self.assertTrue(max(raw) > 220 and min(raw) < 40)

    def test_many_frames_make_more_sheets(self):
        project = self.new(self.a)
        result = make_analysis(*((i / 8, i / 8 + 0.5, 80) for i in range(8)))
        frames = [replace(make_frame(i / 8), pola=((1 << 6) - 1) << i * 5) for i in range(12)]
        scenes = tuple(replace(result.adegan[0], wakil=(frame,)) for frame in frames)
        sheets = fr.make_sheets(project, {"V01": replace(result, adegan=scenes)})
        self.assertEqual([s.name for s in sheets], ["mendatar-01.jpg", "mendatar-02.jpg"])

    def test_failed_sheet_keeps_old_ones(self):
        project = self.new(self.a)
        results, _ = an.analyze_project(project, lambda text: None)
        sheet, = fr.make_sheets(project, results)
        before = sheet.read_bytes()
        with mock.patch.object(ffmpeg, "render", side_effect=FFmpegError("gagal")):
            with self.assertRaises(FFmpegError):
                fr.make_sheets(project, results)
        self.assertEqual(sheet.read_bytes(), before)


SRT = """1
00:00:00,500 --> 00:00:01,250
Halo <i>semua</i>

2
00:00:01,300 --> 00:00:01,900
ini baris
kedua
"""


def reply_analysis(request, *labels, **changes):
    """Jawaban AI yang sah untuk permintaan 1."""
    return {
        "permintaan": request.kode, "jenis": "vlog", "alasan_jenis": "cocok", "keyakinan": "sedang",
        "adegan": [{"label": label, "isi": f"isi {label}", "subjek": "x", "shot": "dekat"}
                   for label in labels],
        "gaya": [{"nama": "Cepat", "tempo": 1, "warna": "hangat", "durasi": 3, "musik": "ceria"},
                 {"nama": "Tenang", "tempo": 2, "warna": "netral", "durasi": 4, "musik": ""}],
        "kurang": ["gambar pembuka"], **changes,
    }


def clip(label, start, end, reason="bagus"):
    return {"label": label, "mulai": start, "selesai": end, "alasan": reason}


class StoryTests(RenderTestCase):
    def setUp(self):
        super().setUp()
        self.b = make_video(self.dir / "kedua.mp4", tone=880)
        self.project = self.new(self.a, self.b)
        self.results = {
            "V01": make_analysis((0, 1, 80), (1, 2, 70)), "V02": make_analysis((0, 2, 90)),
        }
        self.labels = ["V01-S1", "V01-S2", "V02-S1"]

    def ask(self, story=None, skip=None):
        return st.ask_analysis(self.project, story or st.Story(), self.results, skip)

    def take(self, story, answer):
        text = answer if isinstance(answer, str) else json.dumps(answer)
        return st.take_answer(self.project, story, self.results, text)

    def ready(self, **choice):
        """Sampai permintaan 2 dibuat."""
        story, request = self.ask()
        story, _, _ = self.take(story, reply_analysis(request, *self.labels))
        return st.ask_storyboard(self.project, story, self.results,
                                 st.pick_style(story.temuan, **choice))

    # Permintaan

    def test_first_request(self):
        story = st.set_note(self.project.board, st.Story(), "V01", "di pantai {{KODE}}", SRT)
        story, request = self.ask(story)
        self.assertRegex(request.teks, r"V01-S1 \| 0\.00-1\.00 \| nilai 80 \| bersuara \| mendatar")
        self.assertIn("V01 catatan pengguna: di pantai {{KODE}}", request.teks)
        self.assertIn("ucapan: [0.5-1.2] Halo semua", request.teks)
        self.assertIn(f'"permintaan": "{request.kode}"', request.teks)
        self.assertEqual(re.findall(r"\{\{\w+\}\}", request.teks), ["{{KODE}}"])  # dari catatan
        for secret in (self.a.name, self.b.name, str(self.dir), self.project.board.nama):
            self.assertNotIn(secret, request.teks)
        self.assertEqual([file.name for file in request.gambar], ["mendatar-01.jpg"])
        self.assertEqual(request.gambar[0].parent, self.folder / manual.REQUEST_FOLDER)

    def test_crossed_out_scenes_are_not_sent(self):
        with mock.patch.object(fr, "_make_sheet", wraps=fr._make_sheet) as sheet:
            story, request = self.ask(skip=["V02-S1", "V01-S2"])
        self.assertEqual([pick.label for call in sheet.call_args_list for pick in call.args[2]],
                         ["V01-S1"])
        self.assertNotIn("V02", request.teks.partition("Daftar adegan")[2])
        self.assertEqual(self.ask(story)[0].dicoret, ("V01-S2", "V02-S1"))  # diingat
        self.assertEqual(self.ask(story, [])[0].dicoret, ())
        with self.assertRaises(base.AnswerError):
            self.take(story, reply_analysis(request, "V01-S1", "V02-S1"))
        for skip in (["V09-S1"], self.labels):
            with self.subTest(skip), self.assertRaises(ValidationError):
                self.ask(skip=skip)

    def test_crossed_out_twin_is_not_named(self):
        first, second = self.results["V01"].adegan
        self.results["V01"] = replace(self.results["V01"],
                                      adegan=(first, replace(second, wakil=first.wakil)))
        self.assertIn("gambar: mirip V01-S1", self.ask()[1].teks)
        row = re.search(r"V01-S2 .*", self.ask(skip=["V01-S1"])[1].teks)[0]
        self.assertIn("gambar: ada", row)

    def test_same_request_keeps_the_answer(self):
        story, request = self.ask()
        story, _, _ = self.take(story, reply_analysis(request, *self.labels))
        self.assertEqual(self.ask(story)[0], story)
        changed = st.set_note(self.project.board, story, "V01", "baru")
        self.assertIsNotNone(changed.temuan)
        self.assertIsNone(self.ask(changed)[0].temuan)

    def test_offers_leave_out_defects_and_damage(self):
        results = {"V01": make_analysis((0, 5, 80), (5, 9, 0), defects=((0, 1.234), (5, 8.8))),
                   "V02": make_analysis((0, 5, 80), damaged=True)}
        offers = st.list_offers(results)
        self.assertEqual([(o.label, o.mulai, o.selesai) for o in offers], [("V01-S1", 1.24, 5)])

    def test_second_request_has_text_only(self):
        story, request = self.ready(length=2.5, kind="umum", direction="buka dengan\nmobil")
        self.assertEqual(request.gambar, ())
        for text in ("isi: isi V01-S2", "Arahan pengguna: buka dengan mobil", "# Umum",
                     "mendekati 2.5 detik", "hanya boleh dipakai satu kali"):
            self.assertIn(text, request.teks)
        self.assertNotRegex(request.teks, r"\{\{\w+\}\}")
        self.assertIn("lebih dari sekali", self.ready(can_repeat=True)[1].teks)

    def test_bad_choices(self):
        story, request = self.ask()
        story, _, _ = self.take(story, reply_analysis(request, *self.labels))
        for choice in ({"number": 3}, {"number": True}, {"number": None}, {"length": 0},
                       {"length": "3"}, {"direction": 5}, {"direction": "x" * 501},
                       {"kind": "lain"}, {"kind": []}, {"can_repeat": "ya"}):
            with self.subTest(choice), self.assertRaises(ValidationError):
                st.ask_storyboard(self.project, story, self.results,
                                  st.pick_style(story.temuan, **choice))

    def test_every_kind_is_complete(self):
        kinds = st.load_kinds()
        self.assertEqual(set(kinds), {"vlog", "sinematik", "lifestyle", "dokumentasi", "jualan",
                                      "umum"})
        for name, body in kinds.items():
            self.assertRegex(body, r"^# .+\n\nTempo awal: .+\n\n1\. ", name)

    # Jawaban

    def test_answer_is_found_inside_chat_text(self):
        story, request = self.ask()
        answer = json.dumps(reply_analysis(request, *self.labels), indent=2)
        for text in (answer, f"Baik! {{ini}} jawabannya:\n```json\n{answer}\n```\nSemoga {{pas}}."):
            found, board, notes = self.take(story, text)
            self.assertEqual((found.temuan.jenis, board, notes), ("vlog", None, []))
        for text in ("", "tidak ada", answer[:-5], "[1]", "{" * 5000, '{"a":' * 5000, '{"x": 1}'):
            with self.subTest(text[:20]), self.assertRaises(base.AnswerError):
                self.take(story, text)

    def test_bad_first_answers(self):
        story, request = self.ask()
        styles = reply_analysis(request)["gaya"]
        for changes, message in (
            ({"adegan": "x"}, "daftar objek"), ({"adegan": [1]}, "daftar objek"),
            ({"adegan": [{"label": "V07-S1"}]}, '"V07-S1" tidak ada'),
            ({"adegan": [{"label": ["V01-S1"]}]}, "tidak ada di daftar"),
            ({"adegan": [{"label": "V01-S1"}] * 2}, "dua kali"),
            ({"jenis": "horor"}, '"jenis" harus'), ({"jenis": []}, '"jenis" harus'),
            ({"keyakinan": 0.9}, '"keyakinan" harus'), ({"gaya": []}, '"gaya" harus'),
            ({"gaya": [{**styles[0], "warna": "ungu"}]}, '"warna" pada gaya 1'),
            ({"gaya": [{**styles[0], "tempo": float("nan")}]}, '"tempo" dan "durasi"'),
            ({"gaya": [{**styles[0], "durasi": 10**400}]}, '"tempo" dan "durasi"'),
            ({"gaya": [{**styles[0], "durasi": True}]}, '"tempo" dan "durasi"'),
        ):
            with self.subTest(changes), self.assertRaises(base.AnswerError) as caught:
                self.take(story, reply_analysis(request, *self.labels, **changes))
            self.assertIn(message, str(caught.exception))
            self.assertIn(message, caught.exception.perbaikan)

    def test_missing_scenes_and_odd_text(self):
        story, request = self.ask()
        answer = reply_analysis(request, "V01-S1", alasan_jenis="a\x1b[31m\nb" + "x" * 999)
        found, _, notes = self.take(story, answer)
        self.assertEqual(notes, ["Tidak dijelaskan AI: V01-S2, V02-S1"])
        self.assertTrue(found.temuan.alasan_jenis.startswith("a [31m b"))
        self.assertEqual(len(found.temuan.alasan_jenis), 400)

    def test_storyboard_answer(self):
        story, request = self.ready()
        story, board, notes = self.take(story, {
            "permintaan": request.kode, "ringkasan": "awal ke akhir", "kurang": ["penutup"],
            "klip": [clip("V02-S1", 0.0, 1.5), clip("V01-S1", -0.03, 1.02, "")],
        })
        self.assertEqual([(s.sumber, s.mulai, s.selesai, s.catatan) for s in board.shots],
                         [("V02", 0, 1.5, "V02-S1: bagus"), ("V01", 0, 1, "V01-S1")])
        self.assertEqual((board.pengaturan.warna.preset, board.persetujuan), ("hangat", None))
        self.assertEqual(notes, ["Alur: awal ke akhir", "Durasinya 2.5 dari target 3 dtk.",
                                 "Kurang: penutup"])

    def test_bad_storyboard_answers(self):
        story, request = self.ready()
        for clips, message in (
            ([], "tidak boleh kosong"), (None, "daftar objek"),
            ([clip("V03-S1", 0, 1)], '"V03-S1" tidak ada'),
            ([clip("V01-S2", 0, 1)], "1.00 sampai 2.00"), ([clip("V02-S1", 0, 5)], "0.00 sampai 2.00"),
            ([clip("V02-S1", 0, 0.3)], "minimal 0.5"), ([clip("V02-S1", 1.5, 0.5)], "minimal 0.5"),
            ([clip("V02-S1", "0", 1)], "waktu harus"),
            ([clip("V02-S1", 0, 1), clip("V02-S1", 1, 2)], "sudah dipakai"),
        ):
            with self.subTest(clips), self.assertRaises(base.AnswerError) as caught:
                self.take(story, {"permintaan": request.kode, "klip": clips})
            self.assertIn(message, str(caught.exception))
        story, request = self.ready(can_repeat=True)
        clips = [clip("V02-S1", 0, 1), clip("V02-S1", 1, 2)]
        board = self.take(story, {"permintaan": request.kode, "klip": clips})[1]
        self.assertEqual(len(board.shots), 2)

    def test_long_answer_is_shortened_and_cuts_move_to_pauses(self):
        self.results["V02"] = make_analysis((0, 2, 90), pauses=((0.4, 0.7), (1.2, 1.6)))
        story, request = self.ready(length=2)
        _, board, notes = self.take(story, {"permintaan": request.kode, "klip": [
            clip("V01-S1", 0, 1), clip("V01-S2", 1, 2), clip("V02-S1", 0, 2)]})
        self.assertEqual([s.durasi for s in board.shots], [0.5, 0.5, 1.3])
        self.assertIn("dipendekkan mendekati 2", notes[0])
        story, request = self.ready(length=1)
        shot, = self.take(story, {"permintaan": request.kode,
                                  "klip": [clip("V02-S1", 0.3, 1.1)]})[1].shots
        self.assertEqual((shot.mulai, shot.selesai), (0.5, 1.3))

    def test_answers_for_other_requests_are_refused(self):
        with self.assertRaisesRegex(ValidationError, "permintaan 1 dulu"):
            self.take(st.Story(), {"permintaan": ""})
        story, request = self.ask()
        for code in ("", None, "lama", []):
            with self.subTest(code), self.assertRaisesRegex(ValidationError, "bukan untuk"):
                self.take(story, reply_analysis(request, *self.labels, permintaan=code))
        self.results["V02"] = make_analysis((0, 1, 90))
        with self.assertRaisesRegex(ValidationError, "berubah"):
            self.take(story, reply_analysis(request, *self.labels))

    # Catatan dan penyimpanan

    def test_notes(self):
        board = self.project.board
        story = st.set_note(board, st.Story(), "V01", " a\n b ", SRT.replace("\n", "\r\n"))
        self.assertEqual(story.catatan["V01"], st.Note("a b", (
            (0.5, 1.25, "Halo semua"), (1.3, 1.9, "ini baris kedua"))))
        self.assertEqual(st.set_note(board, story, "V01", "", "").catatan["V01"], st.Note())
        self.assertEqual(st.parse_speech("WEBVTT\n\n00:01.000 --> 00:02.500 align:start\nhai"),
                         ((1.0, 2.5, "hai"),))
        for source, text, speech in (("V09", "a", None), ("V01", "x" * 501, None),
                                     ("V01", None, "bukan subtitle"),
                                     ("V01", None, "00:01:00,000 --> 00:01:02,000\njauh")):
            with self.subTest(source, speech=speech), self.assertRaises(ValidationError):
                st.set_note(board, story, source, text, speech)

    def test_save_and_load(self):
        self.assertEqual(st.load_story(self.folder), st.Story())
        story, _ = self.ready(direction="arah", can_repeat=True)
        story = st.set_note(self.project.board, story, "V01", "catatan", SRT)
        st.save_story(self.folder, story)
        self.assertEqual(st.load_story(self.folder), story)
        file = self.folder / st.STORY_FILE
        good = json.loads(file.read_bytes())
        for change in ({"versi": 2}, {"temuan": {}}, {"pilihan": {"jenis": 1}}, {"catatan": []},
                       {"dicoret": None}, None):
            with self.subTest(change):
                file.write_text("{" if change is None else json.dumps({**good, **change}))
                with self.assertRaises(ValidationError):
                    st.load_story(self.folder)

    def test_command_line_flow(self):
        def run(*args, code=0):
            with contextlib.redirect_stdout(io.StringIO()) as out, \
                    contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(studio.main([str(arg) for arg in args]), code, errors.getvalue())
            return out.getvalue() + errors.getvalue()

        srt, reply = self.dir / "a.srt", self.dir / "jawaban.txt"
        srt.write_text(SRT, "utf-8")
        run("style", self.folder, code=1)
        self.assertIn("2 baris ucapan", run("note", self.folder, "V01", "pantai", "--ucapan", srt))
        self.assertIn("Tidak ada yang dikirim", run("ask", self.folder, "--coret"))
        text = manual.read_request(self.folder, 1)
        code = re.search(r'"permintaan": "(\w+)"', text)[1]
        request = base.Request(1, code, text)
        reply.write_text(json.dumps(reply_analysis(request, "V01-S1", "V02-S1")), "utf-8")
        self.assertIn("Gaya 2: Tenang", run("answer", self.folder, reply))
        run("style", self.folder, "--gaya", 2, "--durasi", 2)
        code = re.search(r'"permintaan": "(\w+)"', manual.read_request(self.folder, 2))[1]
        before = pj.open_project(self.folder).board
        reply.write_text(json.dumps({"permintaan": code, "klip": [clip("V08-S1", 0, 1)]}), "utf-8")
        self.assertIn("Kirim pesan ini ke AI", run("answer", self.folder, reply, code=1))
        self.assertEqual(pj.open_project(self.folder).board, before)
        answer = json.dumps({"permintaan": code, "klip": [clip("V02-S1", 0, 1), clip("V01-S1", 0, 1)]})
        with mock.patch("sys.stdin", io.StringIO(answer)):
            run("answer", self.folder, "-")
        self.assertEqual([s.sumber for s in pj.open_project(self.folder).board.shots], ["V02", "V01"])
        run("approve", self.folder)
        run("render", self.folder, "-o", self.out)
        tl.verify_video(self.out, 50, Fraction(25))


class WebTests(RenderTestCase):
    def setUp(self):
        super().setUp()
        self.project = self.new()
        self.server = web.ReviewServer(self.folder)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.cookie = f"{self.server.cookie}={self.server.code}"

    def ask(self, method, path, body=None, **headers):
        """Kirim permintaan; header bernilai None dihilangkan."""
        host = f"127.0.0.1:{self.server.server_port}"
        sent = {"Host": host, "Cookie": self.cookie, "Origin": self.server.origin,
                "Content-Type": "application/json"}
        sent.update({name.replace("_", "-"): value for name, value in headers.items()})
        connection = http.client.HTTPConnection(host, timeout=30)
        self.addCleanup(connection.close)
        connection.putrequest(method, path, skip_host=True)
        content = json.dumps(body).encode() if not isinstance(body, bytes) else body
        if method == "POST":
            sent.setdefault("Content-Length", str(len(content)))
        for name, value in sent.items():
            if value is not None:
                connection.putheader(name, value)
        connection.endheaders(content if method == "POST" else None)
        response = connection.getresponse()
        return response, response.read()

    def state(self):
        response, body = self.ask("GET", "/api/keadaan")
        self.assertEqual(response.status, 200)
        return json.loads(body)

    def post(self, path, expected=200, version=None, **body):
        body["versi"] = version or self.state()["versi"]
        response, answer = self.ask("POST", path, body)
        answer = json.loads(answer)
        self.assertEqual(response.status, expected, answer)
        return answer

    def edit(self, action, expected=200, version=None, **data):
        return self.post("/api/edit", expected, version, aksi=action, data=data)

    def finish(self, kind, **options):
        self.post("/api/mulai", jenis=kind, **options)
        self.server.review._job.wait(60)
        return self.state()

    # Akses

    def test_sign_in(self):
        page = self.server.url.removeprefix(self.server.origin)
        response, _ = self.ask("GET", page, Cookie=None)
        self.assertEqual((response.status, response.headers["Location"]), (303, "/"))
        cookie = response.headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        response, body = self.ask("GET", "/", Cookie=cookie.partition(";")[0])
        self.assertEqual(response.status, 200)
        self.assertIn(b"Storyboard", body)
        self.assertIn("default-src 'none'", response.headers["Content-Security-Policy"])
        self.assertEqual(self.ask("GET", "/masuk?kode=salah")[0].status, 403)
        self.assertEqual(self.ask("GET", "/masuk?kode=%C3%A9")[0].status, 403)
        self.assertGreaterEqual(len(self.server.code), 32)

    def test_everything_needs_the_code(self):
        for path in ("/", "/app.js", "/api/keadaan", "/gambar?sumber=V01&waktu=0", "/hasil.mp4"):
            for cookie in (None, "", f"{self.server.cookie}=salah", "a=b; ;=;"):
                with self.subTest(path, cookie=cookie):
                    self.assertEqual(self.ask("GET", path, Cookie=cookie)[0].status, 403)
        self.assertEqual(self.ask("POST", "/api/edit", {}, Cookie=None)[0].status, 403)

    def test_other_sites_are_refused(self):
        before = (self.folder / pj.PROJECT_FILE).read_bytes()
        body = {"aksi": "buang", "data": {"id": "shot-01"}, "versi": self.state()["versi"]}
        for headers in ({"Origin": "https://jahat.example"}, {"Origin": None}, {"Origin": "null"},
                        {"Content_Type": "text/plain"}, {"Host": "jahat.example"}):
            with self.subTest(headers):
                self.assertEqual(self.ask("POST", "/api/edit", body, **headers)[0].status, 403)
        self.assertEqual(self.ask("GET", "/", Host="jahat.example")[0].status, 403)
        self.assertEqual((self.folder / pj.PROJECT_FILE).read_bytes(), before)

    def test_only_project_files_are_served(self):
        for path in ("/proyek.json", "/../proyek.json", "/%2e%2e/proyek.json", "/__init__.py",
                     "/cache/", "//etc/passwd", "/gambar?sumber=../a&waktu=0", "/pratinjau.mp4"):
            with self.subTest(path):
                self.assertEqual(self.ask("GET", path)[0].status, 404)

    def test_bad_requests(self):
        self.assertEqual(self.ask("POST", "/api/edit", b"{")[0].status, 400)
        self.assertEqual(self.ask("POST", "/api/edit", b"[" * 60000)[0].status, 400)
        self.assertEqual(self.ask("POST", "/api/edit", [])[0].status, 400)
        self.assertEqual(self.ask("POST", "/api/lain", {})[0].status, 404)
        for length in ("99999999", "-1", "x"):
            with self.subTest(length):
                self.assertEqual(self.ask("POST", "/api/edit", b"", Content_Length=length)[0].status, 413)

    # Edit

    def test_edits_are_saved_to_the_project(self):
        self.edit("pindah", id="shot-02", urutan=1)
        self.edit("klip", id="shot-01", mulai=0.5, selesai=1.5, volume_db=-3, bisu=True,
                  catatan="<b>pembuka</b>")
        self.edit("tambah", sumber="V02", mulai=0.2, selesai=0.8, urutan=1)
        self.edit("buang", id="shot-02")
        state = self.edit("pengaturan", warna="hangat", bingkai="penuh", fade_akhir=0.2,
                          volume_musik=0.4)
        board = pj.open_project(self.folder).board
        self.assertEqual(order(board), ["shot-03", "shot-01"])
        shot = board.shots[1]
        self.assertEqual((shot.mulai, shot.selesai, shot.volume_db, shot.bisu, shot.catatan),
                         (0.5, 1.5, -3, True, "<b>pembuka</b>"))
        self.assertEqual((board.pengaturan.warna.preset, board.pengaturan.musik.volume), ("hangat", 0.4))
        self.assertEqual(state["shots"], sb.board_to_dict(board)["shots"])

    def test_undo(self):
        first = pj.open_project(self.folder).board
        self.assertFalse(self.state()["bisa_urungkan"])
        self.edit("buang", id="shot-01")
        self.edit("pengaturan", fps=30)
        self.edit("urungkan")
        state = self.edit("urungkan")
        self.assertFalse(state["bisa_urungkan"])
        self.assertEqual(pj.open_project(self.folder).board, first)
        self.edit("urungkan", expected=400)

    def test_bad_edits_change_nothing(self):
        before = (self.folder / pj.PROJECT_FILE).read_bytes()
        for action, data in (
            ("lain", {}), (None, {}), ("pindah", {"id": "shot-01", "urutan": 9}),
            ("pindah", {"id": "shot-01", "urutan": "1"}), ("buang", {"id": "shot-09"}),
            ("buang", {}), ("klip", {"id": "shot-01", "selesai": 99}),
            ("klip", {"id": "shot-01", "mulai": None}), ("klip", {"id": "shot-01", "sumber": "V02"}),
            ("tambah", {"sumber": []}), ("tambah", {"sumber": "V09"}),
            ("pengaturan", {"lebar": 7}), ("pengaturan", {"warna": "ungu"}),
            ("pengaturan", {"subtitle": "/etc/passwd"}), ("setujui", {"id": "shot-01"}),
        ):
            with self.subTest(action, data=data):
                self.assertIn("kesalahan", self.post("/api/edit", 400, aksi=action, data=data))
        self.post("/api/edit", 400, aksi="buang", data=[])
        self.assertEqual((self.folder / pj.PROJECT_FILE).read_bytes(), before)

    def test_stale_page_cannot_overwrite_newer_changes(self):
        old = self.edit("pengaturan", fps=30)["versi"]
        project = pj.open_project(self.folder)  # diubah lewat terminal
        self.save(project, sb.move_shot(project.board, "shot-01", 2))
        self.edit("buang", expected=409, version=old, id="shot-01")
        self.assertEqual(len(pj.open_project(self.folder).board.shots), 2)
        self.assertFalse(self.state()["bisa_urungkan"])

    def test_approval(self):
        self.assertFalse(self.state()["disetujui"])
        self.assertTrue(self.edit("setujui")["disetujui"])
        self.assertFalse(self.edit("klip", id="shot-01", mulai=0.2)["disetujui"])

    def test_missing_video_is_shown(self):
        lost = Path(shutil.copy(self.b, self.dir / "asal.mp4"))
        self.save(self.project, pj.add_video(self.project, lost))
        self.assertEqual({s["status"] for s in self.state()["sumber"]}, {"ada"})
        source = replace(self.project.board.sumber["V02"], lokasi="hilang.mp4")
        project = pj.open_project(self.folder)
        self.save(project, replace(project.board, sumber={**project.board.sumber, "V02": source}))
        self.assertEqual([s["status"] for s in self.state()["sumber"]], ["ada", "hilang"])
        self.assertIn("V02 hilang", self.edit("setujui", expected=400)["kesalahan"])
        self.assertEqual(self.ask("GET", "/gambar?sumber=V02&waktu=0")[0].status, 404)

    # Gambar dan video

    def test_frames(self):
        images = []
        for time in ("0", "1.00", "2"):  # 2 detik = ujung video
            response, body = self.ask("GET", f"/gambar?sumber=V01&waktu={time}")
            self.assertEqual((response.status, body[:2]), (200, b"\xff\xd8"))
            images.append(body)
        self.assertEqual(len(set(images)), 3)
        with mock.patch.object(web, "extract_frame", side_effect=AssertionError):
            self.assertEqual(self.ask("GET", "/gambar?sumber=V01&waktu=1")[1], images[1])
        for query in ("sumber=V01", "sumber=V01&waktu=x", "sumber=V01&waktu=nan",
                      "sumber=V01&waktu=-1", "sumber=V01&waktu=99", "waktu=1"):
            with self.subTest(query):
                self.assertEqual(self.ask("GET", f"/gambar?{query}")[0].status, 404)

    def test_video_ranges(self):
        data = bytes(range(256)) * 4
        (self.folder / "pratinjau.mp4").write_bytes(data)
        for header, status, expected in (
            (None, 200, data), ("bytes=0-9", 206, data[:10]), ("bytes=1000-", 206, data[1000:]),
            ("bytes=-5", 206, data[-5:]), ("bytes=5-99999", 206, data[5:]), ("aneh", 200, data),
            ("bytes=5000-", 416, None),
        ):
            with self.subTest(header):
                response, body = self.ask("GET", "/pratinjau.mp4", Range=header)
                self.assertEqual(response.status, status)
                if expected is not None:
                    self.assertEqual(body, expected)
        self.assertEqual(response.headers["Content-Range"], "bytes */1024")

    def test_replaced_video_is_not_mixed(self):
        """Bila file diganti saat dikirim, kiriman berhenti dan file tidak tertahan."""
        video = self.folder / "pratinjau.mp4"
        video.write_bytes(b"a" * 40_000_000)
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=30)
        self.addCleanup(connection.close)
        connection.request("GET", "/pratinjau.mp4", headers={"Cookie": self.cookie})
        response = connection.getresponse()
        first = response.read(1000)
        (self.folder / "baru.mp4").write_bytes(b"b" * 40_000_000)
        os.replace(self.folder / "baru.mp4", video)
        with self.assertRaises(http.client.IncompleteRead) as caught:
            response.read()
        self.assertEqual(set(first + caught.exception.partial), {ord("a")})

    # Pekerjaan

    def test_preview_approve_render(self):
        state = self.finish("preview")
        self.assertEqual(state["pekerjaan"]["status"], "selesai", state["pekerjaan"])
        self.assertTrue(state["pratinjau"]["cocok"])
        self.assertFalse(self.edit("pindah", id="shot-01", urutan=2)["pratinjau"]["cocok"])
        job = self.finish("render")["pekerjaan"]
        self.assertEqual(job["status"], "gagal")
        self.assertIn("belum disetujui", job["pesan"])
        self.edit("setujui")
        state = self.finish("render")
        self.assertEqual(state["pekerjaan"]["status"], "selesai", state["pekerjaan"])
        tl.verify_video(self.folder / "hasil.mp4", 75, Fraction(25))
        self.assertEqual(self.finish("render")["pekerjaan"]["status"], "gagal")  # tanpa izin timpa
        self.assertEqual(self.finish("render", timpa=True)["pekerjaan"]["status"], "selesai")

    def test_analyze_and_auto(self):
        self.assertIsNone(self.state()["sumber"][0]["adegan"])
        state = self.finish("analyze")
        self.assertEqual(state["sumber"][0]["adegan"][0]["label"], "V01-S1")
        before = pj.open_project(self.folder).board
        state = self.finish("auto", durasi=1)
        self.assertEqual((len(state["shots"]), state["bisa_urungkan"]), (1, True))
        self.edit("urungkan")
        self.assertEqual(pj.open_project(self.folder).board, before)
        self.post("/api/mulai", 400, jenis="auto", durasi="--help")
        self.post("/api/mulai", 400, jenis="clean")

    def test_story_flow(self):
        def tell(action, expected=200, **data):
            return self.post("/api/cerita", expected, aksi=action, data=data)

        def code(state, step):
            return re.search(r'"permintaan": "(\w+)"', state["cerita"]["permintaan"][step - 1])[1]

        for action, data in (("lain", {}), ("jawaban", {}), ("jawaban", {"teks": "x"}),
                             ("gaya", {"gaya": 1}), ("catatan", {}), ("catatan", {"sumber": "V09"}),
                             ("catatan", {"sumber": "V01", "teks": 5})):
            with self.subTest(action, data=data):
                tell(action, 400, **data)
        for labels in (None, "V01-S1", ["--help"], [1]):
            self.post("/api/mulai", 400, jenis="ask", coret=labels)
        state = tell("catatan", sumber="V01", teks="pantai", ucapan=SRT)
        self.assertEqual(state["cerita"]["catatan"], {"V01": {"teks": "pantai", "ucapan": 2}})

        state = self.finish("ask", coret=[])
        self.assertEqual(state["pekerjaan"]["status"], "selesai", state["pekerjaan"])
        self.assertEqual(len(state["cerita"]["lembar"]), 2)  # satu tegak, satu mendatar
        sheet = state["cerita"]["lembar"][0][0]
        self.assertEqual(self.ask("GET", f"/lembar/{sheet}")[1][:2], b"\xff\xd8")
        for path in ("/lembar/1-analisis.txt", "/lembar/tegak-99.jpg", "/lembar/../proyek.json"):
            self.assertEqual(self.ask("GET", path)[0].status, 404)

        answer = reply_analysis(base.Request(1, code(state, 1), ""), "V01-S1", "V02-S1")
        bad = tell("jawaban", 400, teks=json.dumps({**answer, "jenis": "horor"}))
        self.assertIn("Perbaiki", bad["perbaikan"])
        state = tell("jawaban", teks=json.dumps(answer))
        self.assertEqual(state["cerita"]["temuan"]["gaya"][0]["nama"], "Cepat")
        state = tell("gaya", gaya=1, jenis="umum", durasi=2, arahan="", boleh_ulang=False)
        before = pj.open_project(self.folder).board
        answer = {"permintaan": code(state, 2), "ringkasan": "alur", "klip": [clip("V02-S1", 0, 1)]}
        state = tell("jawaban", teks=json.dumps(answer))
        self.assertEqual([shot["sumber"] for shot in state["shots"]], ["V02"])
        self.assertEqual(state["catatan"][0], "Alur: alur")
        self.edit("urungkan")
        self.assertEqual(pj.open_project(self.folder).board, before)

        (self.folder / st.STORY_FILE).write_text("{")
        state = self.state()  # halaman lain tetap berjalan
        self.assertIn("rusak", state["cerita"]["kesalahan"])
        self.assertEqual(len(state["shots"]), 2)

    def test_stop_job(self):
        big = make_video(self.dir / "besar.mp4", "1920x1080", 8, 30)
        project = pj.open_project(self.folder)
        self.save(project, sb.change_settings(pj.add_video(project, big), lebar=1920, tinggi=1080))
        self.edit("setujui")
        self.post("/api/mulai", jenis="render")
        self.post("/api/mulai", 409, jenis="preview")
        deadline = time.monotonic() + 20
        while not list(self.folder.glob("cache/.*")) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.state()["pekerjaan"]["status"], "berjalan")
        self.assertEqual(self.post("/api/hentikan")["pekerjaan"]["status"], "dihentikan")
        self.assertEqual(list(self.folder.glob("cache/.*")), [])
        self.assertFalse((self.folder / "hasil.mp4").exists())

    @unittest.skipIf(os.name == "nt", "sinyal POSIX")
    def test_web_command_stops_cleanly(self):
        for number, expected in ((signal.SIGINT, 0), (signal.SIGTERM, 143)):
            with self.subTest(number):
                process = subprocess.Popen(
                    [sys.executable, "studio.py", "web", str(self.folder), "--tanpa-browser"],
                    cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    preexec_fn=lambda: signal.signal(signal.SIGINT, signal.default_int_handler),
                )
                self.assertRegex(process.stdout.readline(), r"http://127\.0\.0\.1:\d+/masuk\?kode=")
                process.stdout.readline()
                time.sleep(0.3)
                process.send_signal(number)
                _, errors = process.communicate(timeout=20)
                self.assertEqual((process.returncode, "Traceback" in errors), (expected, False))

    def test_web_command_errors(self):
        for args in (("web", self.dir / "tidak-ada"),
                     ("web", self.folder, "--port", self.server.server_port),
                     ("web", self.folder, "--port", 99999)):
            with self.subTest(args), contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(studio.main([str(arg) for arg in args]), 1)
                self.assertTrue(errors.getvalue().startswith("Error: "))


if __name__ == "__main__":
    unittest.main()
