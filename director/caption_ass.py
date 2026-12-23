"""Menulis animasi caption sebagai file ASS, yang ditanamkan FFmpeg ke gambar.

Setiap kata digambar sebagai satu baris utuh dengan kata lain dibuat transparan.
Jadi tempat tiap kata sudah tetap sejak awal, dan kata lama tidak bergeser saat
kata berikutnya muncul.
"""

from __future__ import annotations

import re
import struct
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from editor.errors import ValidationError

# Semua ukuran di bawah ini untuk gambar setinggi 1920. libass menyesuaikannya ke
# ukuran video, jadi pratinjau dan hasil akhir memakai tulisan yang sama.
HEIGHT = 1920
_SIZE = 124  # tinggi baris yang dipakai saat mengukur nilai cahaya dan gerakan
_WIDEST = 0.86  # bagian lebar layar yang boleh dipakai tulisan
_RISE = 19
_SQUEEZE_MS = 190
_SQUEEZE_CURVE = 2.3  # makin besar, makin mendadak di akhir
_SHADE_FADE_MS = 150
_SHADE_GAP = 0.6  # detik; latar tidak berkedip di antara caption yang berdekatan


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
class Look:
    """Tampilan, dengan satuan yang dipakai pengguna."""

    ukuran: float  # persen tinggi video
    mendatar: float  # persen lebar video, titik tengah tulisan
    tegak: float  # persen tinggi video, titik tengah tulisan
    warna: str  # RRGGBB
    warna_tekan: str
    cahaya: float  # 0 sampai 100
    latar: float  # 0 sampai 100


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
    captions: Sequence[Caption], look: Look, font: Font, width: int, height: int
) -> str:
    """Seluruh caption satu klip."""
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
    for caption in captions:
        lines += _caption(caption, look, font, screen)
    return "\n".join(lines) + "\n"


def _caption(caption: Caption, look: Look, font: Font, screen: int) -> list[str]:
    x, y = screen * look.mendatar / 100, HEIGHT * look.tegak / 100
    room = 2 * min(x, screen - x) - (1 - _WIDEST) * screen
    size = look.ukuran / 100 * HEIGHT
    size = min(size, room / font.width(caption.teks))  # kata terlalu panjang mengecil
    line = size * font.baris
    scale = line / _SIZE
    texts = [_plain(piece.teks) for piece in caption.kata]
    lines = []
    for index, piece in enumerate(caption.kata):
        length = round((caption.selesai - piece.mulai) * 1000)
        base = (
            f"\\an5\\fs{line:.1f}\\b{font.tebal}"
            f"\\move({x:.1f},{y + _RISE * scale:.1f},{x:.1f},{y:.1f},0,45)\\fsp{-scale:.2f}"
            f"\\t({max(length - _SQUEEZE_MS, 0)},{length},{_SQUEEZE_CURVE},\\fsp{-10 * scale:.2f})"
        )
        color = _color(look.warna_tekan if piece.tekan else look.warna)
        glow = _color(_darker(look.warna_tekan) if piece.tekan else look.warna)
        layers = [
            f"\\1c{color}\\bord0\\blur{0.6 * scale:.2f}\\3a&HFF&\\1a&HC0&\\t(0,40,\\1a&H00&)"
        ]
        if look.cahaya:
            # Dua lapis tepi yang dikaburkan: lebar dan lembut, lalu tipis dan rapat.
            layers = [
                f"\\1a&HFF&\\3c{glow}\\bord{border * scale:.2f}\\blur{blur * scale:.2f}"
                f"\\3a&HFF&\\t(15,75,\\3a&H{round(255 - strength * look.cahaya / 100):02X}&)"
                for border, blur, strength in ((9, 13, 151), (2.2, 4, 140))
            ] + layers
        for layer, tags in enumerate(layers, start=3 - len(layers)):
            text = " ".join(
                ("{" + tags + "}" if other == index else "{\\1a&HFF&\\3a&HFF&}") + word
                for other, word in enumerate(texts)
            )
            lines.append(_event(layer, piece.mulai, caption.selesai, f"{{{base}}}{text}"))
    return lines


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
