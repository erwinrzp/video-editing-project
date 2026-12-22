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

## Editor proyek (v0.2.0, tahap 1 sampai 4)

`studio.py` menyusun banyak klip menjadi satu video lewat storyboard yang bisa disimpan dan
dibuka kembali. Semuanya berjalan di komputer sendiri, tanpa API key dan tanpa internet.
Bantuan AI bersifat opsional, dan aplikasi ini tidak pernah mengirim apa pun. Video asli hanya dibaca. Semua perintah `main.py` di atas tetap sama.

```bash
# Buat proyek dari folder atau daftar video (urutan awal sesuai nama file)
python studio.py new output/proyek/liburan assets/liburan/

# Lihat dan ubah susunan
python studio.py show output/proyek/liburan
python studio.py move output/proyek/liburan shot-03 1
python studio.py trim output/proyek/liburan shot-01 --mulai 1.2 --selesai 3.9
python studio.py add output/proyek/liburan assets/tambahan.mp4 --urutan 2
python studio.py remove output/proyek/liburan shot-02

# Pengaturan video, lalu pengaturan satu klip
python studio.py set output/proyek/liburan --ukuran 1080x1920 --fps 30 --warna hangat --fade-akhir 0.5
python studio.py set output/proyek/liburan --musik assets/lagu.mp3 --volume-musik 0.2 --subtitle assets/teks.srt
python studio.py set output/proyek/liburan --klip shot-01 --volume -5

# Analisis lokal: lihat nilai tiap adegan, atau susun klip otomatis sekitar 30 detik
python studio.py analyze output/proyek/liburan
python studio.py sheet output/proyek/liburan
python studio.py auto output/proyek/liburan --durasi 30

# Atau kerjakan semuanya di halaman review di browser
python studio.py web output/proyek/liburan

# Pratinjau 540p, setujui, lalu render
python studio.py preview output/proyek/liburan
python studio.py approve output/proyek/liburan
python studio.py render output/proyek/liburan -o output/liburan.mp4
```

- Storyboard disimpan di `proyek.json` setiap ada perubahan, dengan satu versi sebelumnya di
  `proyek.cadangan.json`.
- Lokasi video dicatat, bukan disalin. Bila video dipindah, tunjuk lokasi barunya dengan
  `python studio.py relink <proyek> V01 <file>`.
- `render` menolak storyboard yang belum disetujui atau berubah setelah disetujui.
- Gambar tiap klip di-encode satu kali dan disimpan di `cache/`. Mengubah urutan tidak
  meng-encode ulang gambar, kecuali klip yang terkena fade atau proyek yang memakai subtitle.
  Hapus cache dengan `python studio.py clean <proyek>`.
- Setiap hasil di-decode penuh dan diperiksa jumlah frame, jarak antarframe, dan sinkron
  audionya sebelum disimpan. Video sumber yang rusak pada bagian yang dipakai akan ditolak.
- `--bingkai` mengatur video dengan rasio berbeda: `tepi-hitam`, `tepi-buram`, atau `penuh`
  (dipotong agar memenuhi layar).
- Musik, LUT, subtitle, dan normalisasi dimatikan dengan nilai `tidak`, misalnya
  `--musik tidak`.
- Video HDR diubah ke SDR. Ini membutuhkan FFmpeg dengan filter `zscale`.
- `analyze` membagi video menjadi adegan dan memberi nilai 0-100 (60% ketajaman, 40%
  pencahayaan). Nilai ini soal mutu gambar, bukan isi atau makna adegan.
- `auto` mengganti seluruh susunan klip dengan adegan yang layak, urut menurut video dan
  waktunya. Bagian buram, hitam, atau beku dilewati, dan potongan digeser ke jeda hening bila
  ada. Susunan sebelumnya ada di `proyek.cadangan.json`, dan hasilnya tetap bisa diubah.
- `sheet` membuat gambar ringkasan berlabel (misalnya `V03-S2`) di `lembar-kontak/`. Gambar ini
  hanya disimpan di komputer sendiri.
- `web` membuka halaman review: seret klip, ubah titik potong, urungkan, buat pratinjau,
  setujui, dan render ke `hasil.mp4` di folder proyek. Halaman hanya bisa dibuka dari komputer
  yang sama lewat alamat berkode yang tampil di terminal. Jangan bagikan alamat itu. Tutup
  dengan Ctrl+C. Pilihan `--tanpa-browser` hanya menampilkan alamatnya.
### Bantuan AI, salin manual (opsional)

Paling mudah dikerjakan di halaman `web`, bagian "Bantuan AI, salin manual". Lewat terminal:

```bash
# Keterangan video untuk AI (opsional), lalu buat permintaan 1
python studio.py note output/proyek/liburan V01 "tiba di pantai" --ucapan assets/klip1.srt
python studio.py ask output/proyek/liburan --coret V02-S1

# Simpan jawaban AI ke file teks, masukkan, lalu pilih gaya untuk membuat permintaan 2
python studio.py answer output/proyek/liburan jawaban1.txt
python studio.py style output/proyek/liburan --gaya 1 --durasi 30 --arahan "akhiri di pantai"

# Jawaban permintaan 2 mengganti storyboard
python studio.py answer output/proyek/liburan jawaban2.txt
```

- Permintaan ditulis ke `permintaan-ai/` di folder proyek. Kamu sendiri yang menyalinnya ke
  aplikasi chat AI. Permintaan 1 berisi teks dan lembar kontak; permintaan 2 hanya teks.
- Yang dikirim adalah gambar kecil, catatan, ucapan dari file `.srt` atau `.vtt`, dan data
  adegan. Video, suara, dan nama file tidak ikut. Periksa dulu wajah, plat nomor, atau lokasi di
  gambar; adegan yang tidak boleh dikirim bisa dicoret dengan `--coret`.
- Setiap jawaban diperiksa: label dan waktu harus benar-benar ada. Bila ditolak, storyboard tidak
  berubah dan tersedia pesan perbaikan untuk dikirim balik ke AI.
- AI tidak mendengar ucapan. Tanpa catatan atau file ucapan, kalimat bisa terpotong.
- Kerangka cerita per jenis konten ada di `prompts/jenis/` dan bisa ditambah sendiri.

### Catatan lain

- Hasil analisis disimpan di `cache/`. Untuk video di atas 30 menit hanya keyframe yang
  diperiksa: jauh lebih cepat, tetapi video dibagi rata sekitar 8 detik tanpa mendeteksi
  pergantian adegan. Analisis membutuhkan FFmpeg 5.1 atau lebih baru.
- Simpan proyek di dalam `output/` agar tidak ikut masuk GitHub.

## Struktur

```
main.py             entry point command line
studio.py           entry point editor proyek
director/
  storyboard.py     format storyboard, aturan edit, persetujuan
  project.py        simpan, buka, dan periksa video sumber
  timeline.py       render, pratinjau, cache, pemeriksaan hasil
  analysis.py       analisis adegan dan penyusunan otomatis tanpa AI
  frames.py         pemilihan frame dan lembar kontak
  story.py          permintaan cerita untuk AI dan pemeriksaan jawabannya
  ai/               penghubung AI (baru ada mode salin manual)
  web/              halaman review lokal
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
prompts/            teks permintaan AI dan kerangka cerita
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
