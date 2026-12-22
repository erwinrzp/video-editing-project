"""Format storyboard dan aturan edit. Modul ini tidak menyentuh file apa pun.

Nama field sama dengan kunci di proyek.json. Semua data tidak bisa diubah di
tempat: setiap edit menghasilkan storyboard baru, sehingga edit yang ditolak
tidak pernah merusak storyboard lama.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, fields, replace
from fractions import Fraction
from typing import Any

from editor.color import PRESETS
from editor.errors import ValidationError
from editor.validation import check_range

FORMAT_VERSION = 1
MIN_SHOT_SECONDS = 0.1
FRAME_MODES = ("tepi-hitam", "tepi-buram", "penuh")

_SHOT_ID = re.compile(r"shot-(\d+)")


@dataclass(frozen=True)
class Source:
    """Satu video asli. Hanya dicatat, tidak pernah disalin atau diubah."""

    lokasi: str
    ukuran: int
    sidik_jari: str
    durasi: float

    def __post_init__(self) -> None:
        _check_text("Lokasi video", self.lokasi)
        _check_text("Sidik jari video", self.sidik_jari)
        _check_whole("Ukuran file", self.ukuran, 1, 2**63)
        _check_number("Durasi video", self.durasi, MIN_SHOT_SECONDS, 1e6)


@dataclass(frozen=True)
class Shot:
    """Satu potongan video di dalam susunan."""

    id: str
    sumber: str
    mulai: float
    selesai: float
    volume_db: float = 0.0
    bisu: bool = False
    catatan: str = ""

    def __post_init__(self) -> None:
        _check_text("ID klip", self.id)
        _check_text("Sumber klip", self.sumber)
        _check_number("Waktu mulai", self.mulai, 0, 1e6)
        _check_number("Waktu selesai", self.selesai, 0, 1e6)
        _check_number("Volume klip (dB)", self.volume_db, -60, 30)
        _check_bool("Bisu", self.bisu)
        if not isinstance(self.catatan, str):
            raise ValidationError("Catatan klip harus berupa teks.")
        # Toleransi kecil untuk pembulatan angka desimal.
        if self.selesai - self.mulai < MIN_SHOT_SECONDS - 1e-6:
            raise ValidationError(
                f"Klip {self.id} terlalu pendek: waktu selesai harus minimal "
                f"{MIN_SHOT_SECONDS:g} detik setelah waktu mulai."
            )

    @property
    def durasi(self) -> float:
        return self.selesai - self.mulai


@dataclass(frozen=True)
class ColorChoice:
    preset: str = "netral"
    lut: str | None = None

    def __post_init__(self) -> None:
        _check_choice("Preset warna", self.preset, PRESETS)
        _check_optional_text("File LUT", self.lut)


@dataclass(frozen=True)
class Music:
    file: str | None = None
    volume: float = 0.2

    def __post_init__(self) -> None:
        _check_optional_text("File musik", self.file)
        _check_number("Volume musik", self.volume, 0, 2)


@dataclass(frozen=True)
class Settings:
    """Pengaturan yang berlaku untuk seluruh video."""

    lebar: int
    tinggi: int
    fps: float
    bingkai: str = "tepi-hitam"
    warna: ColorChoice = field(default_factory=ColorChoice)
    musik: Music = field(default_factory=Music)
    subtitle: str | None = None
    target_lufs: float | None = -14.0
    fade_awal: float = 0.0
    fade_akhir: float = 0.0

    def __post_init__(self) -> None:
        for name, value in (("Lebar", self.lebar), ("Tinggi", self.tinggi)):
            _check_whole(name, value, 64, 8192)
            if value % 2:
                raise ValidationError(f"{name} harus genap, bukan {value}.")
        _check_number("Fps", self.fps, 1, 120)
        _check_choice("Bingkai", self.bingkai, FRAME_MODES)
        _check_optional_text("File subtitle", self.subtitle)
        if self.target_lufs is not None:
            _check_number("Target LUFS", self.target_lufs, -70, -5)
        _check_number("Fade awal", self.fade_awal, 0, 60)
        _check_number("Fade akhir", self.fade_akhir, 0, 60)

    @property
    def frame_rate(self) -> Fraction:
        """Fps sebagai pecahan tepat. 29.97 dan sejenisnya menjadi 30000/1001."""
        whole = round(self.fps)
        for rate in (Fraction(whole), Fraction(whole * 1000, 1001)):
            if abs(float(rate) - self.fps) < 0.005:
                return rate
        return Fraction(self.fps).limit_denominator(1000)


@dataclass(frozen=True)
class Approval:
    sidik_jari: str
    waktu: str

    def __post_init__(self) -> None:
        _check_text("Sidik jari persetujuan", self.sidik_jari)
        _check_text("Waktu persetujuan", self.waktu)


@dataclass(frozen=True)
class Storyboard:
    nama: str
    pengaturan: Settings
    sumber: Mapping[str, Source] = field(default_factory=dict)
    shots: tuple[Shot, ...] = ()
    persetujuan: Approval | None = None

    def __post_init__(self) -> None:
        _check_text("Nama proyek", self.nama)
        seen = set()
        for shot in self.shots:
            if shot.id in seen:
                raise ValidationError(f"ID klip ganda: {shot.id}")
            seen.add(shot.id)
            source = self.sumber.get(shot.sumber)
            if source is None:
                raise ValidationError(f"Klip {shot.id} memakai video tak dikenal: {shot.sumber}")
            if shot.selesai > source.durasi + 0.001:
                raise ValidationError(
                    f"Klip {shot.id} selesai di {shot.selesai:g} dtk, melewati durasi "
                    f"{shot.sumber} ({source.durasi:g} dtk)."
                )

    def find(self, shot_id: str) -> int:
        """Indeks klip di dalam susunan."""
        for index, shot in enumerate(self.shots):
            if shot.id == shot_id:
                return index
        raise ValidationError(f"Klip tidak ditemukan: {shot_id}")

    def frame_counts(self) -> list[int]:
        """Jumlah frame tiap klip pada hasil akhir."""
        rate = self.pengaturan.frame_rate
        return [max(round(shot.durasi * rate), 1) for shot in self.shots]


# --- Edit ---------------------------------------------------------------------


def add_source(board: Storyboard, source: Source) -> tuple[Storyboard, str]:
    """Daftarkan video. Video dengan isi yang sama tidak didaftarkan dua kali."""
    for source_id, known in board.sumber.items():
        if (known.sidik_jari, known.ukuran) == (source.sidik_jari, source.ukuran):
            return board, source_id
    number = max((int(key[1:]) for key in board.sumber if key[1:].isdecimal()), default=0) + 1
    source_id = f"V{number:02d}"
    return replace(board, sumber={**board.sumber, source_id: source}), source_id


def add_shot(
    board: Storyboard,
    source_id: str,
    start: float = 0.0,
    end: float | None = None,
    position: int | None = None,
) -> Storyboard:
    """Sisipkan klip. Tanpa position (dimulai dari 1), klip masuk paling akhir."""
    source = board.sumber.get(source_id)
    if source is None:
        raise ValidationError(f"Video tidak ditemukan di proyek: {source_id}")
    numbers = [int(match[1]) for shot in board.shots if (match := _SHOT_ID.fullmatch(shot.id))]
    shot = Shot(
        id=f"shot-{max(numbers, default=0) + 1:02d}",
        sumber=source_id,
        mulai=start,
        selesai=source.durasi if end is None else end,
    )
    shots = list(board.shots)
    count = len(shots) + 1
    shots.insert(_check_position(count if position is None else position, count), shot)
    return replace(board, shots=tuple(shots))


def remove_shot(board: Storyboard, shot_id: str) -> Storyboard:
    """Buang klip dari susunan. Videonya tetap terdaftar di proyek."""
    index = board.find(shot_id)
    return replace(board, shots=board.shots[:index] + board.shots[index + 1:])


def move_shot(board: Storyboard, shot_id: str, position: int) -> Storyboard:
    """Pindahkan klip ke urutan tertentu, dimulai dari 1."""
    target = _check_position(position, len(board.shots))
    shots = list(board.shots)
    shots.insert(target, shots.pop(board.find(shot_id)))
    return replace(board, shots=tuple(shots))


def change_shot(board: Storyboard, shot_id: str, **changes: Any) -> Storyboard:
    """Ubah titik potong, volume, bisu, atau catatan sebuah klip."""
    index = board.find(shot_id)
    shots = list(board.shots)
    shots[index] = replace(shots[index], **changes)
    return replace(board, shots=tuple(shots))


def change_settings(board: Storyboard, **changes: Any) -> Storyboard:
    """Ubah pengaturan seluruh video."""
    return replace(board, pengaturan=replace(board.pengaturan, **changes))


def check_renderable(board: Storyboard) -> None:
    """Tolak susunan yang sah disimpan tetapi belum bisa dirender."""
    if not board.shots:
        raise ValidationError("Storyboard masih kosong. Tambahkan klip dulu.")
    settings = board.pengaturan
    first, last = board.shots[0], board.shots[-1]
    if settings.fade_awal > first.durasi:
        raise ValidationError(f"Fade awal lebih panjang daripada klip pertama ({first.id}).")
    if settings.fade_akhir > last.durasi:
        raise ValidationError(f"Fade akhir lebih panjang daripada klip terakhir ({last.id}).")
    if first is last and settings.fade_awal + settings.fade_akhir > first.durasi:
        raise ValidationError("Fade awal dan akhir saling bertumpuk pada satu-satunya klip.")


def content_hash(board: Storyboard, assets: Mapping[str, str]) -> str:
    """Sidik jari isi storyboard, dipakai untuk mengunci persetujuan.

    assets berisi sidik jari file LUT, musik, dan subtitle. Lokasi file sengaja
    tidak ikut, jadi memindahkan file yang sama tidak membatalkan persetujuan.
    """
    data = board_to_dict(board)
    del data["persetujuan"]
    for source in data["sumber"].values():
        del source["lokasi"]
    settings = data["pengaturan"]
    settings["warna"]["lut"] = settings["musik"]["file"] = settings["subtitle"] = None
    data["file"] = dict(assets)
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def approve(board: Storyboard, assets: Mapping[str, str], time: str) -> Storyboard:
    """Setujui isi storyboard saat ini."""
    check_renderable(board)
    return replace(board, persetujuan=Approval(content_hash(board, assets), time))


def is_approved(board: Storyboard, assets: Mapping[str, str]) -> bool:
    """Benar bila storyboard tidak berubah sejak disetujui."""
    approval = board.persetujuan
    return approval is not None and approval.sidik_jari == content_hash(board, assets)


# --- JSON ---------------------------------------------------------------------


def board_to_dict(board: Storyboard) -> dict[str, Any]:
    """Ubah storyboard menjadi data JSON."""
    return {
        "versi": FORMAT_VERSION,
        "nama": board.nama,
        "sumber": {key: asdict(source) for key, source in board.sumber.items()},
        "shots": [asdict(shot) for shot in board.shots],
        "pengaturan": asdict(board.pengaturan),
        "persetujuan": None if board.persetujuan is None else asdict(board.persetujuan),
    }


def board_from_dict(data: object) -> Storyboard:
    """Bangun storyboard dari data JSON dan periksa semua nilainya."""
    if not isinstance(data, dict):
        raise ValidationError("Isi file proyek harus berupa objek JSON.")
    version = data.get("versi")
    if type(version) is not int or version < 1:
        raise ValidationError("File proyek tidak mempunyai nomor versi yang sah.")
    if version > FORMAT_VERSION:
        raise ValidationError(
            f"File proyek memakai format versi {version}, lebih baru daripada aplikasi ini."
        )
    _check_keys("proyek", data, {"versi", "nama", "sumber", "shots", "pengaturan", "persetujuan"})
    if not isinstance(data["sumber"], dict):
        raise ValidationError("Bagian 'sumber' harus berupa objek.")
    if not isinstance(data["shots"], list):
        raise ValidationError("Bagian 'shots' harus berupa daftar.")

    settings = data["pengaturan"]
    _check_keys("pengaturan", settings, _names(Settings))
    approval = data["persetujuan"]
    return Storyboard(
        nama=data["nama"],
        sumber={
            key: _build(Source, value, f"sumber {key}") for key, value in data["sumber"].items()
        },
        shots=tuple(_build(Shot, value, "klip") for value in data["shots"]),
        pengaturan=Settings(**{
            **settings,
            "warna": _build(ColorChoice, settings["warna"], "warna"),
            "musik": _build(Music, settings["musik"], "musik"),
        }),
        persetujuan=None if approval is None else _build(Approval, approval, "persetujuan"),
    )


def _build(kind: Callable[..., Any], data: object, name: str) -> Any:
    _check_keys(name, data, _names(kind))
    return kind(**data)  # type: ignore[arg-type]


def _names(kind: Any) -> set[str]:
    return {item.name for item in fields(kind)}


def _check_keys(name: str, data: object, expected: set[str]) -> None:
    # Kunci asing ditolak, bukan diabaikan: kalau diabaikan, isinya akan hilang
    # diam-diam saat proyek disimpan lagi.
    if not isinstance(data, dict):
        raise ValidationError(f"Bagian '{name}' harus berupa objek.")
    if missing := expected - data.keys():
        raise ValidationError(f"Bagian '{name}' kurang: {', '.join(sorted(missing))}")
    if unknown := data.keys() - expected:
        raise ValidationError(f"Bagian '{name}' berisi kunci asing: {', '.join(sorted(unknown))}")


# --- Pemeriksaan nilai --------------------------------------------------------


def _check_number(name: str, value: object, minimum: float, maximum: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{name} harus berupa angka, bukan {value!r}")
    if isinstance(value, int) and not minimum <= value <= maximum:
        # check_range tidak bisa mengubah bilangan bulat raksasa menjadi float.
        raise ValidationError(f"{name} harus antara {minimum:g} dan {maximum:g}")
    check_range(name, value, minimum, maximum)


def _check_whole(name: str, value: object, minimum: int, maximum: int) -> None:
    if type(value) is not int:
        raise ValidationError(f"{name} harus berupa bilangan bulat, bukan {value!r}")
    _check_number(name, value, minimum, maximum)


def _check_bool(name: str, value: object) -> None:
    if type(value) is not bool:
        raise ValidationError(f"{name} harus true atau false, bukan {value!r}")


def _check_text(name: str, value: object) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} harus berupa teks dan tidak boleh kosong.")


def _check_optional_text(name: str, value: object) -> None:
    if value is not None:
        _check_text(name, value)


def _check_choice(name: str, value: object, choices: Any) -> None:
    if not isinstance(value, str) or value not in choices:
        raise ValidationError(f"{name} harus salah satu dari: {', '.join(choices)}")


def _check_position(position: object, count: int) -> int:
    if type(position) is not int or not 1 <= position <= count:
        raise ValidationError(f"Urutan harus antara 1 dan {count}, bukan {position}")
    return position - 1
