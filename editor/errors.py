"""Jenis error yang dipakai di seluruh engine."""


class EditorError(Exception):
    """Induk semua error engine. Pesannya aman ditampilkan ke pengguna."""


class ValidationError(EditorError):
    """Input dari pengguna tidak valid."""


class FFmpegError(EditorError):
    """FFmpeg/FFprobe tidak ditemukan atau gagal dijalankan."""
