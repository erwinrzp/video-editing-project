"use strict";

// Semua teks dari proyek ditampilkan lewat textContent, tidak pernah sebagai HTML.
const $ = (id) => document.getElementById(id);
let state = null;
let selected = null; // ID klip yang sedang diubah
let word = null; // kata caption yang sedang diperbaiki: {klip, sumber, nomor}
let dragged = null;
let timer = null;
let queue = Promise.resolve();

const seconds = (value) => Number(value).toFixed(2);
const frameUrl = (source, time) =>
  `/gambar?sumber=${encodeURIComponent(source)}&waktu=${Math.max(time, 0).toFixed(2)}`;

function make(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
}

// Browser hanya membuka enam koneksi sekaligus. Gambar diantrekan tiga-tiga, dan baru
// saat terlihat, agar tombol tidak ikut menunggu gambar.
const waiting = [];
let loading = 0;
const watcher = new IntersectionObserver((entries) => {
  for (const entry of entries) {
    if (!entry.isIntersecting) continue;
    watcher.unobserve(entry.target);
    waiting.push(entry.target);
  }
  loadImages();
}, { rootMargin: "200px" });

function setImage(image, url, isUrgent = false) {
  if (image.dataset.url === url) return;
  image.dataset.url = url;
  if (isUrgent) {
    waiting.unshift(image);
    loadImages();
  } else {
    watcher.observe(image);
  }
}

function loadImages() {
  while (waiting.length && loading < 3) {
    const image = waiting.shift();
    if (!image.isConnected || image.getAttribute("src") === image.dataset.url) continue;
    if (!image.onload) loading += 1; // bila masih memuat gambar lama, jatahnya dipakai lagi
    image.onload = image.onerror = () => {
      image.onload = image.onerror = null;
      loading -= 1;
      loadImages();
    };
    image.src = image.dataset.url;
  }
}

// Daftar hanya digambar ulang bila isinya berubah, agar pembaruan berkala saat ada
// pekerjaan berjalan tidak memutus klik atau seretan.
const drawn = {};
function isSame(name, ...values) {
  const content = JSON.stringify(values);
  if (drawn[name] === content) return true;
  drawn[name] = content;
  return false;
}

function showError(text) {
  $("pesan").hidden = !text;
  $("pesan").querySelector("span").textContent = text || "";
}

// --- Komunikasi dengan aplikasi di komputer ini ---

async function request(path, body) {
  const options = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  };
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error("Aplikasi tidak menjawab. Periksa apakah studio.py masih berjalan di terminal.");
  }
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(data.kesalahan || "Permintaan gagal.");
    error.isConflict = response.status === 409;
    error.fix = data.perbaikan;
    throw error;
  }
  return data;
}

// Perintah dikirim satu per satu, agar tiap edit memakai versi terbaru.
// Hasilnya {ok, notes, error}.
function send(path, body = {}) {
  queue = queue.then(async () => {
    const wait = setTimeout(() => {
      document.body.classList.add("busy");
      $("ringkasan").textContent = "Menyimpan…";
    }, 250);
    try {
      const next = await request(path, { ...body, versi: state.versi });
      showError("");
      apply(next);
      return { ok: true, notes: next.catatan };
    } catch (error) {
      if (error.isConflict) await refresh();
      else draw(); // kembalikan isian ke nilai yang tersimpan
      showError(error.message);
      return { ok: false, error };
    } finally {
      clearTimeout(wait);
      document.body.classList.remove("busy");
    }
  });
  return queue;
}

const edit = (aksi, data = {}) => send("/api/edit", { aksi, data });
const tell = (aksi, data = {}) => send("/api/cerita", { aksi, data });
const tellCaption = (aksi, data = {}) => send("/api/caption", { aksi, data });
const start = (jenis, extra = {}) => send("/api/mulai", { jenis, ...extra });

async function refresh() {
  try {
    apply(await request("/api/keadaan"));
  } catch (error) {
    showError(error.message);
  }
}

function apply(next) {
  state = next;
  draw();
  clearTimeout(timer);
  if (state.pekerjaan && state.pekerjaan.status === "berjalan") {
    timer = setTimeout(() => { queue = queue.then(refresh); }, 700);
  }
}

// --- Tampilan ---

function draw() {
  if (!state) return;
  const running = Boolean(state.pekerjaan && state.pekerjaan.status === "berjalan");
  document.title = `${state.nama} - Review storyboard`;
  $("nama").textContent = state.nama;
  $("ringkasan").textContent =
    `${state.shots.length} klip, ${seconds(state.durasi)} detik. ` +
    (state.disetujui ? "Sudah disetujui." : "Belum disetujui.");
  $("ringkasan").className = state.disetujui ? "good" : "";
  $("urungkan").disabled = !state.bisa_urungkan;
  $("buat-pratinjau").disabled = running || !state.shots.length;
  $("setujui").disabled = state.disetujui || !state.shots.length;
  $("setujui").textContent = state.disetujui ? "Sudah disetujui" : "Setujui";
  $("render").disabled = running || !state.disetujui;
  $("render").title = state.disetujui ? "" : "Setujui storyboard dulu";
  $("analisis").disabled = $("otomatis").disabled = $("minta-1").disabled =
    $("transkripsikan").disabled = running;
  drawJob();
  drawClips();
  drawEditor();
  drawPreview();
  drawSettings();
  drawCaption();
  drawSources();
  drawStory();
}

const JOB_NAMES = {
  preview: "Membuat pratinjau", render: "Merender hasil akhir",
  analyze: "Menganalisis adegan", auto: "Menyusun otomatis", ask: "Membuat permintaan 1",
  transcribe: "Mentranskripsi ucapan",
};

function drawJob() {
  const job = state.pekerjaan;
  const box = $("pekerjaan");
  box.hidden = !job || (job.status === "selesai" && !job.pesan);
  if (!job) return;
  const name = JOB_NAMES[job.jenis];
  const text = { berjalan: name, selesai: `${name}: selesai`, gagal: `${name}: gagal`,
    dihentikan: `${name}: dihentikan` }[job.status];
  const running = job.status === "berjalan";
  box.querySelector("span").textContent = job.pesan ? `${text}. ${job.pesan}` : text;
  box.querySelector("span").className = job.status === "gagal" ? "bad" : "";
  const bar = box.querySelector("progress");
  bar.hidden = !running;
  if (job.kemajuan === null) bar.removeAttribute("value"); else bar.value = job.kemajuan;
  box.querySelector("button").hidden = !running;
}

function drawClips() {
  if (dragged !== null || isSame("klip", state.shots, state.sumber, selected)) return;
  const names = Object.fromEntries(state.sumber.map((item) => [item.id, item]));
  const list = $("klip");
  const focused = document.activeElement && document.activeElement.dataset.shot;
  $("kosong").hidden = state.shots.length > 0;
  list.replaceChildren(...state.shots.map((shot, index) => {
    const source = names[shot.sumber];
    const image = make("img", { alt: "", draggable: false });
    if (source.status === "ada") setImage(image, frameUrl(shot.sumber, shot.mulai));
    const card = make("button", { type: "button", className: "card" }, image,
      make("strong", { textContent: `${index + 1}. ${shot.id}` }),
      make("span", { className: "meta note", textContent: source.nama }),
      make("span", { className: "meta",
        textContent: `${seconds(shot.selesai - shot.mulai)} dtk${shot.bisu ? ", bisu" : ""}` }));
    if (shot.catatan) card.append(make("span", { className: "meta note", textContent: shot.catatan }));
    if (source.status !== "ada") {
      card.append(make("span", { className: "bad", textContent: `Video ${source.status}` }));
    }
    card.dataset.shot = shot.id;
    card.setAttribute("aria-pressed", String(shot.id === selected));
    card.addEventListener("click", () => { selected = shot.id; draw(); });
    const item = make("li", { draggable: true }, card);
    addDragging(item, shot.id, index);
    return item;
  }));
  if (focused) {
    const again = [...list.querySelectorAll(".card")].find((card) => card.dataset.shot === focused);
    if (again) again.focus();
  }
}

function addDragging(item, id, index) {
  const clear = () => item.classList.remove("before", "after");
  const isAfter = (event) => {
    const box = item.getBoundingClientRect();
    return event.clientX > box.left + box.width / 2;
  };
  item.addEventListener("dragstart", (event) => {
    dragged = id;
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", id);
    item.classList.add("dragging");
  });
  item.addEventListener("dragend", () => {
    dragged = null;
    item.classList.remove("dragging");
    drawClips();
  });
  item.addEventListener("dragover", (event) => {
    if (dragged === null) return;
    event.preventDefault();
    clear();
    if (dragged !== id) item.classList.add(isAfter(event) ? "after" : "before");
  });
  item.addEventListener("dragleave", clear);
  item.addEventListener("drop", (event) => {
    event.preventDefault();
    clear();
    if (dragged === null || dragged === id) return;
    const from = state.shots.findIndex((shot) => shot.id === dragged);
    let to = index + (isAfter(event) ? 1 : 0);
    if (from < to) to -= 1; // klip yang diseret keluar dulu dari urutannya
    if (from !== to) edit("pindah", { id: dragged, urutan: to + 1 });
  });
}

// Isian yang sedang diketik tidak ditimpa oleh pembaruan keadaan.
function fill(id, value) {
  const field = $(id);
  if (field !== document.activeElement || field.dataset.dirty !== "ya") {
    field.value = value;
    delete field.dataset.dirty;
  }
}

function currentShot() {
  return state && state.shots.find((shot) => shot.id === selected);
}

function drawEditor() {
  const shot = currentShot();
  $("penyunting").hidden = !shot;
  if (!shot) { selected = null; return; }
  const source = state.sumber.find((item) => item.id === shot.sumber);
  const index = state.shots.indexOf(shot);
  $("judul-klip").textContent = `Klip ${index + 1}: ${shot.id}`;
  for (const id of ["mulai", "geser-mulai", "selesai", "geser-selesai"]) $(id).max = source.durasi;
  fill("mulai", shot.mulai);
  fill("geser-mulai", shot.mulai);
  fill("selesai", shot.selesai);
  fill("geser-selesai", shot.selesai);
  fill("volume", shot.volume_db);
  fill("catatan", shot.catatan);
  $("bisu").checked = shot.bisu;
  $("maju").disabled = index === 0;
  $("mundur").disabled = index === state.shots.length - 1;
  if (source.status === "ada") {
    setImage($("gambar-mulai"), frameUrl(shot.sumber, shot.mulai), true);
    setImage($("gambar-selesai"), frameUrl(shot.sumber, shot.selesai), true);
  }
}

function drawPreview() {
  const info = state.pratinjau;
  const video = $("pratinjau");
  video.hidden = !info;
  const url = info && `/pratinjau.mp4?v=${info.ubah}`;
  if (url && video.getAttribute("src") !== url) video.src = url;
  const text = !info ? "Belum ada pratinjau. Pratinjau dibuat dalam 540p agar cepat."
    : info.cocok === null ? "Pratinjau ini dari sesi sebelumnya, jadi mungkin belum memuat perubahan terakhir."
    : info.cocok ? "Pratinjau ini sesuai dengan storyboard sekarang."
    : "Storyboard sudah berubah sejak pratinjau ini dibuat.";
  $("status-pratinjau").textContent = text;
  $("status-pratinjau").className = info && info.cocok === false ? "bad" : "hint";
  const result = $("status-hasil");
  result.replaceChildren();
  if (state.hasil) {
    result.append(`Hasil render terakhir: ${new Date(state.hasil.ubah).toLocaleString("id-ID")}. `,
      make("a", { href: `/hasil.mp4?v=${state.hasil.ubah}`, target: "_blank", rel: "noopener",
        textContent: "Buka hasil" }));
  }
}

function drawSettings() {
  const settings = state.pengaturan;
  for (const [id, options, value] of [["bingkai", state.pilihan.bingkai, settings.bingkai],
    ["warna", state.pilihan.warna, settings.warna.preset]]) {
    if (!$(id).options.length) {
      $(id).append(...options.map((name) => make("option", { value: name, textContent: name })));
    }
    $(id).value = value;
  }
  fill("lebar", settings.lebar);
  fill("tinggi", settings.tinggi);
  fill("fps", settings.fps);
  fill("volume-musik", settings.musik.volume);
  fill("fade-awal", settings.fade_awal);
  fill("fade-akhir", settings.fade_akhir);
  $("volume-musik").disabled = !settings.musik.file;
  $("file-pendukung").textContent =
    `Musik: ${settings.musik.file || "tidak ada"}. LUT: ${settings.warna.lut || "tidak ada"}. ` +
    `Subtitle: ${settings.subtitle || "tidak ada"}. File ini dipilih lewat perintah set di terminal.`;
}

const CAPTION_STYLE = ["kata", "huruf", "warna", "warna_tekan", "ukuran", "tegak", "mendatar",
  "cahaya", "latar", "garis", "jeda", "tanda_baca", "aktif"];
const UNITS = { ukuran: "% tinggi", tegak: "% dari atas", mendatar: "% dari kiri", cahaya: "", latar: "",
  garis: "", jeda: " ms" };
let isMoving = false; // contoh caption berupa video, bukan gambar

function drawCaption() {
  const caption = state.caption;
  $("caption-kesalahan").textContent = caption.kesalahan || "";
  $("caption-isi").hidden = !caption.gaya;
  if (!caption.gaya) return;
  if (!$("caption-huruf").options.length) {
    $("caption-huruf").append(...caption.huruf.map((name) => make("option", { value: name, textContent: name })));
  }
  for (const name of CAPTION_STYLE) {
    const field = $(`caption-${name}`);
    const value = caption.gaya[name];
    if (field.type === "checkbox") field.checked = value;
    else fill(field.id, field.type === "color" ? `#${value.toLowerCase()}` : value);
    if (name in UNITS) $(`nilai-${name}`).textContent = field.value + UNITS[name];
  }
  $("cahaya-otomatis").checked = caption.gaya.warna_cahaya === null;
  $("warna-cahaya").disabled = caption.gaya.warna_cahaya === null;
  fill("warna-cahaya", `#${(caption.gaya.warna_cahaya || caption.gaya.warna).toLowerCase()}`);
  drawMotions(caption);
  $("font-caption").textContent =
    `Font: ${caption.font}. Font lain dipilih lewat perintah caption --font di terminal.`;
  $("transkripsi").hidden = !caption.belum.length;
  $("belum-transkripsi").textContent = `Belum ditranskripsi: ${caption.belum.join(", ")}.`;
  const found = findWord();
  if (!found) word = null;
  drawWords(caption);
  drawWordEditor(found);
  drawCaptionImage(caption, found);
}

const motions = () => {
  const { gerak, variasi } = state.caption.gaya;
  return variasi.length ? variasi : [gerak];
};
// Satu animasi berlaku untuk semua caption; lebih dari satu dipakai bergantian.
const saveMotions = (list) => tellCaption("gaya",
  { gerak: list[0], variasi: list.length > 1 ? list : [] });

function drawMotions(caption) {
  const list = motions();
  $("tambah-variasi").disabled = list.length >= caption.variasi_terbanyak;
  if (isSame("gerak", list)) return;
  if (!$("siap-pakai").children.length) {
    $("siap-pakai").append(...caption.siap_pakai.map((name) => {
      const label = name.replace("-", " ");
      const button = make("button", { type: "button", textContent: label[0].toUpperCase() + label.slice(1) });
      button.addEventListener("click", () => tellCaption("gaya", { siap_pakai: name }));
      return button;
    }));
  }
  const focused = $("gerak").contains(document.activeElement) && document.activeElement.id;
  $("gerak").replaceChildren(...list.map((motion, index) => {
    const selects = [["masuk", "Caption masuk"], ["kata", "Kata"], ["keluar", "Caption keluar"]].map(([part, label]) => {
      const select = make("select", { id: `gerak-${index}-${part}` },
        ...caption.pilihan_gerak[part].map((name) => make("option", { value: name, textContent: name.replace("-", " ") })));
      select.value = motion[part];
      select.addEventListener("change", () => saveMotions(
        motions().map((old, at) => (at === index ? { ...old, [part]: select.value } : old))));
      return make("label", {}, list.length > 1 ? `${index + 1}. ${label}` : label, select);
    });
    const remove = make("button", { type: "button", textContent: "Hapus", hidden: list.length === 1,
      ariaLabel: `Hapus variasi ${index + 1}` });
    remove.addEventListener("click", () => saveMotions(motions().filter((_, at) => at !== index)));
    return make("li", {}, ...selects, remove);
  }));
  if (focused && $(focused)) $(focused).focus();
}

// Caption dan kata yang sedang dipilih, atau null bila sudah tidak ada.
function findWord() {
  const clip = word && state.caption.klip.find((item) => item.id === word.klip && item.sumber === word.sumber);
  for (const caption of clip ? clip.caption : []) {
    const item = caption.kata.find((one) => one.nomor === word.nomor);
    if (item) return { clip, caption, item };
  }
  return null;
}

function drawWords(caption) {
  $("petunjuk-kata").hidden = !caption.klip.some((clip) => clip.caption.length);
  if (isSame("kata", caption.klip, caption.belum, word)) return;
  const list = $("daftar-caption");
  const focused = list.contains(document.activeElement) && document.activeElement.dataset.word;
  list.hidden = !caption.klip.length;
  list.replaceChildren(...caption.klip.map((clip, index) => {
    const rows = clip.caption.map((item) => make("li", {},
      make("time", { textContent: seconds(clip.awal + item.mulai) }),
      make("span", { className: "words" }, ...item.kata.map((one) => {
        const button = make("button", { type: "button", textContent: one.teks,
          className: `word${one.tekan ? " strong" : ""}${one.yakin < 0.5 ? " unsure" : ""}` });
        const target = { klip: clip.id, sumber: clip.sumber, nomor: one.nomor };
        button.dataset.word = `${clip.id} ${one.nomor}`;
        button.setAttribute("aria-pressed", String(JSON.stringify(target) === JSON.stringify(word)));
        if (one.tekan) button.title = "Ditekankan";
        button.addEventListener("click", () => {
          word = target;
          draw();
        });
        return button;
      }))));
    const empty = clip.bisu ? "Klip ini dibisukan, jadi tanpa caption."
      : caption.belum.includes(clip.sumber) ? "Belum ditranskripsi." : "Tidak ada ucapan.";
    return make("li", {}, make("h3", { textContent: `${index + 1}. ${clip.id} (${clip.sumber})` }),
      rows.length ? make("ol", {}, ...rows) : make("p", { className: "hint", textContent: empty }));
  }));
  if (focused) {
    const again = [...list.querySelectorAll(".word")].find((button) => button.dataset.word === focused);
    (again || list).focus();
  }
}

function drawWordEditor(found) {
  $("edit-kata").hidden = !found;
  if (!found) return;
  const { clip, item } = found;
  // Isian milik kata sebelumnya tidak boleh terbawa ke kata ini.
  if (!isSame("kata-dipilih", word)) {
    for (const id of ["kata-teks", "kata-mulai", "kata-selesai"]) delete $(id).dataset.dirty;
  }
  $("judul-kata").textContent = `Kata ${item.nomor} di video ${clip.sumber}`;
  fill("kata-teks", item.teks);
  fill("kata-mulai", item.mulai);
  fill("kata-selesai", item.selesai);
  $("kata-tekan").checked = item.tekan;
  $("kata-baru").checked = item.baru;
  $("putar-kata").disabled = !state.pratinjau;
  $("putar-kata").title = state.pratinjau ? "" : "Buat pratinjau dulu";
}

function drawCaptionImage(caption, found) {
  const clip = found ? found.clip : caption.klip.find((item) => item.caption.length);
  const image = $("gambar-caption");
  image.parentElement.hidden = !clip || Boolean(caption.kesalahan);
  if (image.parentElement.hidden) return;
  const item = found ? found.caption : clip.caption[0];
  const video = $("video-caption");
  video.hidden = !isMoving;
  image.hidden = isMoving;
  $("putar-contoh").setAttribute("aria-pressed", String(isMoving));
  $("putar-contoh").textContent = isMoving ? "Kembali ke gambar" : "Putar contoh gerakan";
  $("ket-gambar").textContent = caption.gaya.aktif
    ? `Tampilan di video, detik ${seconds(clip.awal + item.lihat)}`
    : "Caption belum dinyalakan, jadi tidak terlihat di video.";
  const shot = state.shots.find((one) => one.id === clip.id);
  if (isSame("gambar-caption", caption.gaya, caption.font, item, shot, state.pengaturan, isMoving)) return;
  if (isMoving) {
    // Sampai caption berikutnya, agar pergantiannya ikut terlihat.
    const next = clip.caption[clip.caption.indexOf(item) + 1] || item;
    const from = Math.max(item.mulai - 0.3, 0);
    const to = Math.min(next.selesai + 0.3, from + 6, shot.selesai - shot.mulai);
    video.src = `/caption.mp4?klip=${encodeURIComponent(clip.id)}&mulai=${from.toFixed(3)}` +
      `&selesai=${to.toFixed(3)}&v=${state.versi}`;
    return;
  }
  video.removeAttribute("src");
  video.load();
  setImage(image, `/caption.jpg?klip=${encodeURIComponent(clip.id)}&waktu=${item.lihat.toFixed(3)}` +
    `&v=${state.versi}`, true);
}

function drawSources() {
  const notes = state.cerita.catatan || {};
  if (isSame("sumber", state.sumber, notes)) return;
  $("sumber").replaceChildren(...state.sumber.map((source) => {
    const image = make("img", { alt: "" });
    const isReady = source.status === "ada";
    if (isReady) setImage(image, frameUrl(source.id, source.durasi / 2));
    const details = make("div", {}, make("strong", { textContent: `${source.id} ${source.nama}` }),
      make("span", { className: "meta", textContent: `${seconds(source.durasi)} detik` }));
    if (!isReady) {
      details.append(make("span", { className: "bad",
        textContent: `Video ${source.status}. Tunjuk lokasinya dengan perintah relink di terminal.` }));
    }
    const add = (text, data) => {
      const button = make("button", { type: "button", textContent: text, disabled: !isReady });
      button.addEventListener("click", () => edit("tambah", { sumber: source.id, ...data }));
      return button;
    };
    const buttons = make("div", { className: "scenes" }, add("Tambah seluruh video", {}));
    for (const scene of source.adegan || []) {
      buttons.append(add(`${scene.label}: ${seconds(scene.selesai - scene.mulai)} dtk, nilai ${scene.nilai}`,
        { mulai: scene.mulai, selesai: Math.min(scene.selesai, source.durasi) }));
    }
    details.append(buttons, ...noteFields(source, notes[source.id] || { teks: "", ucapan: 0 }));
    return make("li", { className: "source" }, image, details);
  }));
}

function noteFields(source, note) {
  const text = make("input", { type: "text", maxLength: 500, value: note.teks,
    placeholder: "siapa, di mana, atau apa yang dibicarakan" });
  text.addEventListener("change", () => tell("catatan", { sumber: source.id, teks: text.value }));
  const file = make("input", { type: "file", accept: ".srt,.vtt" });
  file.addEventListener("change", async () => {
    if (file.files.length) {
      const content = await file.files[0].text();
      tell("catatan", { sumber: source.id, ucapan: content || " tidak terbaca " });
    }
  });
  const fields = [make("label", {}, "Catatan untuk AI", text),
    make("label", {}, note.ucapan ? `Ucapan: ${note.ucapan} baris. Ganti file .srt atau .vtt`
      : "Ucapan dari file .srt atau .vtt (opsional)", file)];
  if (note.ucapan) {
    const clear = make("button", { type: "button", textContent: "Hapus ucapan" });
    clear.addEventListener("click", () => tell("catatan", { sumber: source.id, ucapan: "" }));
    fields.push(make("div", { className: "row" }, clear));
  }
  return [make("details", { open: Boolean(note.teks || note.ucapan) },
    make("summary", { textContent: "Keterangan untuk AI" }), ...fields)];
}

function drawStory() {
  const story = state.cerita;
  $("cerita-kesalahan").textContent = story.kesalahan || "";
  $("cerita-isi").hidden = Boolean(story.kesalahan);
  if (story.kesalahan) return;
  drawScenePicker(story);
  const [first, second] = story.permintaan;
  $("kiriman-1").hidden = !first;
  $("tempel").hidden = !first;
  $("teks-1").value = first || "";
  $("teks-2").value = second || "";
  $("kiriman-2").hidden = !second;
  $("folder-permintaan").textContent = story.folder;
  $("minta-1").textContent = first ? "Buat ulang permintaan 1" : "Buat permintaan 1";
  $("label-jawaban").textContent =
    `Tempel jawaban AI untuk permintaan ${second ? "2 (atau 1 bila diulang)" : "1"} di sini`;
  if (!isSame("lembar", story.lembar)) {
    $("lembar").replaceChildren(...story.lembar.map(([name, changed]) => {
      const url = `/lembar/${name}?v=${changed}`;
      return make("a", { href: url, download: name }, make("img", { src: url, alt: `Lembar kontak ${name}` }),
        `Unduh ${name}`);
    }));
  }
  $("langkah-2").hidden = !story.temuan;
  if (story.temuan && !isSame("temuan", story.temuan, story.pilihan)) drawFindings(story);
}

function drawScenePicker(story) {
  const scenes = state.sumber.filter((source) => source.status === "ada")
    .flatMap((source) => (source.adegan || []).map((scene) => ({ ...scene, sumber: source.id })));
  $("cerita-petunjuk").textContent = scenes.length
    ? "Hilangkan centang pada adegan yang tidak boleh dikirim, misalnya yang memuat wajah atau plat nomor."
    : "Tekan Analisis adegan dulu bila ingin memilih adegan yang boleh dikirim.";
  if (isSame("adegan", scenes, story.dicoret)) return;
  $("pilih-adegan").replaceChildren(...scenes.map((scene) => {
    const box = make("input", { type: "checkbox", checked: !story.dicoret.includes(scene.label),
      value: scene.label });
    const image = make("img", { alt: "" });
    setImage(image, frameUrl(scene.sumber, scene.gambar));
    return make("label", {}, image,
      make("span", {}, box, scene.label));
  }));
}

function drawFindings(story) {
  const found = story.temuan;
  const choice = story.pilihan;
  $("saran-jenis").textContent =
    `Saran AI: ${found.jenis} (keyakinan ${found.keyakinan}). ${found.alasan_jenis}`;
  $("kurang").replaceChildren(...found.kurang.map((text) => make("li", { textContent: `Kurang: ${text}` })));
  const picked = choice ? Math.max(found.gaya.findIndex((style) => style.nama === choice.gaya.nama), 0) : 0;
  $("gaya").replaceChildren(make("legend", { textContent: "Gaya" }), ...found.gaya.map((style, index) => {
    const radio = make("input", { type: "radio", name: "gaya", value: index + 1, checked: index === picked });
    radio.addEventListener("change", () => { $("durasi-cerita").value = style.durasi; });
    return make("label", {}, radio, `${style.nama}: ${style.tempo} dtk per klip, warna ${style.warna}, ` +
      `total ${style.durasi} dtk, musik ${style.musik || "bebas"}`);
  }));
  $("jenis").replaceChildren(...story.jenis.map((name) => make("option", { value: name, textContent: name })));
  $("jenis").value = choice ? choice.jenis : found.jenis;
  $("durasi-cerita").value = choice ? choice.durasi : found.gaya[0].durasi;
  $("arahan").value = choice ? choice.arahan : "";
  $("boleh-ulang").checked = Boolean(choice && choice.boleh_ulang);
}

// --- Tombol dan isian ---

function onChange(id, action) {
  const field = $(id);
  field.addEventListener("input", () => { field.dataset.dirty = "ya"; });
  field.addEventListener("change", () => {
    delete field.dataset.dirty;
    action(field);
  });
}

// Isian kosong dikirim sebagai null, lalu ditolak dengan pesan dari aplikasi.
const number = (field) => (field.value === "" ? null : Number(field.value));

for (const name of ["mulai", "selesai"]) {
  const save = (field) => {
    const shot = currentShot();
    if (shot) edit("klip", { id: shot.id, [name]: number(field) });
  };
  onChange(name, save);
  onChange(`geser-${name}`, save);
  let wait = null;
  $(`geser-${name}`).addEventListener("input", (event) => {
    const shot = currentShot();
    const time = Number(event.target.value);
    $(name).value = time;
    clearTimeout(wait);
    wait = setTimeout(() => setImage($(`gambar-${name}`), frameUrl(shot.sumber, time), true), 120);
  });
}
onChange("volume", (field) => edit("klip", { id: selected, volume_db: number(field) }));
onChange("catatan", (field) => edit("klip", { id: selected, catatan: field.value }));
$("bisu").addEventListener("change", (event) => edit("klip", { id: selected, bisu: event.target.checked }));

const SETTINGS = { lebar: "lebar", tinggi: "tinggi", fps: "fps", "volume-musik": "volume_musik",
  "fade-awal": "fade_awal", "fade-akhir": "fade_akhir" };
for (const [id, name] of Object.entries(SETTINGS)) {
  onChange(id, (field) => edit("pengaturan", { [name]: number(field) }));
}
for (const id of ["bingkai", "warna"]) {
  $(id).addEventListener("change", (event) => edit("pengaturan", { [id]: event.target.value }));
}

for (const name of CAPTION_STYLE) {
  onChange(`caption-${name}`, (field) => tellCaption("gaya", {
    [name]: field.type === "checkbox" ? field.checked
      : field.type === "color" ? field.value.slice(1).toUpperCase()
      : field.tagName === "SELECT" ? field.value : number(field),
  }));
  if (name in UNITS) {
    $(`caption-${name}`).addEventListener("input", (event) => {
      $(`nilai-${name}`).textContent = event.target.value + UNITS[name];
    });
  }
}
const saveGlow = () => tellCaption("gaya", {
  warna_cahaya: $("cahaya-otomatis").checked ? null : $("warna-cahaya").value.slice(1).toUpperCase(),
});
onChange("warna-cahaya", saveGlow);
$("cahaya-otomatis").addEventListener("change", saveGlow);
$("tambah-variasi").addEventListener("click", () => saveMotions([...motions(), motions().at(-1)]));
$("putar-contoh").addEventListener("click", () => {
  isMoving = !isMoving;
  draw();
});
const editWord = (data) => word && tellCaption("kata", { sumber: word.sumber, nomor: word.nomor, ...data });
onChange("kata-teks", (field) => {
  if (field.value.trim()) editWord({ teks: field.value });
  else draw(); // menghapus kata hanya lewat tombolnya
});
onChange("kata-mulai", (field) => editWord({ mulai: number(field) }));
onChange("kata-selesai", (field) => editWord({ selesai: number(field) }));
$("kata-tekan").addEventListener("change", (event) => editWord({ tekan: event.target.checked }));
$("kata-baru").addEventListener("change", (event) => editWord({ baru: event.target.checked }));
$("hapus-kata").addEventListener("click", async () => {
  // Kata berikutnya memakai nomor yang sama, jadi pilihannya dilepas dulu.
  const result = editWord({ teks: "" });
  word = null;
  await result;
  $("daftar-caption").focus();
});
$("putar-kata").addEventListener("click", () => {
  const { clip, caption } = findWord();
  const video = $("pratinjau");
  video.currentTime = Math.max(clip.awal + caption.mulai - 0.3, 0);
  video.play();
  video.scrollIntoView({ block: "center" });
});
$("transkripsikan").addEventListener("click", () => start("transcribe", { bahasa: $("bahasa").value }));

const step = (by) => {
  const index = state.shots.findIndex((shot) => shot.id === selected);
  edit("pindah", { id: selected, urutan: index + 1 + by });
};
$("maju").addEventListener("click", () => step(-1));
$("mundur").addEventListener("click", () => step(1));
$("buang").addEventListener("click", () => edit("buang", { id: selected }));
$("urungkan").addEventListener("click", () => edit("urungkan"));
$("setujui").addEventListener("click", () => edit("setujui"));
$("buat-pratinjau").addEventListener("click", () => start("preview"));
$("analisis").addEventListener("click", () => start("analyze"));
$("otomatis").addEventListener("click", () => start("auto", { durasi: number($("target")) }));
$("minta-1").addEventListener("click", () => start("ask", {
  coret: [...$("pilih-adegan").querySelectorAll("input:not(:checked)")].map((box) => box.value),
}));
$("minta-2").addEventListener("click", () => tell("gaya", {
  gaya: Number($("gaya").querySelector("input:checked").value), jenis: $("jenis").value,
  durasi: number($("durasi-cerita")), arahan: $("arahan").value, boleh_ulang: $("boleh-ulang").checked,
}));
$("kirim-jawaban").addEventListener("click", async () => {
  const clips = JSON.stringify(state.shots);
  const result = await tell("jawaban", { teks: $("jawaban").value });
  $("perbaikan").hidden = result.ok || !result.error.fix;
  $("teks-perbaikan").value = (!result.ok && result.error.fix) || "";
  $("hasil-jawaban").textContent = "";
  if (!result.ok) return;
  $("jawaban").value = "";
  $("hasil-jawaban").textContent = [JSON.stringify(state.shots) === clips
    ? "Jawaban diterima." : "Storyboard sudah diganti dengan susunan AI. Tekan Urungkan untuk kembali.",
    ...result.notes].join("\n");
});
for (const button of document.querySelectorAll("[data-copy]")) {
  const label = button.textContent;
  button.addEventListener("click", async () => {
    const field = $(button.dataset.copy);
    field.select();
    try {
      await navigator.clipboard.writeText(field.value);
      button.textContent = "Tersalin";
    } catch {
      button.textContent = "Tekan Ctrl+C untuk menyalin";
    }
    setTimeout(() => { button.textContent = label; }, 2000);
  });
}
$("render").addEventListener("click", () => {
  if (state.hasil && !confirm("Hasil render sebelumnya akan diganti. Lanjutkan?")) return;
  start("render", { timpa: Boolean(state.hasil) });
});
$("pekerjaan").querySelector("button").addEventListener("click", () => {
  // Tidak lewat antrean, agar bisa dihentikan kapan saja.
  request("/api/hentikan", {}).then(apply, (error) => showError(error.message));
});
$("pesan").querySelector("button").addEventListener("click", () => showError(""));
window.addEventListener("focus", () => { queue = queue.then(refresh); });
refresh();
