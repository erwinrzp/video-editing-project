"""Editor proyek lewat terminal: susun klip, lihat pratinjau, setujui, render."""

from __future__ import annotations

import argparse
import signal
import sys
from collections.abc import Sequence
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path

from director import __version__, analysis, caption_ass, captions, frames, speech, story, timeline
from director import project as pj
from director import storyboard as sb
from director.ai import base, manual
from editor import ffmpeg
from editor.color import PRESETS
from editor.errors import EditorError, ValidationError
from editor.validation import check_input_file, parse_time
from main import Stopped, handle_stop_signals

NONE = "tidak"  # nilai untuk mematikan musik, LUT, subtitle, atau normalisasi


def report(message: str) -> None:
    print(message, flush=True)


def run_new(args: argparse.Namespace) -> None:
    name = args.nama or Path(args.proyek).expanduser().resolve().name
    project, warnings = pj.create_project(args.proyek, name, args.video)
    for warning in warnings:
        print(f"Peringatan: {warning}", file=sys.stderr)
    show(project)


def run_show(args: argparse.Namespace) -> None:
    show(pj.open_project(args.proyek))


def run_add(args: argparse.Namespace) -> None:
    project = pj.open_project(args.proyek)
    start = parse_time(args.mulai)
    end = None if args.selesai is None else parse_time(args.selesai)
    if args.video in project.board.sumber:
        board = sb.add_shot(project.board, args.video, start, end, args.urutan)
    else:
        board = pj.add_video(project, args.video, start, end, args.urutan)
    show(pj.save_project(project, board))


def run_remove(args: argparse.Namespace) -> None:
    project = pj.open_project(args.proyek)
    show(pj.save_project(project, sb.remove_shot(project.board, args.klip)))


def run_move(args: argparse.Namespace) -> None:
    project = pj.open_project(args.proyek)
    show(pj.save_project(project, sb.move_shot(project.board, args.klip, args.urutan)))


def run_trim(args: argparse.Namespace) -> None:
    changes = {
        name: parse_time(value)
        for name, value in (("mulai", args.mulai), ("selesai", args.selesai))
        if value is not None
    }
    if not changes:
        raise ValidationError("Isi --mulai, --selesai, atau keduanya.")
    project = pj.open_project(args.proyek)
    show(pj.save_project(project, sb.change_shot(project.board, args.klip, **changes)))


def run_set(args: argparse.Namespace) -> None:
    project = pj.open_project(args.proyek)
    board = project.board
    shot_changes = {
        name: value
        for name, value in (
            ("volume_db", args.volume), ("catatan", args.catatan),
            ("bisu", None if args.bisu is None else args.bisu == "ya"),
        )
        if value is not None
    }
    if bool(shot_changes) != (args.klip is not None):
        raise ValidationError("--klip dipakai bersama --volume, --bisu, atau --catatan.")
    if shot_changes:
        board = sb.change_shot(board, args.klip, **shot_changes)
    changes = _settings_changes(project, args)
    if not changes and not shot_changes:
        raise ValidationError("Tidak ada pengaturan yang diubah. Lihat: studio.py set --help")
    show(pj.save_project(project, sb.change_settings(board, **changes)))


def _settings_changes(project: pj.Project, args: argparse.Namespace) -> dict[str, object]:
    settings = project.board.pengaturan
    changes: dict[str, object] = {
        name: getattr(args, name)
        for name in ("fps", "bingkai", "fade_awal", "fade_akhir")
        if getattr(args, name) is not None
    }
    if args.ukuran is not None:
        width, _, height = args.ukuran.lower().partition("x")
        if not (width.isdecimal() and height.isdecimal()):
            raise ValidationError(f"Ukuran tidak valid: {args.ukuran} (contoh: 1080x1920)")
        changes.update(lebar=int(width), tinggi=int(height))
    if args.lufs is not None:
        try:
            changes["target_lufs"] = None if args.lufs == NONE else float(args.lufs)
        except ValueError:
            raise ValidationError(f"Target LUFS harus angka atau '{NONE}'.") from None
    if args.subtitle is not None:
        changes["subtitle"] = _file(project, args.subtitle, pj.SUBTITLE_EXTENSIONS)
    color, music = settings.warna, settings.musik
    if args.warna is not None:
        color = replace(color, preset=args.warna)
    if args.lut is not None:
        color = replace(color, lut=_file(project, args.lut, pj.LUT_EXTENSIONS))
    if args.musik is not None:
        music = replace(music, file=_file(project, args.musik))
        if music.file is not None:
            ffmpeg.probe_audio(project.path_of(music.file))
    if args.volume_musik is not None:
        music = replace(music, volume=args.volume_musik)
    if (args.warna, args.lut) != (None, None):
        changes["warna"] = color
    if (args.musik, args.volume_musik) != (None, None):
        changes["musik"] = music
    return changes


def _file(project: pj.Project, value: str, extensions: Sequence[str] | None = None) -> str | None:
    if value == NONE:
        return None
    return pj.to_location(project.folder, check_input_file(value, extensions))


def analyze(project: pj.Project) -> dict[str, analysis.Analysis]:
    results, warnings = analysis.analyze_project(project, report)
    for warning in warnings:
        print(f"Peringatan: {warning}", file=sys.stderr)
    return results


def run_analyze(args: argparse.Namespace) -> None:
    results = analyze(pj.open_project(args.proyek))
    for source_id, result in results.items():
        note = (
            " (video panjang: dibagi rata, pergantian adegan tidak dideteksi)"
            if result.cepat else ""
        )
        print(f"\n{source_id}{note}")
        for index, scene in enumerate(result.adegan):
            print(f"  {analysis.scene_label(source_id, index):8s} {scene.mulai:8.2f} - "
                  f"{scene.selesai:.2f} dtk  nilai {scene.nilai:3d}  "
                  f"{'bersuara' if scene.bersuara else 'hening'}")
        for start, end in result.cacat:
            print(f"  Hitam atau beku: {start:.2f} - {end:.2f} dtk")


def run_auto(args: argparse.Namespace) -> None:
    project = pj.open_project(args.proyek)
    target = None if args.durasi is None else parse_time(args.durasi)
    board, notes = analysis.arrange(project.board, analyze(project), target, args.per_klip)
    project = pj.save_project(project, board)
    for note in notes:
        print(f"Catatan: {note}", file=sys.stderr)
    show(project)
    print(f"\nSusunan sebelumnya disimpan di {pj.BACKUP_FILE}.")


def run_sheet(args: argparse.Namespace) -> None:
    project = pj.open_project(args.proyek)
    for sheet in frames.make_sheets(project, analyze(project)):
        print(f"Selesai: {sheet}")


def run_note(args: argparse.Namespace) -> None:
    project = pj.open_project(args.proyek)
    if args.teks is None and args.ucapan is None:
        raise ValidationError("Isi teks catatan, --ucapan, atau keduanya.")
    speech = args.ucapan
    if speech is not None:
        speech = "" if speech == NONE else story.read_speech_file(speech)
    state = story.set_note(
        project.board, story.load_story(project.folder), args.sumber, args.teks, speech
    )
    story.save_story(project.folder, state)
    note = state.catatan[args.sumber]
    print(f"{args.sumber}: catatan \"{note.teks}\", {len(note.ucapan)} baris ucapan")


def run_ask(args: argparse.Namespace) -> None:
    project = pj.open_project(args.proyek)
    before = story.load_story(project.folder)
    state, request = story.ask_analysis(project, before, analyze(project), args.coret)
    _finish_request(project, state, request)


def run_style(args: argparse.Namespace) -> None:
    project = pj.open_project(args.proyek)
    state = story.load_story(project.folder)
    if state.temuan is None:
        raise ValidationError("Masukkan jawaban permintaan 1 dulu dengan perintah answer.")
    length = None if args.durasi is None else parse_time(args.durasi)
    choice = story.pick_style(
        state.temuan, args.gaya, args.jenis, length, args.arahan, args.boleh_ulang
    )
    results = analysis.load_results(project)
    _finish_request(project, *story.ask_storyboard(project, state, results, choice))


def _finish_request(project: pj.Project, state: story.Story, request: base.Request) -> None:
    file = manual.write_request(project.folder, request)
    story.save_story(project.folder, state)
    print(f"\nPermintaan {request.langkah} siap. Tidak ada yang dikirim oleh aplikasi ini.")
    print(f"  Teks  : {file}")
    for sheet in request.gambar:
        print(f"  Gambar: {sheet}")
    print("Periksa isinya, lalu kirim sendiri ke aplikasi chat AI. Simpan jawabannya ke file "
          "teks dan jalankan perintah answer.")


def run_answer(args: argparse.Namespace) -> None:
    project = pj.open_project(args.proyek)
    if args.file == "-":
        report("Tempel jawaban AI, lalu tekan Ctrl+D (Windows: Ctrl+Z lalu Enter).")
    state = story.load_story(project.folder)
    try:
        state, board, notes = story.take_answer(
            project, state, analysis.load_results(project), manual.read_answer_file(args.file)
        )
    except base.AnswerError as error:
        print(f"Kirim pesan ini ke AI:\n\n{error.perbaikan}\n")
        raise
    if board is None:
        story.save_story(project.folder, state)
        _show_findings(state.temuan)
    else:
        show(pj.save_project(project, board))
        print(f"\nSusunan sebelumnya disimpan di {pj.BACKUP_FILE}.")
    for note in notes:
        print(f"Catatan: {note}", file=sys.stderr)


def _show_findings(found: story.Findings) -> None:
    for label, scene in found.adegan.items():
        print(f"  {label:8s} {scene['isi']}")
    print(f"\nJenis: {found.jenis} (keyakinan {found.keyakinan}). {found.alasan_jenis}")
    for number, style in enumerate(found.gaya, start=1):
        print(f"Gaya {number}: {style.nama}, {style.tempo:g} dtk per klip, warna {style.warna}, "
              f"total {style.durasi:g} dtk, musik {style.musik or 'bebas'}")
    for item in found.kurang:
        print(f"Kurang: {item}")
    print("\nPilih dengan perintah style, misalnya: style <proyek> --gaya 1 --durasi 30")


def run_transcribe(args: argparse.Namespace) -> None:
    project = pj.open_project(args.proyek)
    book, warnings = speech.transcribe_project(
        project, args.sumber, args.model, args.bahasa, args.ulang, report
    )
    for warning in warnings:
        print(f"Peringatan: {warning}", file=sys.stderr)
    for source_id in args.sumber or project.board.sumber:
        found = book.sumber.get(source_id)
        if found is not None and found.kata:
            print(f"\n{source_id}: {' '.join(word.teks for word in found.kata)}")
    print("\nPeriksa tiap kata dengan perintah words, lalu perbaiki dengan perintah word.")


def run_words(args: argparse.Namespace) -> None:
    project = pj.open_project(args.proyek)
    show_words(speech.words_of(project, speech.load_speech(project.folder), args.sumber))


def run_word(args: argparse.Namespace) -> None:
    project = pj.open_project(args.proyek)
    book = speech.load_speech(project.folder)
    start, end = (None if value is None else parse_time(value)
                  for value in (args.mulai, args.selesai))
    changed = speech.edit_words(
        speech.words_of(project, book, args.sumber), args.nomor, args.sampai, args.teks,
        start, end, project.board.sumber[args.sumber].durasi,
        *(None if value is None else value == "ya" for value in (args.tekan, args.baru)),
    )
    speech.save_speech(
        project.folder, replace(book, sumber={**book.sumber, args.sumber: changed})
    )
    show_words(changed)


def show_words(found: speech.Speech) -> None:
    for number, word in enumerate(found.kata, start=1):
        mark = "  * ditekankan" if word.tekan else ""
        mark += "  | awal kalimat" if word.baru else ""
        mark += "  ? periksa" if word.yakin < speech.DOUBTFUL else ""
        print(f"  {number:3d}  {word.mulai:8.2f} - {word.selesai:.2f}  {word.teks}{mark}")
    if not found.kata:
        print("  (tidak ada ucapan)")


def run_caption(args: argparse.Namespace) -> None:
    project = pj.open_project(args.proyek)
    style = captions.load_style(project.folder)
    changes: dict[str, object] = {
        name: getattr(args, name)
        for name in ("siap_pakai", "kata", "ukuran", "mendatar", "tegak", "cahaya", "latar",
                     "huruf", "garis", "jeda")
        if getattr(args, name) is not None
    }
    motion = {name: value for name, value in (
        ("masuk", args.masuk), ("kata", args.animasi_kata), ("keluar", args.keluar),
    ) if value is not None}
    if motion:
        # Gaya siap pakai diterapkan lebih dulu, lalu animasinya diubah sebagian.
        current = captions.change_style(style, {"siap_pakai": args.siap_pakai}).gerak
        changes["gerak"] = {**asdict(current), **motion}
        changes["variasi"] = []  # satu animasi menggantikan yang bergantian
    if args.bergantian is not None:
        changes["variasi"] = [] if args.bergantian == ["tidak"] else [
            _variant(value) for value in args.bergantian
        ]
    if args.warna_cahaya is not None:
        changes["warna_cahaya"] = (
            None if args.warna_cahaya == "otomatis"
            else args.warna_cahaya.removeprefix("#").upper()
        )
    for name in ("aktif", "tanda_baca"):
        if getattr(args, name) is not None:
            changes[name] = getattr(args, name) == "ya"
    for name in ("warna", "warna_tekan"):
        if getattr(args, name) is not None:
            changes[name] = getattr(args, name).removeprefix("#").upper()
    if args.font is not None:
        font = None if args.font == "bawaan" else args.font
        changes["font"] = font and _file(project, font, captions.FONT_EXTENSIONS)
    if changes:
        style = captions.change_style(style, changes)
        caption_ass.read_font(captions.font_file(project, style))
        captions.save_style(project.folder, style)
    show_captions(project, style)


def _variant(value: str) -> dict[str, str]:
    parts = value.split(",")
    if len(parts) != 3:
        raise ValidationError(f"Variasi tidak terbaca: {value} (contoh: pop,naik,merapat)")
    return dict(zip(("masuk", "kata", "keluar"), parts))


def show_captions(project: pj.Project, style: captions.CaptionStyle) -> None:
    settings = project.board.pengaturan
    print(f"Caption : {'aktif' if style.aktif else 'mati (nyalakan dengan --aktif ya)'}")
    print(f"Tulisan : {style.kata} kata, ukuran {style.ukuran:g}%, huruf {style.huruf}, "
          f"tanda baca {'ya' if style.tanda_baca else 'tidak'}, font {style.font or 'Inter Bold'}")
    print(f"Posisi  : mendatar {style.mendatar:g}%, tegak {style.tegak:g}%")
    print(f"Warna   : {style.warna}, penekanan {style.warna_tekan}, cahaya {style.cahaya:g}, "
          f"latar {style.latar:g}")
    print(f"Tepi    : garis {style.garis:g}, warna cahaya {style.warna_cahaya or 'otomatis'}, "
          f"jeda {style.jeda} ms")
    for number, motion in enumerate(style.variasi or (style.gerak,), start=1):
        name = f"Gerak {number} " if style.variasi else "Gerak   "
        print(f"{name}: masuk {motion.masuk}, kata {motion.kata}, keluar {motion.keluar}")
    known = speech.load_speech(project.folder).sumber
    offset = 0
    for shot, frames_, found in zip(project.board.shots, project.board.frame_counts(),
                                    captions.shot_captions(project, style)):
        begin = float(offset / settings.frame_rate)
        offset += frames_
        note = ("" if found else " bisu" if shot.bisu
                else " belum ditranskripsi" if shot.sumber not in known else " tidak ada ucapan")
        print(f"\n{shot.id} ({shot.sumber}){note}")
        for caption in found:
            text = " ".join(f"*{word.teks}*" if word.tekan else word.teks for word in caption.kata)
            print(f"  {begin + caption.mulai:8.2f} - {begin + caption.selesai:.2f}  {text}")


def run_relink(args: argparse.Namespace) -> None:
    project = pj.open_project(args.proyek)
    board = pj.relink(project, args.sumber, args.video, args.isi_berubah)
    show(pj.save_project(project, board))


def run_check(args: argparse.Namespace) -> None:
    timeline.check_project(pj.open_project(args.proyek))
    print("Proyek siap dirender.")


def run_preview(args: argparse.Namespace) -> Path:
    return timeline.render_preview(pj.open_project(args.proyek), report)


def run_approve(args: argparse.Namespace) -> None:
    project = pj.open_project(args.proyek)
    timeline.check_project(project)
    time = datetime.now().astimezone().isoformat(timespec="seconds")
    show(pj.save_project(project, sb.approve(project.board, pj.asset_prints(project), time)))


def run_render(args: argparse.Namespace) -> Path:
    project = pj.open_project(args.proyek)
    output = args.output or project.folder / "hasil.mp4"
    return timeline.render_final(project, output, args.overwrite, report)


def run_web(args: argparse.Namespace) -> None:
    # Dimuat di sini, agar perintah lain sama sekali tidak memuat modul jaringan.
    import webbrowser

    from director import web

    try:
        server = web.ReviewServer(Path(args.proyek), args.port)
    except (OSError, OverflowError) as error:
        raise EditorError(f"Halaman tidak bisa dibuka di port {args.port}: {error}") from error
    with server:
        report(f"Halaman review: {server.url}")
        report("Hanya bisa dibuka dari komputer ini. Tekan Ctrl+C untuk menutup.")
        if not args.tanpa_browser:
            webbrowser.open(server.url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            report("Halaman ditutup.")


def run_clean(args: argparse.Namespace) -> None:
    freed = timeline.clean_cache(pj.open_project(args.proyek))
    print(f"Cache dibersihkan: {freed / 1e6:.1f} MB")


def show(project: pj.Project) -> None:
    """Tampilkan seluruh isi storyboard."""
    board, settings = project.board, project.board.pengaturan
    status = pj.source_status(project)
    print(f"Proyek     : {board.nama} ({project.folder})")
    print(f"Video      : {settings.lebar}x{settings.tinggi}, {settings.fps:g} fps, "
          f"bingkai {settings.bingkai}")
    print(f"Warna      : {settings.warna.preset}, LUT {settings.warna.lut or 'tidak ada'}")
    music = settings.musik
    print(f"Musik      : {f'{music.file} (volume {music.volume:g})' if music.file else 'tidak ada'}")
    print(f"Subtitle   : {settings.subtitle or 'tidak ada'}")
    loudness = "tidak" if settings.target_lufs is None else f"{settings.target_lufs:g} LUFS"
    print(f"Normalisasi: {loudness}")
    print(f"Fade       : awal {settings.fade_awal:g} dtk, akhir {settings.fade_akhir:g} dtk")
    print(f"Persetujuan: {_approval_text(project, status)}")
    print("\nSumber:")
    for source_id, source in board.sumber.items():
        note = "" if status[source_id] == pj.OK else f"  [{status[source_id].upper()}]"
        print(f"  {source_id}  {source.durasi:8.3f} dtk  {source.lokasi}{note}")
    print("\nUrutan klip:")
    for number, shot in enumerate(board.shots, start=1):
        extra = ["bisu"] if shot.bisu else []
        extra += [f"{shot.volume_db:+g} dB"] if shot.volume_db else []
        extra += [shot.catatan] if shot.catatan else []
        print(f"  {number:2d}. {shot.id}  {shot.sumber}  {shot.mulai:g} - {shot.selesai:g} dtk "
              f"({shot.durasi:.3f} dtk)  {', '.join(extra)}".rstrip())
    if not board.shots:
        print("  (kosong)")
    # float(): format pecahan seperti ini baru didukung Python 3.12.
    print(f"\nDurasi total: {float(sum(board.frame_counts()) / settings.frame_rate):.3f} dtk"
          if board.shots else "\nDurasi total: 0 dtk")


def _approval_text(project: pj.Project, status: dict[str, str]) -> str:
    approval = project.board.persetujuan
    if approval is None:
        return "belum disetujui"
    used = {shot.sumber for shot in project.board.shots}
    try:
        is_valid = sb.is_approved(project.board, pj.asset_prints(project)) and all(
            status[source_id] == pj.OK for source_id in used
        )
    except EditorError:  # file musik, LUT, atau subtitle hilang
        is_valid = False
    return f"disetujui {approval.waktu}" if is_valid else "tidak berlaku lagi, setujui ulang"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Editor proyek video, berjalan sepenuhnya lokal")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True, metavar="perintah")

    def add(name: str, description: str, run) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=description, description=description)
        command.add_argument("proyek", help="folder proyek")
        command.set_defaults(run=run)
        return command

    new = add("new", "buat proyek dari folder atau daftar video", run_new)
    new.add_argument("video", nargs="+", help="file video atau folder")
    new.add_argument("--nama", help="nama proyek (default: nama folder)")

    add("show", "tampilkan isi storyboard", run_show)

    extra = add("add", "tambahkan klip", run_add)
    extra.add_argument("video", help="file video, atau ID sumber seperti V01")
    extra.add_argument("--mulai", default="0", help="titik awal, misalnya 1.5 atau 00:01:30")
    extra.add_argument("--selesai", help="titik akhir (default: akhir video)")
    extra.add_argument("--urutan", type=int, help="posisi mulai dari 1 (default: terakhir)")

    remove = add("remove", "buang klip dari susunan", run_remove)
    remove.add_argument("klip", help="ID klip seperti shot-01")

    move = add("move", "pindahkan klip", run_move)
    move.add_argument("klip")
    move.add_argument("urutan", type=int, help="posisi baru, mulai dari 1")

    trim = add("trim", "ubah titik potong klip", run_trim)
    trim.add_argument("klip")
    trim.add_argument("--mulai", help="titik awal di video sumber")
    trim.add_argument("--selesai", help="titik akhir di video sumber")

    change = add("set", "ubah pengaturan video atau satu klip", run_set)
    change.add_argument("--ukuran", help="misalnya 1080x1920")
    change.add_argument("--fps", type=float)
    change.add_argument("--bingkai", choices=sb.FRAME_MODES)
    change.add_argument("--warna", choices=PRESETS)
    change.add_argument("--lut", help=f"file .cube, atau '{NONE}'")
    change.add_argument("--musik", help=f"file musik, atau '{NONE}'")
    change.add_argument("--volume-musik", type=float, help="0 sampai 2")
    change.add_argument("--subtitle", help=f"file .srt, .vtt, .ass, .ssa, atau '{NONE}'")
    change.add_argument("--lufs", help=f"target kenyaringan seperti -14, atau '{NONE}'")
    change.add_argument("--fade-awal", type=float, help="detik")
    change.add_argument("--fade-akhir", type=float, help="detik")
    change.add_argument("--klip", help="ID klip untuk tiga pengaturan berikut")
    change.add_argument("--volume", type=float, help="volume klip dalam dB, misalnya -5")
    change.add_argument("--bisu", choices=("ya", "tidak"))
    change.add_argument("--catatan")

    add("analyze", "nilai adegan, ketajaman, cahaya, dan suara tiap video", run_analyze)

    auto = add("auto", "susun ulang klip otomatis dari hasil analisis, tanpa AI", run_auto)
    auto.add_argument("--durasi", help="target durasi, misalnya 30 atau 01:00 "
                                       "(default: pakai semua adegan yang layak)")
    auto.add_argument("--per-klip", type=float, default=3.0,
                      help="perkiraan detik per klip bila memakai --durasi (default: 3)")

    add("sheet", "buat lembar kontak berisi gambar tiap adegan", run_sheet)

    listen = add("transcribe", "ubah ucapan menjadi kata berwaktu, secara lokal", run_transcribe)
    listen.add_argument("sumber", nargs="*", help="ID video seperti V01 (default: semua)")
    listen.add_argument("--ulang", action="store_true",
                        help="transkripsi lagi; koreksi kata pada video itu diganti")
    listen.add_argument("--bahasa", default="id", help="kode bahasa (default: id)")
    listen.add_argument("--model", help=f"file model (default: models/{speech.MODEL_FILE})")
    words = add("words", "tampilkan kata dan waktunya di satu video", run_words)
    words.add_argument("sumber", help="ID video seperti V01")
    word = add("word", "perbaiki, pecah, gabung, atau hapus kata", run_word)
    word.add_argument("sumber", help="ID video seperti V01")
    word.add_argument("nomor", type=int, help="nomor kata dari perintah words")
    word.add_argument("--sampai", type=int, help="nomor kata terakhir yang ikut diganti")
    word.add_argument("--teks", help="teks pengganti; teks kosong menghapus")
    word.add_argument("--mulai", help="waktu mulai di video sumber")
    word.add_argument("--selesai", help="waktu selesai di video sumber")
    word.add_argument("--tekan", choices=("ya", "tidak"), help="tekankan kata ini di caption")
    word.add_argument("--baru", choices=("ya", "tidak"),
                      help="mulai caption baru di kata ini (default: awal kalimat)")
    text = add("caption", "tampilkan atau ubah caption beranimasi", run_caption)
    text.add_argument("--aktif", choices=("ya", "tidak"))
    text.add_argument("--siap-pakai", choices=tuple(captions.PRESETS),
                      help="terapkan satu gaya siap pakai")
    text.add_argument("--masuk", choices=caption_ass.ENTRANCES, help="animasi masuk caption")
    text.add_argument("--animasi-kata", choices=caption_ass.WORD_MOTIONS,
                      help="animasi tiap kata; 'tanpa' menampilkan seluruh caption sekaligus")
    text.add_argument("--keluar", choices=caption_ass.EXITS, help="animasi keluar caption")
    text.add_argument("--bergantian", nargs="+", metavar="MASUK,KATA,KELUAR",
                      help="sampai 5 variasi yang dipakai bergantian, atau 'tidak'")
    text.add_argument("--jeda", type=int, help="jeda antar-caption, 0 sampai 300 milidetik")
    text.add_argument("--garis", type=float, help="tebal garis tepi hitam, 0 sampai 100")
    text.add_argument("--warna-cahaya", help="warna cahaya, atau 'otomatis'")
    text.add_argument("--kata", type=int, help="kata per caption, 1 sampai 6")
    text.add_argument("--ukuran", type=float, help="persen tinggi video, 2 sampai 12")
    text.add_argument("--mendatar", type=float, help="titik tengah tulisan, persen lebar video")
    text.add_argument("--tegak", type=float, help="titik tengah tulisan, persen tinggi video")
    text.add_argument("--warna", help="warna kata, misalnya FFFFFF")
    text.add_argument("--warna-tekan", help="warna kata yang ditekankan, misalnya FFA767")
    text.add_argument("--cahaya", type=float, help="cahaya di sekeliling huruf, 0 sampai 100")
    text.add_argument("--latar", type=float, help="penggelap di belakang tulisan, 0 sampai 100")
    text.add_argument("--huruf", choices=captions.LETTERS)
    text.add_argument("--tanda-baca", choices=("ya", "tidak"))
    text.add_argument("--font", help="file .ttf atau .otf, atau 'bawaan' untuk Inter Bold")
    link = add("relink", "tunjuk lokasi baru video yang dipindah", run_relink)
    link.add_argument("sumber", help="ID sumber seperti V01")
    link.add_argument("video", help="lokasi baru")
    link.add_argument("--isi-berubah", action="store_true",
                      help="terima video dengan isi berbeda; persetujuan dibatalkan")

    add("check", "periksa proyek tanpa merender", run_check)
    add("preview", "buat video pratinjau 540p", run_preview)
    add("approve", "setujui storyboard saat ini", run_approve)

    note = add("note", "beri keterangan video untuk AI", run_note)
    note.add_argument("sumber", help="ID video seperti V01")
    note.add_argument("teks", nargs="?", help="keterangan singkat; teks kosong menghapusnya")
    note.add_argument("--ucapan", help=f"file .srt atau .vtt berisi ucapan, atau '{NONE}'")

    ask = add("ask", "buat permintaan 1 untuk disalin ke aplikasi chat AI", run_ask)
    ask.add_argument("--coret", nargs="*", metavar="ADEGAN",
                     help="adegan yang tidak boleh dikirim, misalnya V01-S2; kosong: hapus coretan")

    answer = add("answer", "masukkan jawaban AI", run_answer)
    answer.add_argument("file", help="file teks berisi jawaban, atau - untuk menempel")

    style = add("style", "pilih jenis dan gaya, lalu buat permintaan 2", run_style)
    style.add_argument("--gaya", type=int, default=1, help="nomor gaya (default: 1)")
    style.add_argument("--jenis", help="default: saran AI")
    style.add_argument("--durasi", help="target detik (default: sesuai gaya)")
    style.add_argument("--arahan", default="", help="arahan sendiri untuk AI")
    style.add_argument("--boleh-ulang", action="store_true", help="adegan boleh dipakai berulang")

    page = add("web", "buka halaman review di browser komputer ini", run_web)
    page.add_argument("--port", type=int, default=0, help="default: port kosong mana saja")
    page.add_argument("--tanpa-browser", action="store_true", help="hanya tampilkan alamatnya")

    render = add("render", "buat hasil akhir dari storyboard yang disetujui", run_render)
    render.add_argument("-o", "--output", help="file hasil (default: hasil.mp4 di folder proyek)")
    render.add_argument("--overwrite", action="store_true", help="timpa file hasil")

    add("clean", "hapus file cache proyek", run_clean)
    return parser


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
    if hasattr(signal, "SIGBREAK"):  # Windows: cara halaman review menghentikan pekerjaan
        signal.signal(signal.SIGBREAK, signal.default_int_handler)
    sys.exit(main())
