"""Pengujian dasar dengan render FFmpeg sungguhan pada video buatan."""

import contextlib
import io
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import main  # noqa: E402
from editor import audio, color, cutting, ffmpeg, merging, subtitle  # noqa: E402
from editor.errors import EditorError, FFmpegError, ValidationError  # noqa: E402
from editor.validation import check_range, parse_time  # noqa: E402

SRT = "1\n00:00:00,000 --> 00:00:02,000\nHalo dunia\n"
INVERT_LUT = "LUT_3D_SIZE 2\n" + "".join(
    f"{1 - r} {1 - g} {1 - b}\n" for b in (0, 1) for g in (0, 1) for r in (0, 1)
)


def ffmpeg_raw(*args):
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-y", *map(str, args)],
        check=True, capture_output=True,
    ).stdout


def make_video(path, size="320x240", duration=2, fps=25, tone=440, picture="testsrc2"):
    source = f"{picture}{'=' if '=' not in picture else ':'}s={size}:r={fps}:d={duration}"
    args = ["-f", "lavfi", "-i", source]
    if tone:
        args += ["-f", "lavfi", "-i", f"sine=f={tone}:d={duration}"]
    ffmpeg_raw(*args, "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", path)
    return path


def frame(path, at=1):
    """Satu frame sebagai byte RGB."""
    return ffmpeg_raw("-ss", at, "-i", path, "-frames:v", 1, "-f", "rawvideo",
                      "-pix_fmt", "rgb24", "-")


def difference(first, second):
    """Selisih rata-rata dua frame."""
    return sum(abs(a - b) for a, b in zip(first, second, strict=True)) / len(first)


def loudness(path, start=0, duration=2):
    """Amplitudo rata-rata audio pada rentang waktu tertentu."""
    raw = ffmpeg_raw("-ss", start, "-t", duration, "-i", path, "-vn", "-ac", 1,
                     "-f", "s16le", "-")
    samples = memoryview(raw).cast("h")
    return sum(map(abs, samples)) / max(len(samples), 1)


class EngineTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.shared = Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.shared)
        cls.video = make_video(cls.shared / "video.mp4")
        cls.silent = make_video(cls.shared / "silent.mp4", "240x320", 1, 30, tone=None)
        cls.music = cls.shared / "music.wav"
        ffmpeg_raw("-f", "lavfi", "-i", "sine=f=880:d=0.5", cls.music)

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.out = self.dir / "out.mp4"

    def assert_video(self, path, duration, size=(320, 240), has_audio=True):
        info = ffmpeg.probe(path)
        self.assertAlmostEqual(info.duration, duration, delta=0.1)
        self.assertEqual((info.width, info.height), size)
        self.assertEqual(info.has_audio, has_audio)


class ValidationTests(EngineTestCase):
    def test_parse_time(self):
        for text, seconds in (("12.5", 12.5), (3, 3), ("01:30", 90), ("1:02:03.5", 3723.5)):
            self.assertEqual(parse_time(text), seconds)
        for text in ("", "abc", "-1", "1:75", "1:60:00", "nan", "1e400"):
            with self.subTest(text), self.assertRaises(ValidationError):
                parse_time(text)

    def test_check_range(self):
        for value in (float("nan"), float("inf"), 5, "x", None):
            with self.subTest(value), self.assertRaises(ValidationError):
                check_range("Nilai", value, 0, 1)

    def test_bad_files(self):
        empty = self.dir / "empty.mp4"
        empty.touch()
        for source in (self.dir / "missing.mp4", self.dir, empty, self.music):
            with self.subTest(source), self.assertRaises(ValidationError):
                cutting.cut_video(source, self.out)
        with self.assertRaises(ValidationError):
            cutting.cut_video(self.video, self.dir / "out.txt")

    def test_corrupt_file(self):
        corrupt = self.dir / "corrupt.mp4"
        corrupt.write_bytes(b"bukan video" * 100)
        with self.assertRaises(FFmpegError):
            cutting.cut_video(corrupt, self.out)

    def test_never_writes_over_input(self):
        before = self.video.read_bytes()
        with self.assertRaises(ValidationError):
            cutting.cut_video(self.video, self.video, overwrite=True)
        self.assertEqual(self.video.read_bytes(), before)

    def test_overwrite_is_explicit(self):
        self.out.write_text("lama")
        with self.assertRaises(ValidationError):
            cutting.cut_video(self.video, self.out)
        self.assertEqual(self.out.read_text(), "lama")
        cutting.cut_video(self.video, self.out, end=1, overwrite=True)
        self.assert_video(self.out, 1)

    def test_failed_render_leaves_old_output(self):
        self.out.write_text("lama")
        with self.assertRaises(FFmpegError):
            ffmpeg.render(["-i", str(self.video), "-vf", "tidakada"], self.out)
        self.assertEqual(self.out.read_text(), "lama")
        self.assertEqual(list(self.dir.iterdir()), [self.out])

    def test_output_parent_is_a_file(self):
        blocker = self.dir / "bukan-folder"
        blocker.write_text("isi")
        for output in (blocker / "x.mp4", blocker / "sub" / "x.mp4"):
            with self.subTest(output), self.assertRaises(ValidationError):
                cutting.cut_video(self.video, output)
        # render() sendiri juga tidak boleh membocorkan OSError.
        with self.assertRaises(FFmpegError):
            ffmpeg.render(["-i", str(self.video)], blocker / "x.mp4")
        self.assertEqual(blocker.read_text(), "isi")

    def test_missing_ffmpeg(self):
        with mock.patch("shutil.which", return_value=None), self.assertRaises(FFmpegError):
            cutting.cut_video(self.video, self.out)


class CuttingTests(EngineTestCase):
    def test_cut(self):
        cutting.cut_video(self.video, self.out, "0.5", "00:01.5")
        self.assert_video(self.out, 1)

    def test_end_is_limited_to_video(self):
        cutting.cut_video(self.video, self.out, 1, 99)
        self.assert_video(self.out, 1)

    def test_invalid_range(self):
        for start, end in ((5, None), (1, 1), (1.5, 0.5)):
            with self.subTest((start, end)), self.assertRaises(ValidationError):
                cutting.cut_video(self.video, self.out, start, end)

    def test_odd_size(self):
        odd = self.dir / "odd.mkv"
        ffmpeg_raw("-f", "lavfi", "-i", "testsrc2=s=321x241:d=1", "-c:v", "ffv1", odd)
        cutting.cut_video(odd, self.out)
        self.assert_video(self.out, 1, (320, 240), has_audio=False)

    def make_sparse(self, name, *extra):
        """Video 4 detik yang hanya punya satu keyframe, di awal."""
        path = self.dir / name
        ffmpeg_raw("-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=4",
                   "-f", "lavfi", "-i", "sine=d=4", "-c:v", "libx264", "-preset", "ultrafast",
                   "-pix_fmt", "yuv420p", "-g", 250, "-c:a", "aac", *extra, path)
        return path

    def test_sparse_keyframes(self):
        reference = self.make_sparse("acuan.mp4")
        frames = {at: frame(reference, at) for at in (0.92, 0.96, 1, 1.04, 1.08)}
        for name, extra in (
            ("a.ts", ()), ("a.mts", ("-f", "mpegts")), ("a.mpg", ("-c:a", "mp2")),
            ("a.flv", ()), ("a.mkv", ()), ("a.mp4", ()),
        ):
            with self.subTest(name):
                source = self.make_sparse(name, *extra)
                cutting.cut_video(source, self.out, 1, 3, overwrite=True)
                self.assert_video(self.out, 2)
                first = frame(self.out, 0)
                closest = min(frames, key=lambda at: difference(first, frames[at]))
                self.assertEqual(closest, 1)
                self.assertGreater(loudness(self.out), 500)

    def test_never_returns_audio_only(self):
        long_audio = self.dir / "audio-panjang.mp4"
        ffmpeg_raw("-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=1",
                   "-f", "lavfi", "-i", "sine=d=4", "-pix_fmt", "yuv420p", long_audio)
        for source, start in ((self.video, 1.99), (self.silent, 0.99), (long_audio, 2)):
            for suffix in (".mp4", ".mkv"):
                out = self.dir / f"kosong{suffix}"
                with self.subTest((source.name, suffix)):
                    with self.assertRaises(EditorError) as caught:
                        cutting.cut_video(source, out, start)
                    self.assertIn("gambar", str(caught.exception))
                    self.assertFalse(out.exists())
                    self.assertFalse(list(self.dir.glob("*.partial*")))

    def test_last_frame_can_be_cut(self):
        cutting.cut_video(self.video, self.out, 1.96)
        self.assertTrue(ffmpeg.probe(self.out).has_video)

    def test_audio_track_is_kept_after_audio_ends(self):
        short_audio = self.dir / "audio-pendek.mp4"
        ffmpeg_raw("-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=3",
                   "-f", "lavfi", "-i", "sine=d=1", "-pix_fmt", "yuv420p", short_audio)
        cutting.cut_video(short_audio, self.out, 2)
        self.assert_video(self.out, 1)
        self.assertLess(loudness(self.out, 0, 1), 50)


class MergingTests(EngineTestCase):
    def test_merge_different_videos(self):
        merging.merge_videos([self.video, self.silent, self.video], self.out)
        self.assert_video(self.out, 5)
        self.assertGreater(loudness(self.out, 0.2, 1.5), 500)
        self.assertLess(loudness(self.out, 2.2, 0.6), 50)
        self.assertGreater(loudness(self.out, 3.3, 1.4), 500)

    def test_merge_without_audio(self):
        merging.merge_videos([self.silent, self.silent], self.out)
        self.assert_video(self.out, 2, (240, 320), has_audio=False)

    def test_rotated_first_video(self):
        rotated = self.dir / "rotated.mp4"
        ffmpeg_raw("-display_rotation", 90, "-i", self.video, "-c", "copy", rotated)
        merging.merge_videos([rotated, self.video], self.out)
        self.assert_video(self.out, 4, (240, 320))

    def test_needs_two_videos(self):
        with self.assertRaises(ValidationError):
            merging.merge_videos([self.video], self.out)


class SubtitleTests(EngineTestCase):
    def test_burn_with_difficult_names(self):
        black = make_video(self.dir / "hitam.mp4", picture="color=black")
        subs = self.dir / "it's, a [test]: 100%.srt"
        subs.write_text(SRT, encoding="utf-8")
        out = self.dir / "hasil, 'baru': 50%.mp4"
        subtitle.burn_subtitle(black, subs, out, font_size=30)
        self.assert_video(out, 2)
        self.assertLess(max(frame(black)), 40)
        self.assertGreater(max(frame(out)), 200)

    def test_invalid_subtitles(self):
        cases = {"a.srt": b"tanpa waktu", "b.srt": b"\xff\xfe\x00-->", "c.txt": SRT.encode()}
        for name, content in cases.items():
            file = self.dir / name
            file.write_bytes(content)
            with self.subTest(name), self.assertRaises(ValidationError):
                subtitle.burn_subtitle(self.video, file, self.out)


class AudioTests(EngineTestCase):
    def test_extract(self):
        for suffix in (".mp3", ".m4a", ".wav", ".flac"):
            with self.subTest(suffix):
                out = audio.extract_audio(self.video, self.dir / f"suara{suffix}")
                info = ffmpeg.probe(out)
                self.assertTrue(info.has_audio and not info.has_video)
                self.assertAlmostEqual(info.duration, 2, delta=0.15)

    def test_replace_keeps_video_length(self):
        audio.replace_audio(self.video, self.music, self.out)
        self.assert_video(self.out, 2)
        self.assertGreater(loudness(self.out, 0, 0.4), 500)
        self.assertLess(loudness(self.out, 1, 0.8), 50)

    def test_music_loops(self):
        for source, duration, size in ((self.video, 2, (320, 240)), (self.silent, 1, (240, 320))):
            with self.subTest(source.name):
                audio.add_background_music(source, self.music, self.out, 0.5, overwrite=True)
                self.assert_video(self.out, duration, size)
                self.assertGreater(loudness(self.out, duration - 0.4, 0.3), 300)

    def test_volume(self):
        audio.change_volume(self.video, self.out, -20)
        self.assertAlmostEqual(loudness(self.out) / loudness(self.video), 0.1, delta=0.02)

    def test_normalize(self):
        audio.normalize_audio(self.video, self.out)
        self.assert_video(self.out, 2)
        self.assertGreater(loudness(self.out), loudness(self.video))

    def test_errors(self):
        with self.assertRaises(ValidationError):
            audio.extract_audio(self.silent, self.dir / "x.mp3")
        with self.assertRaises(ValidationError):
            audio.change_volume(self.silent, self.out, 3)
        with self.assertRaises(ValidationError):
            audio.add_background_music(self.video, self.music, self.out, volume=9)


class ColorTests(EngineTestCase):
    def test_all_presets(self):
        for name, settings in color.PRESETS.items():
            with self.subTest(name):
                color.grade_color(self.video, self.out, settings, overwrite=True)
                self.assert_video(self.out, 2)

    def test_black_and_white(self):
        color.grade_color(self.video, self.out, color.PRESETS["hitam-putih"])
        pixels = frame(self.out)
        spread = max(
            max(pixels[i:i + 3]) - min(pixels[i:i + 3]) for i in range(0, len(pixels), 3)
        )
        self.assertLessEqual(spread, 6)

    def test_temperature_direction(self):
        gray = make_video(self.dir / "abu.mp4", picture="color=gray", tone=None)
        for preset, warm in (("hangat", True), ("dingin", False)):
            with self.subTest(preset):
                color.grade_color(gray, self.out, color.PRESETS[preset], overwrite=True)
                red, _, blue = frame(self.out)[:3]
                self.assertEqual(red > blue, warm)
                self.assertNotEqual(red, blue)

    def test_lut(self):
        black = make_video(self.dir / "hitam.mp4", picture="color=black", tone=None)
        lut = self.dir / "it's: a, lut.cube"
        lut.write_text(INVERT_LUT)
        color.grade_color(black, self.out, lut=lut)
        self.assertGreater(min(frame(self.out)[:3]), 240)

    def test_invalid_settings(self):
        with self.assertRaises(ValidationError):
            color.ColorSettings(contrast=99)


class CommandLineTests(EngineTestCase):
    def run_main(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main.main([str(arg) for arg in args])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_every_command(self):
        subs = self.dir / "teks.srt"
        subs.write_text(SRT)
        v, o = self.video, ("-o", self.out, "--overwrite")
        for args in (
            ("check",),
            ("info", v),
            ("cut", v, "--start", "0.5", *o),
            ("merge", v, self.silent, *o),
            ("subtitle", v, subs, *o),
            ("audio", "extract", v, "-o", self.dir / "a.mp3"),
            ("audio", "replace", v, self.music, *o),
            ("audio", "music", v, self.music, *o),
            ("audio", "volume", v, "--db", "-5", *o),
            ("audio", "normalize", v, *o),
            ("color", v, "--preset", "hangat", "--brightness", "-0.1", *o),
        ):
            with self.subTest(args[:2]):
                code, _, stderr = self.run_main(*args)
                self.assertEqual((code, stderr), (0, ""))

    def test_error_is_readable(self):
        code, _, stderr = self.run_main("cut", self.dir / "missing.mp4", "-o", self.out)
        self.assertEqual(code, 1)
        self.assertTrue(stderr.startswith("Error: File tidak ditemukan"))
        self.assertNotIn("Traceback", stderr)

    @unittest.skipIf(sys.platform == "win32", "Windows tidak mengirim SIGTERM")
    def test_stop_signals_clean_up(self):
        source = make_video(self.dir / "besar.mp4", "1280x720", duration=20, tone=None)
        for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            with self.subTest(number.name):
                folder, temp = self.dir / number.name, self.dir / f"tmp-{number.name}"
                folder.mkdir()
                temp.mkdir()
                process = subprocess.Popen(
                    [sys.executable, ROOT / "main.py", "color", source, "-o", folder / "x.mp4"],
                    env={**os.environ, "TMPDIR": str(temp)},
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                deadline = time.monotonic() + 15
                while not list(folder.iterdir()) and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(list(folder.iterdir()), "render belum mulai")
                process.send_signal(number)
                _, stderr = process.communicate(timeout=15)
                running = subprocess.run(
                    ["ps", "-axo", "args"], capture_output=True, text=True
                ).stdout
                self.assertNotIn(str(folder), running)
                self.assertEqual(list(folder.iterdir()), [])
                self.assertEqual(list(temp.iterdir()), [])
                self.assertEqual(process.returncode, 128 + number)
                self.assertEqual(stderr.decode().strip(), "Dibatalkan.")

    def test_errors_share_one_base(self):
        self.assertTrue(issubclass(ValidationError, EditorError))
        self.assertTrue(issubclass(FFmpegError, EditorError))


@unittest.skipUnless(shutil.which("git") and (ROOT / ".git").exists(), "bukan repo Git")
class GitIgnoreTests(unittest.TestCase):
    def ignored(self, path):
        command = ["git", "-C", str(ROOT), "check-ignore", "-q", "--no-index", path]
        return subprocess.run(command).returncode == 0

    def test_media_and_secrets_are_ignored(self):
        extensions = (
            "mp4 MOV mkv m4v avi webm wmv flv mpg mpeg m2v vob 3gp 3g2 ts mts m2ts mxf ogv "
            "braw r3d mp3 wav m4a flac aac ogg opus wma aiff aif ac3 mka amr "
            "png JPG jpeg gif webp bmp tif tiff heic psd"
        ).split()
        secrets = (
            ".env", ".env.local", "prompts/.env", "a.key", "a.pem", "a.p12", "a.pfx",
            "id_rsa", "id_ed25519", "credentials.json", "google-credentials.json",
            "secrets.json", "secret.yaml", "secrets.toml", "client_secret_1.json",
            "token.json", "token.txt", "service-account.json", "cookies.txt", ".netrc",
        )
        for path in (*(f"klip.{extension}" for extension in extensions), *secrets,
                     "assets/a/b.bin", "output/a.srt"):
            with self.subTest(path):
                self.assertTrue(self.ignored(path))

    def test_project_files_are_not_ignored(self):
        for path in ("main.py", "README.md", "requirements.txt", "editor/audio.py",
                     "editor/tokens.py", "prompts/potong.txt", "assets/.gitkeep",
                     "output/.gitkeep", ".env.example"):
            with self.subTest(path):
                self.assertFalse(self.ignored(path))


if __name__ == "__main__":
    unittest.main()
