# video-editing-project

AI-assisted video editing workspace.

Engine penyuntingan video berbasis Python dan FFmpeg, dijalankan lewat command line.
Versi 0.1.0 adalah fondasi rendering: potong, gabung, subtitle, audio, dan color grading.
Fitur AI belum ada di versi ini.

## Instalasi

Kebutuhan: Python 3.10 atau lebih baru, dan FFmpeg (termasuk `ffprobe`).

| Sistem | Perintah instal FFmpeg |
|---|---|
| Ubuntu/Debian | `sudo apt install ffmpeg` |
| macOS | `brew install ffmpeg` |
| Windows | `winget install Gyan.FFmpeg` |

Subtitle membutuhkan FFmpeg dengan dukungan `libass`.

```bash
git clone https://github.com/erwinrzp/video-editing-project
cd video-editing-project
python main.py check
```

Versi ini tidak membutuhkan paket Python tambahan. Kalau nanti `requirements.txt`
sudah berisi paket, jalankan `pip install -r requirements.txt`.

## Penggunaan

Simpan bahan di `assets/` dan hasil di `output/`.

```bash
# Informasi file
python main.py info assets/video.mp4

# Potong dari detik 5 sampai 1 menit 30 detik
python main.py cut assets/video.mp4 --start 5 --end 01:30 -o output/potong.mp4

# Gabungkan; ukuran dan fps mengikuti video pertama
python main.py merge assets/a.mp4 assets/b.mp4 -o output/gabung.mp4

# Tempelkan subtitle (.srt, .vtt, .ass, .ssa)
python main.py subtitle assets/video.mp4 assets/teks.srt --font-size 24 -o output/subtitle.mp4

# Audio
python main.py audio extract assets/video.mp4 -o output/suara.mp3
python main.py audio replace assets/video.mp4 assets/narasi.wav -o output/narasi.mp4
python main.py audio music assets/video.mp4 assets/musik.mp3 --volume 0.2 -o output/musik.mp4
python main.py audio volume assets/video.mp4 --db -5 -o output/pelan.mp4
python main.py audio normalize assets/video.mp4 -o output/normal.mp4

# Color grading
python main.py color assets/video.mp4 --preset sinematik -o output/warna.mp4
python main.py color assets/video.mp4 --preset hangat --contrast 1.2 -o output/warna2.mp4
python main.py color assets/video.mp4 --lut assets/gaya.cube -o output/lut.mp4
```

Preset warna: `netral`, `sinematik`, `hangat`, `dingin`, `cerah`, `hitam-putih`.
Lihat semua opsi dengan `python main.py <perintah> --help`.

- Format video hasil: `.mp4`, `.mov`, `.mkv`, `.m4v`.
- File hasil yang sudah ada tidak ditimpa, kecuali memakai `--overwrite`.
- File input tidak pernah diubah. Bila render gagal, tidak ada file setengah jadi.
- File tanpa indeks keyframe (`.ts`, `.mts`, `.mpg`, `.avi`, dan lainnya) dipotong lebih
  lambat, karena dibaca dari awal supaya hasilnya tepat.
- Kode keluar: `0` berhasil, `1` error, `2` argumen salah, `130` atau `143` dihentikan.

## Struktur

```
main.py             entry point command line
editor/
  ffmpeg.py         pemanggilan FFmpeg dan FFprobe lewat subprocess
  validation.py     validasi file, waktu, dan angka
  errors.py         jenis error
  cutting.py        potong video
  merging.py        gabung video
  subtitle.py       subtitle
  audio.py          audio
  color.py          color grading
assets/             bahan mentah (tidak masuk GitHub)
output/             hasil render (tidak masuk GitHub)
prompts/            prompt AI
tests/              pengujian
```

Untuk menambah fitur, buat modul baru di `editor/` yang memvalidasi input lewat
`validation.py` dan merender lewat `ffmpeg.render()`, lalu daftarkan perintahnya di `main.py`.

## Pengujian

```bash
python -m unittest discover -s tests
```

Pengujian membuat video contoh sendiri di folder sementara.

## Keamanan

`.gitignore` mengecualikan isi `assets/` dan `output/`, file video, audio, dan gambar,
serta file rahasia seperti `.env`. Gambar untuk dokumentasi bisa disimpan di `docs/images/`. Simpan API key di `.env` atau environment variable, jangan di dalam kode.
