# video-editing-project

AI-assisted video editing workspace.

Editor video berbasis Python dan FFmpeg yang berjalan sepenuhnya di komputer sendiri. Versi 0.2.0
berisi dua alat:

- `studio.py`, editor proyek: susun banyak klip, analisis adegan, caption beranimasi, halaman
  review di browser, dan render. Lihat [Editor proyek](#editor-proyek).
- `main.py`, alat satu file dari v0.1.0: potong, gabung, subtitle, audio, dan color grading. Lihat
  [Penggunaan](#penggunaan). Isinya tidak berubah, jadi `python main.py --version` tetap menulis
  0.1.0.

Tidak ada video yang dikirim ke mana pun. Bantuan AI bersifat opsional: kamu sendiri yang menyalin
permintaannya ke aplikasi chat AI.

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

## Editor proyek

`studio.py` menyusun banyak klip menjadi satu video lewat storyboard yang bisa disimpan dan
dibuka kembali. Semuanya berjalan di komputer sendiri, tanpa API key dan tanpa internet.
Bantuan AI bersifat opsional, dan aplikasi ini tidak pernah mengirim apa pun. Video asli hanya
dibaca. Semua perintah `main.py` di atas tetap sama.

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
- `web` membuka halaman review: seret klip, ubah titik potong, atur caption, urungkan, buat
  pratinjau, setujui, dan render ke `hasil.mp4` di folder proyek. Halaman hanya bisa dibuka dari
  komputer yang sama lewat alamat berkode yang tampil di terminal. Jangan bagikan alamat itu. Tutup
  dengan Ctrl+C. Pilihan `--tanpa-browser` hanya menampilkan alamatnya.

### Ucapan per kata (opsional)

Mengubah ucapan menjadi kata beserta waktunya, sebagai bahan caption. Transkripsi berjalan di
komputer sendiri dengan [whisper.cpp](https://github.com/ggml-org/whisper.cpp), program terpisah seperti FFmpeg.
Tidak ada paket Python tambahan, dan suara tidak dikirim ke mana pun.

Persiapan, satu kali saja:

1. Pasang `whisper-cli`. macOS: `brew install whisper-cpp`. Windows: ambil zip dari
   [halaman rilis](https://github.com/ggml-org/whisper.cpp/releases) dan taruh isinya, termasuk
   `whisper-cli.exe`, langsung di folder `models/` proyek ini. Linux: bangun dari sumber sesuai
   petunjuk whisper.cpp.
2. Unduh model (574 MB) ke folder `models/`. Folder ini tidak masuk GitHub.

```bash
curl -L --create-dirs -o models/ggml-large-v3-turbo-q5_0.bin https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q5_0.bin
```

```bash
# Transkripsi semua video di proyek, atau hanya V01
python studio.py transcribe output/proyek/liburan
python studio.py transcribe output/proyek/liburan V01

# Lihat kata bernomor, lalu perbaiki
python studio.py words output/proyek/liburan V01
python studio.py word output/proyek/liburan V01 5 --teks "Mercy"
python studio.py word output/proyek/liburan V01 5 --mulai 1.20 --selesai 1.55
python studio.py word output/proyek/liburan V01 7 --sampai 8 --teks "customerku"
```

- Hasilnya disimpan di `ucapan.json` di folder proyek, dengan satu versi sebelumnya di
  `ucapan.cadangan.json`. `proyek.json` tidak berubah.
- Waktu kata mengikuti video asli, jadi memotong atau memindah klip tidak perlu transkripsi
  ulang.
- `word` juga bisa memecah kata (isi `--teks` dengan beberapa kata) dan menghapus kata
  (`--teks ""`).
- Transkripsi bisa salah, terutama nama merek, nama tempat, dan bahasa daerah. Kata yang
  meragukan ditandai `? periksa`, tetapi kata lain tetap perlu dibaca sekali.
- Rekaman yang sangat pelan dianggap tanpa ucapan. Pada rekaman keras tanpa orang bicara (mesin,
  angin, musik), whisper.cpp bisa mengarang kalimat seperti "Terima kasih telah menonton".
  Hapus kata seperti itu dengan `word`.
- Transkripsi ulang dengan `--ulang` mengganti koreksi pada video tersebut. Bahasa lain dipilih
  dengan `--bahasa`, misalnya `--bahasa en`.

### Caption beranimasi (opsional)

Kata muncul saat diucapkan dan tertanam permanen di video. Bahannya kata dari bagian Ucapan.

Paling mudah dikerjakan di halaman `web`, bagian "Caption": transkripsi ucapan, perbaiki atau
tekankan kata dengan mengekliknya, lalu atur tampilannya. Gambar contoh di sampingnya diambil
dari klipmu dan sama dengan hasil pratinjau. Semua perubahannya bisa diurungkan, kecuali
transkripsi. Lewat terminal:

```bash
# Nyalakan, lalu lihat pembagian captionnya
python studio.py caption output/proyek/liburan --aktif ya

# Tekankan kata, atau mulai caption baru di kata tertentu
python studio.py word output/proyek/liburan V01 2 --tekan ya
python studio.py word output/proyek/liburan V01 6 --baru ya

# Ubah tampilan, lalu lihat hasilnya
python studio.py caption output/proyek/liburan --kata 3 --ukuran 6 --tegak 60 --warna-tekan FFD117
python studio.py preview output/proyek/liburan
```

Tampilan dan animasinya bisa dipilih di halaman `web`, lengkap dengan contoh yang bergerak, atau
lewat terminal:

```bash
# Gaya siap pakai: cahaya, redup-menyala, mesin-ketik, atau diam
python studio.py caption output/proyek/liburan --siap-pakai redup-menyala

# Atau pilih sendiri animasi caption masuk, tiap kata, dan caption keluar
python studio.py caption output/proyek/liburan --masuk pop --animasi-kata kilat --keluar naik

# Beberapa animasi bergantian (masuk,kata,keluar), paling banyak 5; "tidak" untuk mematikan
python studio.py caption output/proyek/liburan --bergantian pop,naik,merapat geser,pudar,pudar
```

- Caption masuk: `ikut-kata`, `pudar`, `pop`, `pantul`, `membesar`, `geser`, `putar`, `ketik`.
  Dengan `ketik`, hurufnya muncul satu per satu dan animasi kata tidak dipakai.
- Tiap kata: `naik`, `tanpa` (seluruh caption tampil sekaligus), `pudar`, `membesar`, `redup`
  (semua kata redup, lalu menyala saat diucapkan), `kilat`.
- Caption keluar: `merapat`, `tanpa`, `pudar`, `naik`, `mengecil`.
- `--jeda` mengatur jarak antar-caption, `--garis` tebal garis tepi hitam, dan `--warna-cahaya`
  warna cahayanya.
- Urutan animasi bergantian selalu sama setiap kali dirender. Di tiap klip, urutannya dimulai dari
  animasi yang berbeda.
- Caption mengikuti kata di video asli, jadi ikut sendiri saat klip dipotong atau dipindah. Klip
  yang dibisukan tidak diberi caption.
- `--ukuran` dan `--tegak` dalam persen tinggi video, `--mendatar` dalam persen lebar video.
  Kata yang terlalu panjang mengecil sendiri.
- `--cahaya` dan `--latar` bernilai 0 sampai 100. Latar menggelapkan pita di belakang tulisan
  agar tetap terbaca di gambar terang.
- Kata yang diucapkan sangat cepat digabung, jadi satu caption bisa berisi sampai dua kata lebih
  banyak daripada `--kata`.
- Font bawaannya [Inter](https://github.com/rsms/inter) Bold (SIL Open Font License, lihat
  `fonts/Inter-LICENSE.txt`). Font lain dipakai dengan `--font file.ttf`. Emoji belum didukung.
- Pengaturannya disimpan di `caption.json`. Mengubah kata atau tampilan membatalkan persetujuan,
  dan hanya klip yang captionnya berubah yang dirender ulang.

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
  speech.py         ucapan per kata lewat whisper.cpp, dan koreksinya
  captions.py       pengaturan caption dan pembagian katanya
  caption_ass.py    animasi caption untuk FFmpeg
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
fonts/              font caption dan lisensinya
models/             model ucapan, diunduh sendiri (tidak masuk GitHub)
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
serta file rahasia seperti `.env`. Gambar untuk dokumentasi bisa disimpan di `docs/images/`.
Simpan API key di `.env` atau environment variable, jangan di dalam kode.
