"""Pengujian ucapan per kata dan caption. whisper.cpp diganti program tiruan, tanpa model."""

import json
import sys
import threading
import unittest
from dataclasses import replace
from unittest import mock

from test_director import (
    ROOT, SRT, CommandLineTests, DirectorTestCase, RenderTestCase, WebTests, ffmpeg_raw, make_video,
)

from director import caption_ass as ca
from director import captions as cp
from director import project as pj
from director import speech as sp
from director import storyboard as sb
from director import timeline as tl
from director import web
from editor.errors import EditorError, FFmpegError, ValidationError

# Meniru whisper-cli: memeriksa argumennya, mencatat panggilan, lalu menulis JSON.
FAKE = """#!{python}
import json, pathlib, sys
args = sys.argv[1:]
here = pathlib.Path(__file__).parent
value = lambda name: args[args.index(name) + 1]
assert "-nfa" in args and "-ojf" in args and value("-dtw") == "large.v3.turbo"
assert pathlib.Path(value("-f")).read_bytes()[:4] == b"RIFF"
with (here / "panggilan.txt").open("a") as log:
    log.write(value("-l") + "\\n")
if (here / "gagal").exists():
    sys.exit("model rusak")
pathlib.Path(value("-of") + ".json").write_bytes((here / "jawaban.json").read_bytes())
"""


def token(text, end, p=0.9):
    return {"text": text, "t_dtw": round(end * 100), "p": p}


def answer(*segments):
    return {"transcription": [
        {"tokens": [token("[_BEG_]", -0.01), *tokens]} for tokens in segments
    ]}


def texts(words):
    return [word.teks for word in words]


class WordTests(unittest.TestCase):
    """Membaca hasil whisper.cpp dan menepatkan waktunya."""

    def test_pieces_become_words(self):
        words = sp.read_words(answer(
            [token(" Dib", 0.3), token("ang", 0.4, 0.4), token("ga", 0.5), token("-", 0.55),
             token("banggain", 0.8), token(",", 1.0), token(" C", 1.2), token("200", 1.5)],
            [token("Ini", 1.8), token(".", 1.9)],
        ))
        self.assertEqual(texts(words), ["Dibangga-banggain,", "C200", "Ini."])
        # Tanda baca tidak memperpanjang kata, tetapi menggeser awal kata berikutnya.
        self.assertEqual([(w.mulai, w.selesai) for w in words], [(0, 0.8), (1.0, 1.5), (1.5, 1.8)])
        self.assertEqual([w.yakin for w in words], [0.4, 0.9, 0.9])

    def test_sounds_are_not_words(self):
        words = sp.read_words(answer(
            [token(" [", 0.1), token("Musik", 0.3), token("]", 0.4)], [token(" (tawa)", 0.6)],
            [token(" ♪", 0.7), token(" la", 0.8), token(" ♪", 0.9)], [token(" ...", 1.0)],
            [token(" -", 1.1), token(" halo", 1.5)],
        ))
        self.assertEqual(texts(words), ["halo"])

    def test_unreadable_results(self):
        for data in ({}, [], None, {"transcription": [{}]}, {"transcription": [{"tokens": [{}]}]},
                     answer([token(" halo", -0.01)])):
            with self.subTest(data), self.assertRaises(FFmpegError):
                sp.read_words(data)

    def align(self, levels, *words, duration=None):
        words = [sp.Word(text, start, end, 0.9) for text, start, end in words]
        return [(w.teks, w.mulai, w.selesai)
                for w in sp.align_words(words, levels, duration or len(levels) / 100)]

    def test_start_moves_to_end_of_pause(self):
        levels = [-60.0] * 50 + [-10.0] * 50 + [-60.0] * 40 + [-10.0] * 60
        self.assertEqual(self.align(levels, ("satu", 0, 1.0), ("dua", 1.0, 2.0)),
                         [("satu", 0.5, 1.0), ("dua", 1.4, 2.0)])

    def test_connected_speech_uses_measured_shift(self):
        self.assertEqual(self.align([-10.0] * 200, ("satu", 0, 1.0), ("dua", 1.0, 1.1)),
                         [("satu", 0.08, 1.0), ("dua", 1.04, 1.1)])

    def test_short_silence_inside_word_is_not_a_pause(self):
        levels = [-10.0] * 50 + [-60.0] * 10 + [-10.0] * 40
        self.assertEqual(self.align(levels, ("sepatu", 0, 1.0)), [("sepatu", 0.08, 1.0)])

    def test_pause_is_found_in_noise_and_for_quiet_speaker(self):
        noisy = [-10.0] * 50 + [-24.0] * 30 + [-10.0] * 50
        self.assertEqual(self.align(noisy, ("satu", 0, 0.5), ("dua", 0.5, 1.3))[1][1], 0.8)
        # Hening mutlak dan orang lain yang lebih keras tidak mengubah batasnya.
        quiet = [-5.0] * 500 + [-120.0] * 400 + [-30.0] * 50 + [-45.0] * 30 + [-30.0] * 50
        self.assertEqual(self.align(quiet, ("satu", 9, 9.5), ("dua", 9.5, 10.3))[1][1], 9.8)

    def test_invented_words_in_silence_are_dropped(self):
        levels = [-10.0] * 100 + [-60.0] * 100
        self.assertEqual(self.align(levels, ("ada", 0, 1.0), ("kasih", 1.2, 2.0)),
                         [("ada", 0.08, 1.0)])

    def test_words_never_overlap_or_pass_the_end(self):
        words = [("a", 0, 0.5), ("b", 0.5, 0.5), ("c", 0.5, 0.5), ("d", 0.5, 0.9), ("e", 0.9, 3)]
        result = self.align([-10.0] * 100, *words)
        self.assertEqual([item[0] for item in result], ["a", "b", "c", "d", "e"][:len(result)])
        for one, other in zip(result, result[1:]):
            self.assertLessEqual(one[2], other[1])
        self.assertLessEqual(result[-1][2], 1.0)

    def test_model_names(self):
        for name, preset in (("ggml-large-v3-turbo-q5_0.bin", "large.v3.turbo"),
                             ("ggml-small.bin", "small"), ("ggml-medium-q5_0.bin", "medium"),
                             ("ggml-base.en.bin", "base.en"), ("ggml-large-v3.bin", "large.v3")):
            self.assertEqual(sp._preset(sp.Path(name)), preset)
        with self.assertRaises(ValidationError):
            sp._preset(sp.Path("model.bin"))


class EditTests(unittest.TestCase):
    def setUp(self):
        self.speech = sp.Speech("x", "m", "id", (
            sp.Word("customer", 1.0, 1.4, 0.3), sp.Word("ku", 1.4, 1.6, 0.9),
            sp.Word("beli", 2.0, 2.4, 0.9),
        ))

    def edit(self, *args, **kwargs):
        return sp.edit_words(self.speech, *args, **kwargs)

    def test_replace_merge_split_delete(self):
        changed = self.edit(1, text="pelanggan")
        self.assertEqual(changed.kata[0], sp.Word("pelanggan", 1.0, 1.4, 1.0))
        self.assertTrue(changed.dikoreksi)
        merged = self.edit(1, 2, text="customerku").kata
        self.assertEqual((merged[0].teks, merged[0].mulai, merged[0].selesai, len(merged)),
                         ("customerku", 1.0, 1.6, 2))
        split = self.edit(3, text=" mau\nbeli ").kata[2:]
        self.assertEqual([(w.teks, w.mulai, w.selesai) for w in split],
                         [("mau", 2.0, 2.171), ("beli", 2.171, 2.4)])
        self.assertEqual(texts(self.edit(2, text="").kata), ["customer", "beli"])
        self.assertEqual(self.edit(1, 3, text="").kata, ())

    def test_change_time(self):
        self.assertEqual(self.edit(3, start=1.8, end=2.6).kata[2], sp.Word("beli", 1.8, 2.6, 0.9))

    def test_marks(self):
        words = self.edit(1, 2, emphasis=True, opens=True).kata
        self.assertEqual([(w.tekan, w.baru) for w in words],
                         [(True, True), (True, False), (False, False)])
        marked = replace(self.speech, kata=words)
        kept = sp.edit_words(marked, 1, 2, text="customerku").kata[0]
        self.assertEqual((kept.tekan, kept.baru), (True, True))
        self.assertFalse(sp.edit_words(marked, 1, emphasis=False).kata[0].tekan)

    def test_bad_edits(self):
        for args, kwargs in (
            ((0,), {"text": "a"}), ((4,), {"text": "a"}), ((2, 1), {"text": "a"}), ((1,), {}),
            ((1, 2), {"start": 1}), ((3,), {"start": 1.5}), ((3,), {"start": 2.4}),
            ((3,), {"end": float("nan")}), ((3,), {"end": 9, "duration": 3}),
            ((2,), {"text": "a b c d e f g h"}), ((1,), {"text": "a" * 201}),
        ):
            with self.subTest(args=args, **kwargs), self.assertRaises(ValidationError):
                self.edit(*args, **kwargs)


class FakeWhisperCase(DirectorTestCase):
    """Proyek dengan V01 (2 dtk, bersuara) dan V02 (1 dtk), serta whisper-cli tiruan."""

    def setUp(self):
        super().setUp()
        self.tools = self.dir / "alat"
        self.tools.mkdir()
        self.program = self.tools / "whisper-cli"
        self.program.write_text(FAKE.format(python=sys.executable))
        self.program.chmod(0o755)
        (self.tools / sp.MODEL_FILE).write_bytes(b"model")
        self.reply(answer([token(" Halo", 0.5), token(" dunia", 0.9, 0.2)]))
        for patch in (mock.patch.object(sp, "MODEL_FOLDER", self.tools),
                      mock.patch.object(sp, "find_program", lambda: str(self.program))):
            patch.start()
            self.addCleanup(patch.stop)
        self.log = []

    def reply(self, data):
        (self.tools / "jawaban.json").write_text(json.dumps(data))

    def calls(self):
        file = self.tools / "panggilan.txt"
        return file.read_text().split() if file.exists() else []

    def transcribe(self, project, *wanted, **options):
        return sp.transcribe_project(project, wanted, report=self.log.append, **options)


class TranscribeTests(FakeWhisperCase):
    def test_result_is_stored_and_not_repeated(self):
        project = self.new()
        before = (self.folder / pj.PROJECT_FILE).read_bytes()
        book, warnings = self.transcribe(project)
        self.assertEqual((warnings, self.calls()), ([], ["id", "id"]))
        self.assertEqual(texts(book.sumber["V01"].kata), ["Halo", "dunia"])
        self.assertEqual(sp.load_speech(self.folder), book)
        self.assertEqual(self.transcribe(project)[0], book)
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual((self.folder / pj.PROJECT_FILE).read_bytes(), before)

    def test_times_belong_to_the_source(self):
        project = self.new()
        book, _ = self.transcribe(project)
        project = self.save(project, sb.change_shot(project.board, "shot-01", mulai=0.4))
        project = self.save(project, sb.move_shot(project.board, "shot-01", 2))
        self.assertEqual(sp.words_of(project, sp.load_speech(self.folder), "V01"),
                         book.sumber["V01"])

    def test_again_replaces_and_keeps_a_backup(self):
        project = self.new()
        book, _ = self.transcribe(project, "V01")
        fixed = sp.edit_words(book.sumber["V01"], 1, text="Hai")
        sp.save_speech(self.folder, replace(book, sumber={"V01": fixed}))
        self.assertEqual(texts(self.transcribe(project)[0].sumber["V01"].kata), ["Hai", "dunia"])
        book, _ = self.transcribe(project, "V01", again=True, language="en")
        self.assertEqual(texts(book.sumber["V01"].kata), ["Halo", "dunia"])
        self.assertEqual(self.calls()[-1], "en")
        self.assertIn("Hai", (self.folder / sp.BACKUP_FILE).read_text("utf-8"))

    def test_silent_video_is_never_sent(self):
        quiet = self.dir / "sunyi.mp4"
        ffmpeg_raw("-i", self.a, "-af", "volume=-50dB", "-c:v", "copy", quiet)
        mute = make_video(self.dir / "bisu.mp4", tone=None)
        book, warnings = self.transcribe(self.new(quiet, mute))
        self.assertEqual((warnings, self.calls()), ([], []))
        self.assertEqual([item.kata for item in book.sumber.values()], [(), ()])

    def test_late_audio_keeps_video_time(self):
        """Audio yang mulai 0,5 dtk setelah gambar tidak membuat waktu kata bergeser."""
        late = self.dir / "telat.mp4"
        ffmpeg_raw("-i", self.a, "-itsoffset", "0.5", "-i", self.a, "-map", "0:v", "-map", "1:a",
                   "-c", "copy", late)
        self.reply(answer([token(" Halo", 1.2)]))
        book, _ = self.transcribe(self.new(late))
        self.assertAlmostEqual(book.sumber["V01"].kata[0].mulai, 0.5, delta=0.03)

    def test_failure_keeps_finished_work(self):
        project = self.new()
        book, _ = self.transcribe(project, "V01")
        (self.tools / "gagal").touch()
        again, warnings = self.transcribe(project)
        self.assertEqual((again, len(warnings)), (book, 1))
        with self.assertRaisesRegex(ValidationError, "V01"):
            self.transcribe(project, "V01", again=True)
        self.assertEqual(sp.load_speech(self.folder), book)

    def test_missing_and_replaced_video(self):
        clip = make_video(self.dir / "c.mp4", duration=1)
        project = self.new(clip, self.b)
        self.transcribe(project)
        make_video(clip, duration=1, tone=600)
        _, warnings = self.transcribe(project, again=True)
        self.assertEqual(len(warnings), 1)
        project = self.save(project, pj.relink(project, "V01", clip, accept_changed=True))
        with self.assertRaisesRegex(ValidationError, "--ulang"):
            sp.words_of(project, sp.load_speech(self.folder), "V01")
        self.assertIn("--ulang", self.transcribe(project)[1][0])
        book, _ = self.transcribe(project, again=True)
        self.assertTrue(sp.words_of(project, book, "V01").kata)

    def test_missing_tools(self):
        project = self.new()
        for options in ({"language": "indonesia"}, {"language": "-x"},
                        {"model": self.dir / "tidak-ada.bin"}):
            with self.subTest(options), self.assertRaises(ValidationError):
                self.transcribe(project, **options)
        with self.assertRaises(ValidationError):
            self.transcribe(project, "V09")
        mock.patch.stopall()
        with mock.patch.dict("os.environ", {"PATH": str(self.dir)}), \
                mock.patch.object(sp, "MODEL_FOLDER", self.dir), \
                self.assertRaisesRegex(ValidationError, "README"):
            sp.find_program()
        with mock.patch.dict("os.environ", {"PATH": str(self.dir)}), \
                mock.patch.object(sp, "MODEL_FOLDER", self.tools):
            self.assertEqual(sp.find_program(), str(self.program))


class SpeechFileTests(FakeWhisperCase):
    def test_broken_file_is_refused_and_untouched(self):
        book, _ = self.transcribe(self.new())
        file = self.folder / sp.SPEECH_FILE
        good = json.loads(file.read_text("utf-8"))
        word = {"teks": "a", "mulai": 0, "selesai": 1, "yakin": 1}
        for words in ([{**word, "selesai": 0}], [{**word, "teks": " "}], [word, word],
                      [{**word, "mulai": "0"}], [{**word, "asing": 1}], [{"teks": "a"}]):
            good["sumber"]["V01"]["kata"] = words
            for content in (json.dumps(good), "{", "[]", '{"versi": 9}'):
                file.write_text(content)
                with self.subTest(content[:60]), self.assertRaises(ValidationError):
                    sp.load_speech(self.folder)
                self.assertEqual(file.read_text(), content)

    def test_failed_save_keeps_old_words(self):
        book, _ = self.transcribe(self.new())
        file = self.folder / sp.SPEECH_FILE
        before = file.read_bytes()
        with mock.patch.object(pj.os, "fsync", side_effect=OSError(28, "penuh")), \
                self.assertRaises(EditorError):
            sp.save_speech(self.folder, replace(book, sumber={}))
        self.assertEqual(file.read_bytes(), before)
        self.assertEqual(list(self.folder.glob(".*.partial")), [])

    def test_change_from_outside_is_not_overwritten(self):
        book, _ = self.transcribe(self.new())
        sp.save_speech(self.folder, replace(book, sumber={}))
        with self.assertRaisesRegex(EditorError, "program lain"):
            sp.save_speech(self.folder, book)


class SpeechCommandTests(FakeWhisperCase):
    run_cli, ok = CommandLineTests.run_cli, CommandLineTests.ok

    def test_transcribe_show_and_correct(self):
        self.new()
        self.assertIn("V01: Halo dunia", self.ok("transcribe", self.folder, "V01"))
        out = self.ok("words", self.folder, "V01")
        self.assertRegex(out, r"2 +0\.\d\d - 0\.90 +dunia +\? periksa")
        out = self.ok("word", self.folder, "V01", 2, "--teks", "dunia baru", "--selesai", "1.2")
        self.assertRegex(out, r"3 +0\.\d\d - 1\.20 +baru\n")
        self.assertNotIn("periksa", out)
        self.ok("word", self.folder, "V01", 1, "--sampai", 3, "--teks", "")
        self.assertIn("tidak ada ucapan", self.ok("words", self.folder, "V01"))

    def test_bad_input_changes_nothing(self):
        self.new()
        self.ok("transcribe", self.folder)
        file = self.folder / sp.SPEECH_FILE
        before = file.read_bytes()
        for args in (("word", self.folder, "V01", 9, "--teks", "a"),
                     ("word", self.folder, "V01", 1), ("word", self.folder, "V09", 1),
                     ("word", self.folder, "V01", 1, "--selesai", "99"),
                     ("words", self.folder, "V09"), ("transcribe", self.folder, "V09")):
            with self.subTest(args):
                code, _, err = self.run_cli(*args)
                self.assertEqual(code, 1)
                self.assertIn("Error:", err)
                self.assertEqual(file.read_bytes(), before)


def word(text, start, end, **marks):
    return sp.Word(text, start, end, 0.9, **marks)


class SplitTests(unittest.TestCase):
    """Pembagian kata menjadi caption."""

    def split(self, *words, start=0, length=10, **style):
        found = cp.split_words(words, start, length, cp.CaptionStyle(**style))
        return [(c.teks, round(c.mulai, 3), round(c.selesai, 3)) for c in found]

    def names(self, *words, **options):
        return [item[0] for item in self.split(*words, **options)]

    def test_count_and_timing(self):
        words = [word(str(n), n * 0.5, n * 0.5 + 0.4) for n in range(5)]
        self.assertEqual(self.split(*words),
                         [("0 1", 0, 0.92), ("2 3", 1.0, 1.92), ("4", 2.0, 2.9)])
        self.assertEqual(self.names(*words, kata=1), list("01234"))
        self.assertEqual(self.names(*words, kata=6), ["0 1 2 3 4"])

    def test_breaks_at_sentence_and_pause(self):
        self.assertEqual(self.names(word("a", 0, 0.5), word("b.", 0.5, 1), word("c", 1, 1.5),
                                    word("d", 2, 2.5), word("e", 2.5, 3), kata=6),
                         ["a b", "c", "d e"])
        self.assertEqual(self.names(word("a", 0, 0.5), word("b", 0.5, 1, baru=True)), ["a", "b"])

    def test_quick_words_are_joined_and_none_is_lost(self):
        quick = [word(str(n), n * 0.15, n * 0.15 + 0.1) for n in range(9)]
        names = self.names(*quick)
        self.assertEqual(" ".join(names).split(), list("012345678"))
        self.assertTrue(all(len(name.split()) >= 3 for name in names[:-1]), names)
        # Kata sisa di akhir kalimat ikut caption sebelumnya, bukan kalimat berikutnya.
        self.assertEqual(self.names(
            word("Yang", 0, 0.4), word("bikin", 0.4, 0.8), word("mobil", 0.8, 1.2),
            word("nyaman", 1.2, 1.6), word("nih", 1.6, 1.8), word("Lihat", 1.8, 2.3, baru=True),
        ), ["Yang bikin", "mobil nyaman nih", "Lihat"])

    def test_words_at_clip_edges(self):
        words = [word("luar", 0, 0.9), word("sisa", 0.8, 1.0), word("tepi", 0.9, 1.5),
                 word("akhir", 2.7, 3.2), word("lewat", 2.9, 3.6)]
        self.assertEqual(self.split(*words, start=1, length=2, kata=1),
                         [("tepi", 0, 1.0), ("akhir", 1.7, 2.0)])

    def test_text_options(self):
        words = [word("\"Halo,", 0, 0.5), word("Al-Azhar!", 0.5, 1), word("...", 1, 1.4)]
        self.assertEqual(self.names(*words), ["Halo Al-Azhar"])
        self.assertEqual(self.names(*words, huruf="kapital"), ["HALO AL-AZHAR"])
        self.assertEqual(self.names(*words, tanda_baca=True), ["\"Halo, Al-Azhar!", "..."])


class ScriptTests(unittest.TestCase):
    """Font dan isi file ASS."""

    @classmethod
    def setUpClass(cls):
        cls.font = ca.read_font(cp.FONT_FILE)

    def script(self, text, width=1080, height=1920, **look):
        look = ca.Look(**{"ukuran": 5.6, "mendatar": 50, "tegak": 29, "warna": "FFFFFF",
                          "warna_tekan": "FFA767", "cahaya": 100, "latar": 100, **look})
        pieces = tuple(ca.Piece(item, index * 0.5, index == 1)
                       for index, item in enumerate(text.split()))
        return ca.write_script([ca.Caption(pieces, 2)], look, self.font, width, height)

    def test_font(self):
        self.assertEqual((self.font.nama, self.font.tebal), ("Inter", 700))
        self.assertGreater(self.font.width("mmmm"), 2 * self.font.width("iiii"))
        self.assertEqual(self.font.missing("añ 日本"), "日本")
        self.assertIn("SIL OPEN FONT LICENSE",
                      (cp.FONT_FILE.parent / "Inter-LICENSE.txt").read_text("utf-8"))

    def test_broken_fonts(self):
        good = cp.FONT_FILE.read_bytes()
        with mock.patch.object(ca.Path, "read_bytes") as read:
            for data in (b"", b"bukan font", good[:300], good[:100000],
                         good.replace(b"cmap", b"xxxx", 1)):
                read.return_value = data
                with self.subTest(len(data)), self.assertRaises(ValidationError):
                    ca.read_font(cp.FONT_FILE)

    def test_each_word_has_its_own_line_and_color(self):
        script = self.script("satu dua")
        lines = [line for line in script.splitlines() if line.startswith("Dialogue")]
        self.assertEqual(len(lines), 1 + 2 * 3)  # latar, lalu tiga lapis per kata
        self.assertEqual(sum("&H67A7FF&" in line for line in lines), 1)
        self.assertIn("Dialogue: 2,0:00:00.50,0:00:02.00", script)
        self.assertEqual(len(self.script("satu dua", cahaya=0, latar=0).split("Dialogue")), 3)

    def test_text_cannot_inject_commands(self):
        script = self.script("{\\fs900}x \\N")
        self.assertIn("(/fs900)x", script)
        self.assertNotIn("\\N", script)

    def test_long_words_shrink_to_fit(self):
        def size(text, **options):
            return float(self.script(text, **options).split("\\fs")[1].split("\\")[0])
        normal, small = size("satu dua"), size("dipertanggungjawabkannya kesinambungan")
        self.assertAlmostEqual(normal, 0.056 * 1920 * self.font.baris, delta=0.1)
        self.assertLess(small, normal * 0.8)
        self.assertLess(size("satu dua", mendatar=25), normal)
        self.assertEqual(size("dipertanggungjawabkannya", width=1920, height=1080), normal)


class CaptionRenderCase(FakeWhisperCase, RenderTestCase):
    """Klip hitam 360x640 agar tulisan bisa diukur dari kecerahannya."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.dark = cls.shared / "gelap.mp4"
        ffmpeg_raw("-f", "lavfi", "-i", "color=c=0x202020:s=360x640:r=30:d=3", "-f", "lavfi",
                   "-i", "sine=f=440:d=3", "-c:v", "libx264", "-pix_fmt", "yuv420p", cls.dark)

    def captioned(self, *words, **style):
        project = self.new(self.dark, self.a)
        source = project.board.sumber["V01"]
        self.put(project, *words)
        cp.save_style(self.folder, cp.CaptionStyle(aktif=True, **style))
        self.assertEqual(source.durasi, 3)
        return project

    def put(self, project, *words):
        book = sp.load_speech(self.folder)
        speech = sp.Speech(project.board.sumber["V01"].sidik_jari, "m", "id", words)
        sp.save_speech(self.folder, replace(book, sumber={"V01": speech}))


class CaptionRenderTests(CaptionRenderCase):
    def light(self, video, frame, box=(0, 0, 360, 640)):
        """Titik terang pada satu frame: (jumlah, kiri, atas, kanan, bawah)."""
        left, top, right, bottom = box
        data = ffmpeg_raw("-i", video, "-vf", f"select=eq(n\\,{frame})", "-frames:v", "1",
                          "-f", "rawvideo", "-pix_fmt", "gray", "-")
        found = [(index % 360, index // 360) for index, value in enumerate(data) if value > 200]
        found = [(x, y) for x, y in found if left <= x < right and top <= y < bottom]
        if not found:
            return 0, 0, 0, 0, 0
        xs, ys = zip(*found)
        return len(found), min(xs), min(ys), max(xs), max(ys)

    WORDS = (word("satu", 0.5, 0.9), word("dua", 1.0, 1.4), word("tiga", 1.5, 1.9))

    def test_words_appear_when_spoken_and_stay_in_place(self):
        project = self.captioned(*self.WORDS)
        self.render(project)
        light = {frame: self.light(self.out, frame) for frame in (14, 18, 29, 33, 43, 48)}
        self.assertEqual(light[14][0], 0)  # belum diucapkan
        self.assertGreater(light[18][0], 100)
        self.assertLess(light[29][3], 200)  # hanya kata pertama, di kiri
        self.assertGreater(light[33][3], 200)
        self.assertAlmostEqual(light[33][1], light[29][1], delta=1)
        self.assertEqual(light[43][0], 0)  # layar kosong di antara dua caption
        self.assertGreater(light[48][0], 100)
        middle = (light[48][2] + light[48][4]) / 2
        self.assertAlmostEqual(middle, 0.29 * 640, delta=8)
        self.assertAlmostEqual((light[33][1] + light[33][3]) / 2, 180, delta=4)
        self.assertEqual(self.light(self.out, 95)[0] > 0, True)  # klip kedua memang terang

    def test_letters_squeeze_before_leaving(self):
        self.render(self.captioned(*self.WORDS))
        before, after = self.light(self.out, 35), self.light(self.out, 42)
        ratio = (after[3] - after[1]) / (before[3] - before[1])
        self.assertTrue(0.86 < ratio < 0.96, ratio)

    def test_emphasis_and_position(self):
        self.render(self.captioned(replace(self.WORDS[0], tekan=True), tegak=70, warna="00FF00"))
        data = ffmpeg_raw("-i", self.out, "-vf", "select=eq(n\\,22)", "-frames:v", "1", "-f",
                          "rawvideo", "-pix_fmt", "rgb24", "-")
        orange = [n for n in range(0, len(data), 3)
                  if data[n] > 230 and 140 < data[n + 1] < 195 and data[n + 2] < 140]
        self.assertGreater(len(orange), 50)
        self.assertAlmostEqual(sum(n // 1080 for n in orange) / len(orange), 0.7 * 640, delta=12)

    def test_time_follows_cut_clip_at_other_rates(self):
        project = self.captioned(self.WORDS[2])
        board = sb.change_shot(project.board, "shot-01", mulai=1.0)
        for rate, first in ((25, 13), (29.97, 15), (60, 30)):
            with self.subTest(rate):
                self.render(self.save(pj.open_project(self.folder),
                                      sb.change_settings(board, fps=rate)))
                # Frame pertama masih samar, jadi yang diperiksa sebelum dan sesudahnya.
                self.assertEqual(self.light(self.out, first - 1)[0], 0)
                self.assertGreater(self.light(self.out, first + 4)[0], 50)

    def test_sound_and_length_are_unchanged(self):
        project = self.captioned(*self.WORDS)
        self.render(project)
        other = self.dir / "tanpa.mp4"
        cp.save_style(self.folder, cp.CaptionStyle())
        self.render(pj.open_project(self.folder), other)
        sounds = [ffmpeg_raw("-i", file, "-map", "0:a", "-f", "md5", "-") for file in
                  (self.out, other)]
        self.assertEqual(sounds[0], sounds[1])
        rate = project.board.pengaturan.frame_rate
        self.assertEqual(len(tl.verify_video(self.out, 150, rate)),
                         len(tl.verify_video(other, 150, rate)))

    def test_only_the_changed_clip_is_rendered_again(self):
        project = self.captioned(*self.WORDS)
        project = self.save(project, sb.add_shot(project.board, "V01", 1.4, 3))
        self.render(project)
        self.assertEqual(self.rendered(), ["shot-01", "shot-02", "shot-03"])
        self.put(project, replace(self.WORDS[0], teks="lima"), *self.WORDS[1:])
        self.render(pj.open_project(self.folder))
        self.assertEqual(self.rendered(), ["shot-01"])

    def test_without_captions_nothing_changes(self):
        """Proyek lama: sidik persetujuan, cache, dan perintah render tetap sama."""
        project = self.new(self.dark)
        plain = (pj.asset_prints(project), tl._cache_key(project, tl._jobs(project)[0], (), {}),
                 tl._picture_filters(project.board.pengaturan, tl._jobs(project)[0], {}))
        self.assertNotIn("caption", plain[2])
        self.put(project, *self.WORDS)  # ucapan ada, tetapi caption belum dinyalakan
        self.assertEqual(pj.asset_prints(project), plain[0])
        cp.save_style(self.folder, cp.CaptionStyle(aktif=True))
        silent = self.save(project, sb.change_shot(project.board, "shot-01", bisu=True))
        self.assertEqual(pj.asset_prints(silent), {})

    def test_changes_cancel_approval(self):
        project = self.captioned(*self.WORDS)
        project = self.render(project)
        before = self.out.read_bytes()
        changes = (
            lambda: self.put(project, replace(self.WORDS[0], teks="lima"), *self.WORDS[1:]),
            lambda: cp.save_style(self.folder, cp.CaptionStyle(aktif=True, ukuran=7)),
            lambda: cp.save_style(self.folder, cp.CaptionStyle()),
        )
        for change in changes:
            change()
            with self.assertRaisesRegex(ValidationError, "disetujui"):
                tl.render_final(pj.open_project(self.folder), self.out, True, self.log.append)
            self.assertEqual(self.out.read_bytes(), before)

    def test_preview_has_captions(self):
        project = self.captioned(*self.WORDS)
        file = tl.render_preview(project, self.log.append)
        self.assertGreater(self.light(file, 35)[0], 100)

    def test_problems_are_reported_before_rendering(self):
        project = self.captioned(word("日本", 0.5, 1))
        with self.assertRaisesRegex(ValidationError, "日"):
            tl.check_project(project)
        self.put(project, *self.WORDS)
        with mock.patch.object(tl, "_has_filter", return_value=False), \
                self.assertRaisesRegex(ValidationError, "libass"):
            tl.check_project(project)
        cp.save_style(self.folder, cp.CaptionStyle(aktif=True, font="hilang.ttf"))
        with self.assertRaises(ValidationError):
            tl.check_project(project)


class CaptionCommandTests(CaptionRenderCase):
    run_cli, ok = CommandLineTests.run_cli, CommandLineTests.ok

    def test_settings(self):
        self.new(self.dark, self.a)
        self.assertIn("belum ditranskripsi", self.ok("caption", self.folder))
        self.assertFalse((self.folder / cp.CAPTION_FILE).exists())
        self.ok("transcribe", self.folder, "V01")
        self.ok("word", self.folder, "V01", 2, "--tekan", "ya")
        out = self.ok("caption", self.folder, "--aktif", "ya", "--kata", 3, "--warna-tekan",
                      "#ff0000", "--tegak", 60, "--font", ROOT / "fonts/Inter-Bold.ttf")
        self.assertIn("Halo *dunia*", out)
        style = cp.load_style(self.folder)
        self.assertEqual((style.kata, style.warna_tekan, style.tegak), (3, "FF0000", 60))
        self.assertTrue(style.font.endswith("fonts/Inter-Bold.ttf"))
        self.ok("caption", self.folder, "--font", "bawaan", "--tanda-baca", "ya")
        self.assertIsNone(cp.load_style(self.folder).font)

    def test_bad_settings_change_nothing(self):
        self.new(self.dark)
        self.ok("caption", self.folder, "--aktif", "ya")
        file = self.folder / cp.CAPTION_FILE
        before = file.read_bytes()
        fake = self.dir / "palsu.ttf"
        fake.write_bytes(b"bukan font")
        for args in (("--kata", 0), ("--kata", 7), ("--ukuran", 50), ("--ukuran", "nan"),
                     ("--warna", "merah"), ("--tegak", 200), ("--latar", -1), ("--font", fake),
                     ("--font", self.dir / "tidak-ada.ttf")):
            with self.subTest(args):
                code, _, err = self.run_cli("caption", self.folder, *args)
                self.assertEqual(code, 1, err)
                self.assertEqual(file.read_bytes(), before)
        for content in ("{", "[]", '{"versi": 1}', '{"versi": 2}'):
            file.write_text(content)
            self.assertEqual(self.run_cli("caption", self.folder)[0], 1)
            self.assertEqual(file.read_text(), content)


class CaptionFrameTests(CaptionRenderCase):
    """Gambar contoh harus sama dengan frame yang sama di pratinjau."""

    def difference(self, first, second):
        return sum(abs(a - b) for a, b in zip(first, second)) / len(first)

    def test_same_as_preview(self):
        project = self.captioned(*CaptionRenderTests.WORDS)
        subtitle = self.dir / "teks.srt"
        subtitle.write_text(SRT, "utf-8")
        board = sb.change_shot(project.board, "shot-01", mulai=0.4)
        board = sb.move_shot(board, "shot-01", 2)
        board = sb.change_settings(board, fps=29.97, subtitle=str(subtitle), fade_akhir=0.1)
        project = self.save(pj.open_project(self.folder), board)
        tl.render_preview(project, self.log.append)
        first = board.frame_counts()[0]
        for shot, frame in (("shot-02", 3), ("shot-01", 3), ("shot-01", 5), ("shot-01", 24),
                            ("shot-01", 30)):
            with self.subTest(shot, frame=frame):
                image = tl.render_caption_sample(
                    project, shot, (frame + 0.5) * 1001 / 30000, self.dir / "contoh.jpg")
                number = frame + (first if shot == "shot-01" else 0)
                raw = ("-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-")
                wanted = ffmpeg_raw("-i", self.folder / tl.PREVIEW_FILE, "-vf",
                                    f"select=eq(n\\,{number})", *raw)
                found = ffmpeg_raw("-i", image, *raw)
                self.assertEqual(len(found), len(wanted))
                self.assertLess(self.difference(found, wanted), 1.5)

    def test_bad_requests(self):
        project = self.captioned(*CaptionRenderTests.WORDS)
        for shot, time in (("shot-09", 0), ("shot-01", -1), ("shot-01", 99),
                           ("shot-01", float("nan"))):
            with self.subTest(shot, time=time), self.assertRaises(ValidationError):
                tl.render_caption_sample(project, shot, time, self.dir / "x.jpg")
        self.assertFalse((self.dir / "x.jpg").exists())
        tl.render_caption_sample(project, "shot-01", 3, self.dir / "x.jpg")  # tepat di ujung


class MotionTests(CaptionRenderCase):
    """Tiap animasi diukur dari frame hasil rendernya, bukan dari isi file ASS."""

    SIZE = (360, 640)
    LOOK = {"ukuran": 5.6, "mendatar": 50, "tegak": 50, "warna": "FFFFFF", "warna_tekan": "FFFFFF",
            "cahaya": 0, "latar": 0}
    PIECES = (ca.Piece("satu", 0.2, False), ca.Piece("dua", 0.8, False))

    def frames(self, motion, **look):
        """Kecerahan tiap frame di 25 fps: caption 0,2 - 1,6 detik, kata kedua di 0,8."""
        width, height = self.SIZE
        script = ca.write_script([ca.Caption(self.PIECES, 1.6)], ca.Look(**{**self.LOOK, **look}),
                                 ca.read_font(cp.FONT_FILE), width, height, [motion])
        file = self.dir / "gerak.ass"
        file.write_text(script, "utf-8")
        raw = ffmpeg_raw(
            "-f", "lavfi", "-i", f"color=black:s={width}x{height}:r=25:d=2", "-vf",
            f"subtitles={file}:fontsdir={cp.FONT_FILE.parent}", "-f", "rawvideo",
            "-pix_fmt", "gray", "-")
        size = width * height
        self.assertEqual(len(raw), 50 * size)
        return [raw[at:at + size] for at in range(0, len(raw), size)]

    def box(self, frame, level=60):
        """Kotak tulisan yang terlihat: kiri, atas, kanan, bawah."""
        width = self.SIZE[0]
        spots = [(at % width, at // width) for at, value in enumerate(frame) if value > level]
        xs, ys = [x for x, _ in spots], [y for _, y in spots]
        return (min(xs), min(ys), max(xs) + 1, max(ys) + 1)

    def check_whole(self, frames, whole_at=30):
        """Aturan yang berlaku untuk semua animasi."""
        light = [sum(frame) for frame in frames]
        self.assertFalse(any(light[:5]), "muncul sebelum waktunya")
        self.assertTrue(all(light[5:39]), "ada frame kosong di tengah caption")
        self.assertFalse(any(light[40:]), "tertinggal setelah waktunya")
        # Setelah semua kata muncul, bentuk akhirnya sama untuk semua animasi.
        still = self.frames(ca.Motion("ikut-kata", "tanpa", "tanpa"))[20]
        difference = max(abs(a - b) for a, b in zip(frames[whole_at], still))
        self.assertLessEqual(difference, 3)
        return light

    def test_entrances(self):
        size, slope = {}, {}
        for name in ca.ENTRANCES:
            with self.subTest(name):
                frames = self.frames(ca.Motion(name, "naik", "tanpa"))
                light = self.check_whole(frames)
                self.assertLess(light[5], light[15] * 0.8)
                size[name] = [self.box(frame, 20) for frame in frames[5:18]]
                left, _, right, _ = self.box(frames[7])
                parts = [bytes(value if start <= at % 360 < start + 8 else 0
                               for at, value in enumerate(frames[7]))
                         for start in (left, right - 8)]  # dasar huruf pertama dan terakhir
                slope[name] = self.box(parts[0])[3] - self.box(parts[1])[3]
        width = {name: [right - left for left, _, right, _ in boxes]
                 for name, boxes in size.items()}
        for name in ("pop", "pantul", "membesar"):
            self.assertLess(width[name][0], width[name][-1] * 0.9, name)
        for name in ("pop", "pantul"):  # melewati ukuran akhir, lalu kembali
            self.assertGreater(max(width[name]), width[name][-1] + 1, name)
        self.assertLessEqual(max(width["membesar"]), width["membesar"][-1] + 1)
        self.assertLess(size["geser"][0][0], size["geser"][-1][0] - 10)
        self.assertGreater(slope["putar"], 2)  # sisi kiri lebih rendah
        self.assertLessEqual(abs(slope["pudar"]), 1)
        self.assertLess(max(width["pudar"]) - min(width["pudar"][1:]), 4)
        self.assertEqual(width["ketik"], sorted(width["ketik"]))
        self.assertGreaterEqual(len(set(width["ketik"])), 4)  # satu huruf demi satu huruf

    def test_word_motions(self):
        first = {}
        for name in ca.WORD_MOTIONS:
            with self.subTest(name):
                frames = self.frames(ca.Motion("ikut-kata", name, "tanpa"))
                self.check_whole(frames)
                first[name] = frames
        right = {name: self.box(frames[15], 25)[2] for name, frames in first.items()}
        whole = self.box(first["tanpa"][15], 25)[2]
        for name, value in right.items():
            if name in ("tanpa", "redup"):  # kata kedua sudah terlihat sebelum diucapkan
                self.assertAlmostEqual(value, whole, delta=1, msg=name)
            else:
                self.assertLess(value, whole - 40, name)
        word = first["redup"]
        second = lambda frame: sum(  # noqa: E731
            sum(frame[y * 360 + right["naik"] + 4:y * 360 + 360]) for y in range(640))
        self.assertTrue(0.15 < second(word[15]) / second(word[30]) < 0.6)
        self.assertGreater(self.box(first["naik"][5], 10)[1], self.box(first["naik"][15], 10)[1])
        self.assertLess(self.box(first["membesar"][6])[2] - self.box(first["membesar"][6])[0],
                        self.box(first["membesar"][15])[2] - self.box(first["membesar"][15])[0])
        # Kilat menyala juga saat cahayanya dimatikan, lalu padam.
        self.assertGreater(sum(first["kilat"][5]), 1.5 * sum(first["kilat"][15]))

    def test_exits(self):
        boxes = {}
        for name in ca.EXITS:
            with self.subTest(name):
                frames = self.frames(ca.Motion("ikut-kata", "tanpa", name))
                light = self.check_whole(frames)
                boxes[name] = [self.box(frame, 20) for frame in (frames[30], frames[38])]
                if name in ("pudar", "naik", "mengecil"):
                    self.assertLess(light[39], light[30] * 0.5)
                elif name == "tanpa":
                    self.assertEqual(frames[39], frames[30])
        width = {name: [b[2] - b[0] for b in pair] for name, pair in boxes.items()}
        self.assertLess(width["merapat"][1], width["merapat"][0] - 4)
        self.assertLess(width["mengecil"][1], width["mengecil"][0] - 10)
        self.assertLess(boxes["naik"][1][1], boxes["naik"][0][1] - 3)
        self.assertEqual(boxes["pudar"][1][1], boxes["pudar"][0][1])

    def test_very_short_caption_never_disappears(self):
        for masuk in ca.ENTRANCES:
            for keluar in ca.EXITS:
                script = ca.write_script(
                    [ca.Caption((ca.Piece("ya", 0.2, False),), 0.4)], ca.Look(**self.LOOK),
                    ca.read_font(cp.FONT_FILE), *self.SIZE, [ca.Motion(masuk, "naik", keluar)])
                for line in script.splitlines():
                    if line.startswith("Dialogue"):
                        start, end = line.split(",")[1:3]
                        self.assertLess(start, end)
                        self.assertNotIn("(-", line)  # tidak ada waktu negatif

    def test_outline_and_glow_color(self):
        still = ca.Motion("ikut-kata", "tanpa", "tanpa")
        plain = self.frames(still)[20]
        script = lambda **look: ca.write_script(  # noqa: E731
            [ca.Caption(self.PIECES, 1.6)], ca.Look(**{**self.LOOK, **look}),
            ca.read_font(cp.FONT_FILE), *self.SIZE, [still])
        self.assertIn("&HFFAA00&", script(cahaya=80, warna_cahaya="00AAFF"))
        self.assertNotIn("&HFFAA00&", script(cahaya=80))
        self.assertNotEqual(script(garis=60), script())
        self.assertEqual(self.box(self.frames(still, garis=60)[20]), self.box(plain))


class VariantTests(CaptionRenderCase):
    run_cli = CommandLineTests.run_cli

    def test_settings_from_previous_version(self):
        project = self.captioned(*CaptionRenderTests.WORDS)
        file = self.folder / cp.CAPTION_FILE
        data = json.loads(file.read_text("utf-8"))
        for name in ("jeda", "garis", "warna_cahaya", "gerak", "variasi"):
            del data[name]
        file.write_text(json.dumps(data), "utf-8")
        self.assertEqual(cp.load_style(self.folder), replace(cp.CaptionStyle(), **{
            name: getattr(cp.load_style(self.folder), name) for name in data if name != "versi"}))
        self.assertEqual(cp.load_style(self.folder).gerak, ca.Motion())
        self.assertTrue(tl.render_preview(project, self.log.append).is_file())
        for change in ({"siap_pakai": "diam"}, {"gerak": {"masuk": "pop"}}, {"lain": 1}):
            file.write_text(json.dumps({**data, **change}), "utf-8")
            with self.subTest(change), self.assertRaises(ValidationError):
                cp.load_style(self.folder)

    def test_change_style(self):
        style = cp.CaptionStyle(aktif=True, kata=3, tegak=60)
        for name in cp.PRESETS:
            changed = cp.change_style(style, {"siap_pakai": name})
            self.assertEqual((changed.aktif, changed.mendatar, changed.tegak), (True, 50, 60))
        self.assertEqual(cp.change_style(style, {"siap_pakai": "mesin-ketik"}).gerak.masuk, "ketik")
        motion = {"masuk": "pop", "kata": "naik", "keluar": "naik"}
        self.assertEqual(cp.change_style(style, {"variasi": [motion] * 5}).variasi,
                         (ca.Motion("pop", "naik", "naik"),) * 5)
        for bad in (
            {"siap_pakai": "x"}, {"siap_pakai": []}, {"gerak": None}, {"gerak": "pop"},
            {"gerak": {**motion, "masuk": "x"}}, {"gerak": {**motion, "kata": []}},
            {"gerak": {"masuk": "pop"}}, {"gerak": {**motion, "lain": 1}},
            {"variasi": [motion] * 6}, {"variasi": motion}, {"variasi": ["pop"]},
            {"variasi": None}, {"jeda": 301}, {"jeda": -1}, {"jeda": 1.5}, {"jeda": True},
            {"garis": 101}, {"garis": "1"}, {"garis": float("nan")}, {"warna_cahaya": "merah"},
            {"warna_cahaya": 1}, {"lain": 1},
        ):
            with self.subTest(bad), self.assertRaises(ValidationError):
                cp.change_style(style, bad)

    def test_gap_between_captions(self):
        words = [word("satu", 0, 1), word("dua", 1, 2)]
        for gap in (0, 80, 300):
            style = cp.CaptionStyle(aktif=True, kata=1, jeda=gap)
            first, second = cp.split_words(words, 0, 3, style)
            self.assertAlmostEqual(second.mulai - first.selesai, gap / 1000)

    def test_rotation_is_fixed_and_moves_with_each_clip(self):
        names = ("pop", "geser", "putar")
        motions = [ca.Motion(name, "naik", "tanpa") for name in names]
        captions = [ca.Caption((ca.Piece(f"kata{n}", n, False),), n + 0.9) for n in range(4)]
        font, look = ca.read_font(cp.FONT_FILE), ca.Look(**MotionTests.LOOK)
        script = lambda motions, first=0: [  # noqa: E731
            line for line in ca.write_script(captions, look, font, 360, 640, motions, first)
            .splitlines() if line.startswith("Dialogue")]
        alone = [script([motion]) for motion in motions]
        self.assertEqual(len({tuple(lines) for lines in alone}), 3)
        for first in (0, 1, 5):
            mixed = script(motions, first)
            self.assertEqual(mixed, script(motions, first))
            self.assertEqual(mixed, [alone[(first + n) % 3][n] for n in range(4)])

    def test_sample_video(self):
        project = self.captioned(*CaptionRenderTests.WORDS)
        for start, end, frames in ((0, 1, 30), (0.5, 2, 45), (2.5, 6, 15)):
            with self.subTest(start):
                file = tl.render_caption_sample(project, "shot-01", start, self.dir / "c.mp4", end)
                raw = ffmpeg_raw("-i", file, "-f", "rawvideo", "-pix_fmt", "gray", "-")
                image = tl.render_caption_sample(project, "shot-01", start, self.dir / "c.jpg")
                one = ffmpeg_raw("-i", image, "-f", "rawvideo", "-pix_fmt", "gray", "-")
                self.assertEqual(len(raw), frames * len(one))
                self.assertLess(sum(abs(a - b) for a, b in zip(raw, one)) / len(one), 2)
        before = (self.dir / "c.mp4").read_bytes()
        for start, end in ((1, 1), (1, 0.5), (0, 6.5), (0, float("nan")), (0, float("inf"))):
            with self.subTest(end=end), self.assertRaises(ValidationError):
                tl.render_caption_sample(project, "shot-01", start, self.dir / "c.mp4", end)
        self.assertEqual((self.dir / "c.mp4").read_bytes(), before)

    def test_commands(self):
        self.captioned(*CaptionRenderTests.WORDS)
        file = self.folder / cp.CAPTION_FILE

        def run(*args):
            return self.run_cli("caption", str(self.folder), *args)

        self.assertEqual(run("--siap-pakai", "redup-menyala", "--keluar", "naik")[0], 0)
        self.assertEqual(cp.load_style(self.folder).gerak, ca.Motion("ikut-kata", "redup", "naik"))
        code, output = run("--bergantian", "pop,naik,merapat", "geser,kilat,naik",
                           "--jeda", "120", "--garis", "40", "--warna-cahaya", "#00aaff")[:2]
        self.assertEqual(code, 0)
        self.assertIn("masuk geser, kata kilat, keluar naik", output)
        style = cp.load_style(self.folder)
        self.assertEqual((len(style.variasi), style.jeda, style.garis, style.warna_cahaya),
                         (2, 120, 40, "00AAFF"))
        before = file.read_bytes()
        for bad in (("--bergantian", "pop,naik"), ("--bergantian", "pop,x,naik"),
                    ("--bergantian", *["pop,naik,naik"] * 6), ("--jeda", "400"),
                    ("--warna-cahaya", "biru")):
            with self.subTest(bad):
                self.assertEqual(run(*bad)[0], 1)
                self.assertEqual(file.read_bytes(), before)
        run("--masuk", "putar", "--warna-cahaya", "otomatis")
        style = cp.load_style(self.folder)
        self.assertEqual((style.variasi, style.gerak.masuk, style.warna_cahaya),
                         ((), "putar", None))
        self.assertEqual(run("--bergantian", "tidak")[0], 0)


class CaptionWebTests(CaptionRenderCase):
    ask, state, post, finish = WebTests.ask, WebTests.state, WebTests.post, WebTests.finish
    edit = WebTests.edit

    def setUp(self):
        super().setUp()
        self.captioned(*CaptionRenderTests.WORDS)
        self.server = web.ReviewServer(self.folder)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.cookie = f"{self.server.cookie}={self.server.code}"

    def caption(self, action, expected=200, version=None, **data):
        return self.post("/api/caption", expected, version, aksi=action, data=data)

    def words(self, state=None):
        clips = (state or self.state())["caption"]["klip"]
        return [[word["teks"] for word in item["kata"]] for item in clips[0]["caption"]]

    def test_state(self):
        project = pj.open_project(self.folder)
        self.save(project, sb.add_shot(project.board, "V01", 0.95, 3))
        state = self.state()["caption"]
        self.assertEqual((state["belum"], state["kesalahan"], state["font"]),
                         (["V02"], None, "Inter Bold"))
        self.assertEqual([len(clip["caption"]) for clip in state["klip"]], [2, 0, 1])
        last = state["klip"][2]
        self.assertEqual(last["awal"], 5)
        # Nomor kata mengikuti video sumber, walaupun klipnya tidak mulai dari awal.
        self.assertEqual([(word["nomor"], word["teks"]) for word in last["caption"][0]["kata"]],
                         [(2, "dua"), (3, "tiga")])
        for item in state["klip"][0]["caption"]:
            self.assertTrue(item["kata"][-1]["mulai"] < item["lihat"] < item["selesai"])

    def test_word_edits_and_undo(self):
        speech_file = self.folder / sp.SPEECH_FILE
        first = speech_file.read_bytes()
        self.edit("setujui")
        state = self.caption("kata", sumber="V01", nomor=2, teks="dua puluh")
        self.assertEqual(self.words(state), [["satu", "dua"], ["puluh", "tiga"]])
        self.assertFalse(state["disetujui"])
        self.caption("kata", sumber="V01", nomor=1, tekan=True)
        self.caption("kata", sumber="V01", nomor=2, baru=True)
        self.caption("kata", sumber="V01", nomor=4, mulai=1.6, selesai=2)
        self.caption("kata", sumber="V01", nomor=3, teks="")
        words = sp.load_speech(self.folder).sumber["V01"].kata
        self.assertEqual([(w.teks, w.tekan, w.baru) for w in words],
                         [("satu", True, False), ("dua", False, True), ("tiga", False, False)])
        self.assertEqual((words[2].mulai, words[2].selesai), (1.6, 2))
        for _ in range(5):
            state = self.edit("urungkan")
        self.assertEqual(speech_file.read_bytes(), first)
        self.assertTrue(state["disetujui"])

    def test_style_and_undo(self):
        (self.folder / cp.CAPTION_FILE).unlink()
        self.caption("gaya", aktif=True, kata=1, warna_tekan="FF0000", tegak=60, huruf="kapital")
        style = cp.load_style(self.folder)
        self.assertEqual((style.aktif, style.kata, style.warna_tekan), (True, 1, "FF0000"))
        self.edit("pengaturan", fps=25)
        self.edit("urungkan")
        self.assertEqual(cp.load_style(self.folder), style)
        self.assertFalse(self.edit("urungkan")["bisa_urungkan"])
        self.assertFalse((self.folder / cp.CAPTION_FILE).exists())

    def test_bad_edits_change_nothing(self):
        files = [self.folder / name for name in (cp.CAPTION_FILE, sp.SPEECH_FILE, pj.PROJECT_FILE)]
        before = [file.read_bytes() for file in files]
        good = {"sumber": "V01", "nomor": 1}
        for action, data in (
            ("lain", {}), ("gaya", {"font": "/etc/passwd"}), ("gaya", {"kata": 9}),
            ("gaya", {"kata": "2"}), ("gaya", {"warna": "merah"}), ("gaya", {"warna": None}),
            ("gaya", {"tegak": None}), ("gaya", {"aktif": 1}), ("gaya", {"lain": 1}), ("kata", {}),
            ("kata", good), ("kata", {**good, "nomor": "1", "teks": "x"}),
            ("kata", {**good, "nomor": True, "teks": "x"}), ("kata", {**good, "nomor": 9, "teks": "x"}),
            ("kata", {**good, "sumber": [], "teks": "x"}), ("kata", {**good, "sumber": "V02", "teks": "x"}),
            ("kata", {**good, "sumber": "V09", "teks": "x"}), ("kata", {**good, "teks": None}),
            ("kata", {**good, "teks": "x" * 9999}), ("kata", {**good, "mulai": None}),
            ("kata", {**good, "selesai": 1.2}), ("kata", {**good, "tekan": "ya"}),
            ("kata", {"sumber": "V01", "nomor": 3, "selesai": 99}), ("kata", {**good, "yakin": 1}),
        ):
            with self.subTest(action, data=data):
                self.assertIn("kesalahan", self.caption(action, 400, **data))
        self.post("/api/caption", 400, aksi="gaya", data=[])
        self.assertEqual([file.read_bytes() for file in files], before)
        self.assertFalse(self.state()["bisa_urungkan"])
        self.assertEqual(self.ask("POST", "/api/caption", {}, Cookie=None)[0].status, 403)
        self.assertEqual(self.ask("POST", "/api/caption", {}, Origin="https://x.example")[0].status, 403)

    def test_changes_from_terminal_are_noticed(self):
        """Kata yang diubah lewat terminal tidak tertimpa halaman yang sudah lama."""
        old = self.caption("gaya", kata=1)["versi"]
        self.put(pj.open_project(self.folder), *CaptionRenderTests.WORDS[:2])
        self.caption("kata", 409, version=old, sumber="V01", nomor=1, teks="x")
        self.assertFalse(self.state()["bisa_urungkan"])
        self.assertEqual(self.words(), [["satu"], ["dua"]])

    def test_broken_files_do_not_close_the_page(self):
        (self.folder / cp.CAPTION_FILE).write_text("{")
        state = self.state()
        self.assertIn("rusak", state["caption"]["kesalahan"])
        self.assertEqual(len(state["shots"]), 2)
        self.caption("gaya", 400, kata=1)
        self.assertEqual((self.folder / cp.CAPTION_FILE).read_text(), "{")
        cp.save_style(self.folder, cp.CaptionStyle(aktif=True))
        self.assertIn("日", self.caption("kata", sumber="V01", nomor=1, teks="日本")
                      ["caption"]["kesalahan"])

    def test_image(self):
        shown = self.ask("GET", "/caption.jpg?klip=shot-01&waktu=0.8")
        self.assertEqual((shown[0].status, shown[1][:2]), (200, b"\xff\xd8"))
        self.assertNotEqual(self.ask("GET", "/caption.jpg?klip=shot-01&waktu=0.2")[1], shown[1])
        for query in ("klip=shot-01", "klip=shot-01&waktu=nan", "klip=x&waktu=0", "waktu=0",
                      "klip=shot-01&waktu=99"):
            with self.subTest(query):
                self.assertEqual(self.ask("GET", f"/caption.jpg?{query}")[0].status, 404)
        self.assertEqual(self.ask("GET", "/caption.jpg?klip=shot-01&waktu=0", Cookie=None)[0].status, 403)

    def test_motions_and_undo(self):
        state = self.state()["caption"]
        self.assertEqual(state["siap_pakai"], list(cp.PRESETS))
        self.assertEqual(state["pilihan_gerak"]["keluar"], list(ca.EXITS))
        first = (self.folder / cp.CAPTION_FILE).read_bytes()
        motion = {"masuk": "pop", "kata": "kilat", "keluar": "naik"}
        self.caption("gaya", siap_pakai="diam")
        style = self.caption("gaya", gerak=motion, variasi=[motion, motion])["caption"]["gaya"]
        self.assertEqual((style["gerak"], style["variasi"]), (motion, [motion, motion]))
        self.edit("urungkan")
        self.edit("urungkan")
        self.assertEqual((self.folder / cp.CAPTION_FILE).read_bytes(), first)
        for bad in ({"gerak": {"masuk": "pop"}}, {"variasi": [motion] * 6}, {"siap_pakai": "x"}):
            self.caption("gaya", 400, **bad)
        self.assertEqual((self.folder / cp.CAPTION_FILE).read_bytes(), first)

    def test_moving_sample(self):
        path = "/caption.mp4?klip=shot-01&mulai=0&selesai=1"
        with mock.patch.object(tl, "render_caption_sample", wraps=tl.render_caption_sample) as made:
            response, body = self.ask("GET", path)
            self.assertEqual((response.status, response.headers["Content-Type"]),
                             (200, "video/mp4"))
            self.assertEqual(self.ask("GET", path, Range="bytes=0-9")[1], body[:10])
            self.assertEqual(made.call_count, 1)  # disimpan, bukan dibuat ulang
            self.caption("gaya", siap_pakai="diam")
            self.assertNotEqual(self.ask("GET", path)[1], body)
            self.assertEqual(made.call_count, 2)
        for bad in ("", "?klip=shot-01", "?klip=x&mulai=0&selesai=1",
                    "?klip=shot-01&mulai=0&selesai=nan", "?klip=shot-01&mulai=0&selesai=60"):
            with self.subTest(bad):
                self.assertEqual(self.ask("GET", "/caption.mp4" + bad)[0].status, 404)
        self.cookie = ""
        self.assertEqual(self.ask("GET", path)[0].status, 403)

    def test_preview_knows_about_captions(self):
        self.assertTrue(self.finish("preview")["pratinjau"]["cocok"])
        self.assertFalse(self.caption("gaya", tegak=70)["pratinjau"]["cocok"])
        self.assertTrue(self.edit("urungkan")["pratinjau"]["cocok"])

    def test_transcribe(self):
        studio_file = self.dir / "studio_tiruan.py"
        studio_file.write_text(
            f"import sys, pathlib\nsys.path.insert(0, {str(ROOT)!r})\nimport studio\n"
            "from director import speech\n"
            f"speech.MODEL_FOLDER = pathlib.Path({str(self.tools)!r})\n"
            f"speech.find_program = lambda: {str(self.program)!r}\n"
            "sys.exit(studio.main(sys.argv[1:]))\n", "utf-8")
        for language in (None, "--ulang", "ID", 1):
            self.post("/api/mulai", 400, jenis="transcribe", bahasa=language)
        with mock.patch.object(web, "_STUDIO", studio_file):
            state = self.finish("transcribe", bahasa="id")
        self.assertEqual(state["pekerjaan"]["status"], "selesai", state["pekerjaan"])
        self.assertEqual(state["caption"]["belum"], [])
        self.assertEqual(self.words(state), [["satu", "dua"], ["tiga"]])  # yang lama tetap
        self.assertFalse(state["bisa_urungkan"])  # mengurungkan akan membuang transkripsi

    def test_words_are_locked_while_transcribing(self):
        self.caption("gaya", kata=1)
        self.server.review._job = mock.Mock(kind="transcribe", is_running=True, stop=lambda: None,
                                            to_dict=lambda: None)
        self.caption("kata", 409, sumber="V01", nomor=1, teks="x")
        self.edit("urungkan", 409)
        self.caption("gaya", kata=2)


# Agar tes milik test_director tidak dijalankan dua kali.
del CommandLineTests, DirectorTestCase, RenderTestCase, WebTests

if __name__ == "__main__":
    unittest.main()
