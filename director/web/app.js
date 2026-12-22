"use strict";

// Semua teks dari proyek ditampilkan lewat textContent, tidak pernah sebagai HTML.
const $ = (id) => document.getElementById(id);
let state = null;
let selected = null; // ID klip yang sedang diubah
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

function setImage(image, url) {
  if (image.getAttribute("src") !== url) image.src = url;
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
    throw error;
  }
  return data;
}

// Perintah dikirim satu per satu, agar tiap edit memakai versi terbaru.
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
    } catch (error) {
      if (error.isConflict) await refresh();
      else draw(); // kembalikan isian ke nilai yang tersimpan
      showError(error.message);
    } finally {
      clearTimeout(wait);
      document.body.classList.remove("busy");
    }
  });
  return queue;
}

const edit = (aksi, data = {}) => send("/api/edit", { aksi, data });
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
  $("analisis").disabled = $("otomatis").disabled = running;
  drawJob();
  drawClips();
  drawEditor();
  drawPreview();
  drawSettings();
  drawSources();
}

const JOB_NAMES = {
  preview: "Membuat pratinjau", render: "Merender hasil akhir",
  analyze: "Menganalisis adegan", auto: "Menyusun otomatis",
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
    const image = make("img", { alt: "", loading: "lazy", draggable: false });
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
    setImage($("gambar-mulai"), frameUrl(shot.sumber, shot.mulai));
    setImage($("gambar-selesai"), frameUrl(shot.sumber, shot.selesai));
  }
}

function drawPreview() {
  const info = state.pratinjau;
  const video = $("pratinjau");
  video.hidden = !info;
  if (info) setImage(video, `/pratinjau.mp4?v=${info.ubah}`);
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

function drawSources() {
  if (isSame("sumber", state.sumber)) return;
  $("sumber").replaceChildren(...state.sumber.map((source) => {
    const image = make("img", { alt: "", loading: "lazy" });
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
    details.append(buttons);
    return make("li", { className: "source" }, image, details);
  }));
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
    wait = setTimeout(() => setImage($(`gambar-${name}`), frameUrl(shot.sumber, time)), 120);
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
