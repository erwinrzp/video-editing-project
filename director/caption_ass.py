"""Menulis animasi caption sebagai file ASS, yang ditanamkan FFmpeg ke gambar.

Setiap kata digambar sebagai satu baris utuh dengan kata lain dibuat transparan.
Jadi tempat tiap kata sudah tetap sejak awal, dan kata lama tidak bergeser saat
kata berikutnya muncul.
"""

from __future__ import annotations

import re
import struct
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from editor.errors import ValidationError

# Semua ukuran di bawah ini untuk gambar setinggi 1920. libass menyesuaikannya ke
# ukuran video, jadi pratinjau dan hasil akhir memakai tulisan yang sama.
HEIGHT = 1920
_SIZE = 124  # tinggi baris yang dipakai saat mengukur nilai cahaya dan gerakan
_WIDEST = 0.86  # bagian lebar layar yang boleh dipakai tulisan
_RISE = 19
_RISE_MS = 45
_SQUEEZE_MS = 190
_SQUEEZE_CURVE = 2.3  # makin besar, makin mendadak di akhir
_SHADE_FADE_MS = 150
_SHADE_GAP = 0.6  # detik; latar tidak berkedip di antara caption yang berdekatan
_LEAVE_MS = 150  # animasi keluar selain "merapat"
_TYPE_MS = 45  # per huruf, dipercepat bila katanya lebih singkat

# Lama tiap animasi masuk, dalam milidetik. Tanpa animasi masuk ("ikut-kata"), caption
# langsung memakai animasi katanya.
_ENTER_MS = {"ikut-kata": 0, "pudar": 200, "pop": 170, "pantul": 420, "membesar": 220,
             "geser": 200, "putar": 240, "ketik": 0}
ENTRANCES = tuple(_ENTER_MS)
WORD_MOTIONS = ("naik", "tanpa", "pudar", "membesar", "redup", "kilat")
EXITS = ("merapat", "tanpa", "pudar", "naik", "mengecil")


@dataclass(frozen=True)
class Font:
    """Yang perlu diketahui dari file font: nama, ketebalan, dan lebar huruf."""

    nama: str
    tebal: int
    lebar: dict[int, float]  # per kode huruf, relatif terhadap ukuran huruf
    baris: float  # tinggi baris dibagi ukuran huruf; libass memakai tinggi baris

    def width(self, text: str) -> float:
        return sum(self.lebar.get(ord(char), 0.8) for char in text)

    def missing(self, text: str) -> str:
        """Huruf yang tidak ada di font ini."""
        return "".join(sorted({c for c in text if not c.isspace() and ord(c) not in self.lebar}))


@dataclass(frozen=True)
class Piece:
    """Satu kata di dalam caption. Waktu dalam detik dari awal klip."""

    teks: str
    mulai: float
    tekan: bool
    nomor: int = 0  # nomor kata di video sumber, untuk halaman review


@dataclass(frozen=True)
class Caption:
    kata: tuple[Piece, ...]
    selesai: float

    @property
    def mulai(self) -> float:
        return self.kata[0].mulai

    @property
    def teks(self) -> str:
        return " ".join(piece.teks for piece in self.kata)


@dataclass(frozen=True)
class Motion:
    """Gerakan satu caption. Isinya nama dari ENTRANCES, WORD_MOTIONS, dan EXITS."""

    masuk: str = "ikut-kata"
    kata: str = "naik"  # "tanpa": seluruh caption tampil sekaligus
    keluar: str = "merapat"


@dataclass(frozen=True)
class Look:
    """Tampilan, dengan satuan yang dipakai pengguna."""

    ukuran: float  # persen tinggi video
    mendatar: float  # persen lebar video, titik tengah tulisan
    tegak: float  # persen tinggi video, titik tengah tulisan
    warna: str  # RRGGBB
    warna_tekan: str
    cahaya: float  # 0 sampai 100
    latar: float  # 0 sampai 100
    garis: float = 0.0  # 0 sampai 100, tebal garis tepi hitam
    warna_cahaya: str | None = None  # None: mengikuti warna kata


# --- Font ---------------------------------------------------------------------


def read_font(file: Path) -> Font:
    """Baca nama dan lebar huruf dari file .ttf atau .otf."""
    try:
        data = file.read_bytes()
        count = struct.unpack_from(">H", data, 4)[0]
        tables = {}
        for index in range(count):
            tag, _, offset, length = struct.unpack_from(">4sLLL", data, 12 + 16 * index)
            tables[tag] = data[offset:offset + length]
        ascent, descent = struct.unpack_from(">hh", tables[b"hhea"], 4)
        weight = struct.unpack_from(">H", tables[b"OS/2"], 4)[0]
        win = struct.unpack_from(">HH", tables[b"OS/2"], 74)
        height = sum(win) or ascent - descent
        unit = struct.unpack_from(">H", tables[b"head"], 18)[0]
        metrics = struct.unpack_from(">H", tables[b"hhea"], 34)[0]
        advances = [
            struct.unpack_from(">H", tables[b"hmtx"], 4 * index)[0] for index in range(metrics)
        ]
        widths = {
            code: advances[min(glyph, metrics - 1)] / unit
            for code, glyph in _glyphs(tables[b"cmap"]).items() if glyph
        }
        name = _family(tables[b"name"])
    except OSError as error:
        raise ValidationError(f"Font tidak bisa dibaca: {file}: {error.strerror}") from error
    except (struct.error, KeyError, IndexError, ZeroDivisionError, UnicodeDecodeError):
        raise ValidationError(f"Bukan file font .ttf atau .otf yang sah: {file.name}") from None
    if not name or not widths or re.search(r"[,{}\\\n]", name):
        raise ValidationError(f"Font ini tidak bisa dipakai: {file.name}")
    return Font(name, min(max(weight, 100), 900), widths, height / unit)


def _glyphs(cmap: bytes) -> dict[int, int]:
    """Pasangan kode huruf dan nomor gambarnya, dari tabel Unicode di font."""
    result: dict[int, int] = {}
    for index in range(struct.unpack_from(">H", cmap, 2)[0]):
        platform, encoding, start = struct.unpack_from(">HHL", cmap, 4 + 8 * index)
        if platform != 0 and (platform, encoding) not in ((3, 1), (3, 10)):
            continue
        kind = struct.unpack_from(">H", cmap, start)[0]
        if kind == 12:
            for group in range(struct.unpack_from(">L", cmap, start + 12)[0]):
                first, last, glyph = struct.unpack_from(">LLL", cmap, start + 16 + 12 * group)
                if last > 0x10FFFF:
                    raise IndexError
                result.update((code, glyph + code - first) for code in range(first, last + 1))
        elif kind == 4:
            size = struct.unpack_from(">H", cmap, start + 6)[0]
            half = size // 2
            ends = struct.unpack_from(f">{half}H", cmap, start + 14)
            starts = struct.unpack_from(f">{half}H", cmap, start + 16 + size)
            deltas = struct.unpack_from(f">{half}H", cmap, start + 16 + 2 * size)
            place = start + 16 + 3 * size
            offsets = struct.unpack_from(f">{half}H", cmap, place)
            for part in range(half):
                for code in range(starts[part], min(ends[part], 0xFFFE) + 1):
                    glyph = code
                    if offsets[part]:
                        at = place + 2 * part + offsets[part] + 2 * (code - starts[part])
                        glyph = struct.unpack_from(">H", cmap, at)[0]
                        if not glyph:
                            continue
                    result[code] = (glyph + deltas[part]) & 0xFFFF
    return result


def _family(table: bytes) -> str:
    count, strings = struct.unpack_from(">HH", table, 2)
    for index in range(count):
        platform, _, _, name_id, length, offset = struct.unpack_from(">6H", table, 6 + 12 * index)
        if name_id == 1 and platform == 3:
            return table[strings + offset:strings + offset + length].decode("utf-16-be").strip()
    return ""


# --- File ASS -----------------------------------------------------------------


def write_script(
    captions: Sequence[Caption], look: Look, font: Font, width: int, height: int,
    motions: Sequence[Motion] = (Motion(),), first: int = 0,
) -> str:
    """Seluruh caption satu klip. Gerakannya bergantian menurut motions, mulai dari first."""
    screen = round(HEIGHT * width / height)
    lines = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {screen}", f"PlayResY: {HEIGHT}",
        "ScaledBorderAndShadow: yes", "WrapStyle: 2", "YCbCr Matrix: TV.709", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, BackColour, Bold, "
        "BorderStyle, Outline, Shadow, Alignment",
        f"Style: D,{font.nama},100,&H00FFFFFF,&H00FFFFFF,&H00000000,0,1,0,0,5", "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    if look.latar:
        lines += _shade(captions, look, screen)
    for index, caption in enumerate(captions, start=first):
        lines += _caption(caption, look, font, screen, motions[index % len(motions)])
    return "\n".join(lines) + "\n"


def _caption(
    caption: Caption, look: Look, font: Font, screen: int, motion: Motion
) -> list[str]:
    x, y = screen * look.mendatar / 100, HEIGHT * look.tegak / 100
    room = 2 * min(x, screen - x) - (1 - _WIDEST) * screen
    size = look.ukuran / 100 * HEIGHT
    size = min(size, room / font.width(caption.teks))  # kata terlalu panjang mengecil
    line = size * font.baris
    scale = line / _SIZE
    shape = f"\\an5\\fs{line:.1f}\\b{font.tebal}"
    texts = [_plain(piece.teks) for piece in caption.kata]
    enter = _ENTER_MS[motion.masuk] / 1000
    # Animasi keluar digambar sebagai baris terpisah, setelah kata terakhir selesai masuk.
    leave = 0.0
    if motion.keluar not in ("merapat", "tanpa"):
        leave = min(_LEAVE_MS / 1000, (caption.selesai - caption.kata[-1].mulai) * 0.6)
    rest = caption.selesai - leave

    lines = []
    for index, piece in enumerate(caption.kata):
        kind = "ketik" if motion.masuk == "ketik" else motion.kata
        # Kata yang muncul selagi caption masih masuk ikut bergerak bersama captionnya.
        is_entering = piece.mulai < caption.mulai + enter
        if is_entering and kind in ("naik", "membesar"):
            # Kata pertama sudah dipudarkan bersama captionnya.
            kind = "pudar" if piece.mulai > caption.mulai else "tanpa"
        begin = caption.mulai if is_entering or kind in ("tanpa", "redup") else piece.mulai
        wait = 0 if kind == "tanpa" else _ms(piece.mulai - begin)
        place, enter_tags = f"\\pos({x:.1f},{y:.1f})", ""
        if is_entering:
            place, enter_tags = _enter(motion.masuk, x, y, scale)
        elif kind == "naik":
            place = f"\\move({x:.1f},{y + _RISE * scale:.1f},{x:.1f},{y:.1f},0,{_RISE_MS})"
        length = _ms(caption.selesai - begin)
        squeeze = (
            f"\\t({max(length - _SQUEEZE_MS, 0)},{length},{_SQUEEZE_CURVE},"
            f"\\fsp{-10 * scale:.2f})" if motion.keluar == "merapat" else ""
        )
        base = f"{shape}{place}\\fsp{-scale:.2f}{squeeze}{enter_tags}"
        following = caption.kata[index + 1].mulai if index + 1 < len(texts) else rest
        pace = min(_TYPE_MS, _ms(following - piece.mulai) * 0.8 / len(texts[index]))
        for layer, make in _layers(piece, look, scale, kind == "kilat"):
            text = texts[index]
            if kind == "ketik":
                text = "".join(
                    f"{{{make(kind, wait + round(number * pace))}}}{char}"
                    for number, char in enumerate(text)
                )
            else:
                text = f"{{{make(kind, wait)}}}{text}"
            hidden = "{\\1a&HFF&\\3a&HFF&}" if kind != "membesar" else (
                "{\\1a&HFF&\\3a&HFF&\\fscx100\\fscy100}")
            row = " ".join(text if other == index else hidden + word
                           for other, word in enumerate(texts))
            lines.append(_event(layer, begin, rest, f"{{{base}}}{row}"))
            if leave:
                row = " ".join(("{" + make("tanpa", 0) + "}" if other == index else
                                "{\\1a&HFF&\\3a&HFF&}") + word
                               for other, word in enumerate(texts))
                tags = f"{shape}\\fsp{-scale:.2f}{_exit(motion.keluar, x, y, scale, _ms(leave))}"
                lines.append(_event(layer, rest, caption.selesai, f"{{{tags}}}{row}"))
    return lines


def _enter(name: str, x: float, y: float, scale: float) -> tuple[str, str]:
    """Letak dan gerakan seluruh caption saat masuk."""
    end = _ENTER_MS[name]
    place = f"\\pos({x:.1f},{y:.1f})"
    if name == "geser":
        place = f"\\move({x - 160 * scale:.1f},{y:.1f},{x:.1f},{y:.1f},0,{end})"
    fade = {"pudar": end, "membesar": 120, "geser": 120, "putar": 120}.get(name, 40)
    # Waktu, ukuran dalam persen, dan kelengkungan tiap tahap.
    stages = {
        "pop": ((0, 60), (100, 107), (end, 100)),
        "pantul": ((0, 40), (120, 120), (220, 92), (320, 104), (end, 100)),
        "membesar": ((0, 65), (end, 100)),
        "putar": ((0, 75), (end, 100)),
    }.get(name, ())
    # Tidak mulai dari kosong, agar frame pertama tidak terbuang.
    tags = f"\\fade(160,0,0,0,{fade},99999,99999)"
    for (before, _), (time, value) in zip(((0, 0), *stages), stages):
        tags += (f"\\t({before},{time},0.7,\\fscx{value}\\fscy{value})" if time
                 else f"\\fscx{value}\\fscy{value}")
    if name == "putar":
        tags += f"\\frz14\\t(0,{end},0.6,\\frz0)"
    return place, tags


def _exit(name: str, x: float, y: float, scale: float, length: int) -> str:
    place = f"\\pos({x:.1f},{y:.1f})"
    if name == "naik":
        place = f"\\move({x:.1f},{y:.1f},{x:.1f},{y - 60 * scale:.1f},0,{length})"
    shrink = f"\\t(0,{length},\\fscx55\\fscy55)" if name == "mengecil" else ""
    return f"{place}\\fad(0,{length}){shrink}"


def _layers(
    piece: Piece, look: Look, scale: float, has_flash: bool
) -> list[tuple[int, Callable[[str, int], str]]]:
    """Lapisan satu kata, dari belakang: cahaya, garis tepi, lalu hurufnya.

    Tiap lapisan berupa fungsi yang membuat perintah ASS untuk satu jenis animasi
    kata, dengan waktu tunggu dalam milidetik.
    """
    color = _color(look.warna_tekan if piece.tekan else look.warna)
    glow = _color(_darker(look.warna_tekan) if piece.tekan else look.warna_cahaya or look.warna)

    def text(kind: str, wait: int) -> str:
        fill, change = color, ""
        if kind == "kilat":
            fill, change = "&HFFFFFF&", f"\\t({wait + 60},{wait + 220},\\1c{color})"
        return (f"\\1c{fill}\\bord0\\blur{0.6 * scale:.2f}\\3a&HFF&"
                + _show(kind, wait, "\\1a", 0) + change)

    def outline(kind: str, wait: int) -> str:
        return (f"\\1a&HFF&\\3c&H000000&\\bord{look.garis * 0.1 * scale:.2f}\\blur{scale:.2f}"
                + _show(kind, wait, "\\3a", 0))

    def halo(border: float, blur: float, strength: int) -> Callable[[str, int], str]:
        solid = round(255 - strength * look.cahaya / 100)

        def make(kind: str, wait: int) -> str:
            if kind == "kilat":
                # Menyala putih dan lebar, lalu susut menjadi cahaya biasa. Hurufnya ikut
                # diisi selama itu, agar tidak ada celah di antara huruf dan cahayanya.
                inside = "\\1a"
                return (
                    f"\\1c&HFFFFFF&{_from(wait, inside, '00')}\\3c&HFFFFFF&"
                    f"\\bord{border * 2.4 * scale:.2f}"
                    f"\\blur{blur * 1.6 * scale:.2f}"
                    + _from(wait, "\\3a", "30")
                    + f"\\t({wait + 40},{wait + 240},\\3c{glow}\\bord{border * scale:.2f}"
                    f"\\blur{blur * scale:.2f}\\3a&H{solid:02X}&)"
                    f"\\t({wait + 40},{wait + 100},\\1a&HFF&)"
                )
            return (f"\\1a&HFF&\\3c{glow}\\bord{border * scale:.2f}\\blur{blur * scale:.2f}"
                    + _show(kind, wait, "\\3a", solid, is_glow=True))
        return make

    layers: list[Callable[[str, int], str]] = [text]
    if look.garis:
        layers.insert(0, outline)
    if look.cahaya or has_flash:
        # Dua lapis tepi yang dikaburkan: lebar dan lembut, lalu tipis dan rapat.
        layers[:0] = [halo(9, 13, 151), halo(2.2, 4, 140)]
    return list(enumerate(layers, start=max(3 - len(layers), 0)))


def _show(kind: str, wait: int, channel: str, solid: int, is_glow: bool = False) -> str:
    """Kapan satu lapisan kata terlihat. solid adalah transparansi akhirnya."""
    final = f"{channel}&H{solid:02X}&"
    if kind == "tanpa":
        return final
    if kind == "kilat":
        return _from(wait, channel, f"{solid:02X}")
    end = {"pudar": 130, "membesar": 60, "redup": 90, "ketik": 60}.get(kind, 40)
    grow = ""
    if kind == "membesar":
        grow = f"\\fscx45\\fscy45\\t({wait},{wait + 120},0.7,\\fscx100\\fscy100)"
    if is_glow:  # cahaya menyusul hurufnya
        return f"{channel}&HFF&\\t({wait + 15},{wait + end + 35},{final}){grow}"
    first = f"{channel}&HA6&" if kind == "redup" else _from(wait, channel, "C0")
    return f"{first}\\t({wait},{wait + end},{final}){grow}"


def _from(wait: int, channel: str, value: str) -> str:
    """Kosong sampai waktunya, lalu langsung bernilai value."""
    if not wait:
        return f"{channel}&H{value}&"
    return f"{channel}&HFF&\\t({wait - 1},{wait},{channel}&H{value}&)"


def _ms(seconds: float) -> int:
    return round(seconds * 1000)


def _shade(captions: Sequence[Caption], look: Look, screen: int) -> list[str]:
    """Pita gelap lembut di belakang tulisan, agar terbaca di latar terang."""
    spans: list[list[float]] = []
    for caption in captions:
        if spans and caption.mulai - spans[-1][1] <= _SHADE_GAP:
            spans[-1][1] = caption.selesai
        else:
            spans.append([caption.mulai, caption.selesai])
    middle, half = HEIGHT * look.tegak / 100, HEIGHT * look.ukuran / 100 * 1.45
    top, bottom, far = round(middle - half), round(middle + half), 300
    shape = f"m {-far} {top} l {screen + far} {top} {screen + far} {bottom} {-far} {bottom}"
    alpha = round(255 - 1.67 * look.latar)
    return [
        _event(0, start, end,
               f"{{\\an7\\pos(0,0)\\bord0\\1c&H000000&\\1a&H{alpha:02X}&\\blur90"
               f"\\fad({_SHADE_FADE_MS},{_SHADE_FADE_MS})\\p1}}{shape}")
        for start, end in spans
    ]


def _event(layer: int, start: float, end: float, text: str) -> str:
    return f"Dialogue: {layer},{_time(start)},{_time(end)},D,,0,0,0,,{text}"


def _time(seconds: float) -> str:
    whole = round(seconds * 100)
    return f"{whole // 360000}:{whole // 6000 % 60:02d}:{whole // 100 % 60:02d}.{whole % 100:02d}"


def _plain(text: str) -> str:
    # Tiga tanda ini adalah perintah di file ASS.
    return text.translate({ord("{"): "(", ord("}"): ")", ord("\\"): "/"})


def _color(value: str) -> str:
    return f"&H{value[4:6]}{value[2:4]}{value[0:2]}&".upper()


def _darker(value: str) -> str:
    """Warna cahaya di balik kata yang ditekankan: jenuh dan gelap."""
    red, green, blue = (int(value[at:at + 2], 16) for at in (0, 2, 4))
    low, high = min(red, green, blue), max(red, green, blue)
    if high == low:
        return value
    return "".join(
        f"{round(176 * ((part - low) / (high - low)) ** 3):02X}" for part in (red, green, blue)
    )
