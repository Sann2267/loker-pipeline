"""Flyers the owner sends to the bot by hand (2026-12-13).

An employer offers a vacancy and sends only the flyer. The owner forwards the
images to the bot (an album, or one by one; "as File" keeps small print sharp),
optionally with a caption holding the source link and notes. Then:

  0. dup check BEFORE anything is processed: every image against earlier manual
     flyers and every cached Instagram flyer (sha256 and a 64-bit dHash, so a
     re-saved or re-compressed copy still matches); a hit asks the owner first.
  1. OCR (loker-search/scripts/manual_flyer_ocr.py), then the OCR text against
     the scraped posts' OCR text (a cropped copy defeats the hash, not the words).
  2. clean, text model:   python -m src clean --input ... --no-vision
  3. clean, vision model: python -m src clean --input ... --vision
     The vision result is the draft; the text one stands in when vision gave nothing.
  4. the draft against the WHOLE portal list read fresh (portal-autofill/
     scripts/manual_flyer.py dedup), and portal's own preview, then one message
     with ✅ Publish / ✏️ Edit / ❌ Batal. Publishing checks portal again first.

Edits are plain sentences ("untuk packing pendidikan tidak perlu, non pendidikan
pun bisa asal bisa packing"), as a reply to the draft or after ✏️. A model turns
one into small operations on named fields of named positions -- never a rewrite --
they are checked here (the item to remove must exist, values must be portal's
options, a phone number or link must come from the owner or the flyer), shown as
before -> after, and applied only on ✅. After publishing, an edit goes to the
live listing as well. An unclear instruction gets a question, not a guess.

The listener (autopilot.py listen) owns state/flyer/open.json, editing.json and
the req/ files; the runner (loker-flyer.service: python flyer.py run) owns each
job.json once it is sealed, so the two never write the same file.
"""
from __future__ import annotations

import datetime as dt
import difflib
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASE = HERE.parent
LS, KA = BASE / "loker-search", BASE / "portal-autofill"
FLY = HERE / "state" / "flyer"
MANUAL = LS / "data" / "manual"           # <job>/processed.json, text/, vision/
DRAFTS = MANUAL / "clean"                 # <job>/Manual/debug.json: the draft portal reads
IMG_CACHE = LS / "data" / "ocr" / "images"
WIB = dt.timezone(dt.timedelta(hours=7), "WIB")

SEAL_S = 20             # an album is complete when no image came for this long (or /selesai)
MAX_IMAGES = 10         # the clean reads up to 10 slides (settings.yaml max_images)
EDIT_WINDOW_S = 1800    # after ✏️, texts are edit instructions for this long (or until ✅/❌, /batal)
DHASH_MAX = 6           # bits of 64: the same flyer re-saved stays well under; different flyers are 20+
TEXT_SIM = 0.6          # word overlap of two OCR texts that makes them the same flyer
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
EDIT_MODELS = ("openai/gpt-oss-120b", "openai/gpt-oss-20b")
WAITING = ("open", "dup_wait", "draft", "edit_wait", "published", "cancelled", "failed")

LIST_FIELDS = ("persyaratan", "tugas", "benefit", "lokasi", "kontak", "berkas", "informasi_tambahan")
SCALAR_FIELDS = ("judul_pekerjaan", "perusahaan", "pendidikan", "pengalaman", "tipe_pekerjaan", "gaji_min",
                 "gaji_max", "deadline", "domisili", "no_telepon", "email", "sumber_url", "pic_name")
EDUCATION = ("SMP", "SMA/SMK", "D3", "S1", "S2", "S3")
EXPERIENCE = ("Tidak Berpengalaman", "Fresh Graduate", "Kurang dari 1 Tahun", "1-3 Tahun", "3-5 Tahun",
              "Lebih dari 5 Tahun")
JOB_TYPES = ("Penuh Waktu", "Kontrak", "Magang", "Freelance")
_URL = re.compile(r"https?://\S+")


def now() -> float:
    return time.time()


def _load(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _save(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def job_path(job_id: str) -> Path:
    return FLY / job_id / "job.json"


def load_job(job_id: str) -> dict:
    return _load(job_path(job_id), {})


def save_job(job: dict) -> None:
    _save(job_path(job["id"]), job)


def jobs() -> list[dict]:
    return [j for j in (_load(p, None) for p in sorted(FLY.glob("*/job.json"))) if j]


def _send(tg, text: str, buttons: list[tuple[str, str]] | None = None) -> int | None:
    params = {"chat_id": tg.chat, "text": text[:4000], "disable_web_page_preview": "true"}
    if buttons:
        params["reply_markup"] = json.dumps({"inline_keyboard": [[{"text": t, "callback_data": d}]
                                                                 for t, d in buttons]})
    try:
        return tg._call("sendMessage", **params)["result"]["message_id"]
    except Exception:
        return tg.send(text)


def _quiet(tg, method: str, **params) -> None:
    try:
        tg._call(method, chat_id=tg.chat, **params)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# listener side: fast, no AI, no heavy work
# ---------------------------------------------------------------------------

def is_image(m: dict) -> bool:
    return bool(m.get("photo")) or str((m.get("document") or {}).get("mime_type", "")).startswith("image/")


def collecting() -> bool:
    return (FLY / "open.json").is_file()


def _download(tg, file_id: str) -> bytes:
    path = tg._call("getFile", file_id=file_id)["result"]["file_path"]
    with urllib.request.urlopen(f"https://api.telegram.org/file/bot{tg.token}/{path}", timeout=60) as r:
        return r.read()


def receive(tg, msgs: list[dict]) -> bool:
    """File the owner's images into the open job (made on the first). True when one was taken."""
    got = False
    for m in msgs:
        if str(m.get("chat", {}).get("id")) != str(tg.chat) or not (m.get("photo") or m.get("document")):
            continue
        if not is_image(m):
            tg.send("Hmm, aku cuma bisa baca flyer berupa gambar (foto, atau file JPG/PNG), ya.")
            continue
        op = _load(FLY / "open.json", None)
        if op is None:
            job_id = f"f{dt.datetime.now(WIB):%m%d-%H%M%S}"
            op = {"job": job_id, "last": now()}
            save_job({"id": job_id, "status": "open", "created": dt.datetime.now(WIB).isoformat(timespec="seconds"),
                      "images": [], "caption": "", "msgs": [], "warned_max": False})
        job = load_job(op["job"])
        if m.get("caption"):
            job["caption"] = (job["caption"] + "\n" + m["caption"]).strip()
        if len(job["images"]) >= MAX_IMAGES:
            if not job["warned_max"]:
                tg.send(f"⚠️ Maksimal {MAX_IMAGES} gambar per flyer; gambar berikutnya aku lewati.")
                job["warned_max"] = True
            save_job(job)
            continue
        doc = m.get("document") or {}
        file_id = m["photo"][-1]["file_id"] if m.get("photo") else doc["file_id"]
        ext = ".png" if "png" in str(doc.get("mime_type", "")) else ".jpg"
        name = f"img-{len(job['images']) + 1:02d}{ext}"
        try:
            (FLY / job["id"] / name).write_bytes(_download(tg, file_id))
        except Exception as exc:
            tg.send(f"Ehh, satu gambar gagal aku unduh ({type(exc).__name__}). Kirim ulang gambar itu, ya.")
            continue
        job["images"].append(name)
        job["msgs"].append(m.get("message_id"))
        save_job(job)
        op["last"] = now()
        _save(FLY / "open.json", op)
        got = True
    return got


def seal(tg, start, force: bool = False) -> bool:
    """Close the open job once SEAL_S passed without a new image; the runner takes it from there."""
    op = _load(FLY / "open.json", None)
    if op is None or (not force and now() - op.get("last", 0) < SEAL_S):
        return False
    job = load_job(op["job"])
    (FLY / "open.json").unlink(missing_ok=True)
    if not job.get("images"):
        return False
    job["status"] = "new"
    job["msgs"].append(_send(tg, f"📥 {len(job['images'])} gambar diterima (flyer {job['id']}). "
                                 "Aku cek dulu apakah lowongan ini sudah pernah ada, baru diproses, ya."))
    save_job(job)
    start()
    return True


def _request(job_id: str, action: str, **extra) -> None:
    box = FLY / job_id / "req"
    box.mkdir(parents=True, exist_ok=True)
    tmp = box / f"{time.time_ns()}.tmp"
    tmp.write_text(json.dumps({"action": action, **extra}, ensure_ascii=False), encoding="utf-8")
    tmp.replace(tmp.with_suffix(".json"))


def on_text(tg, m: dict, start) -> bool:
    """The owner's text, when it belongs to a flyer; False hands it to the assistant's chat."""
    text = (m.get("text") or "").strip()
    cmd = text.split()[0].lower().split("@")[0] if text else ""
    editing = _load(FLY / "editing.json", None)
    if cmd == "/selesai":
        if not seal(tg, start, force=True):
            tg.send("Belum ada flyer yang sedang aku kumpulkan. Kirim gambarnya dulu, ya.")
        return True
    if cmd == "/batal":
        if editing:
            (FLY / "editing.json").unlink(missing_ok=True)
            tg.send("✏️ Mode edit selesai.")
            return True
        op = _load(FLY / "open.json", None)
        if op:
            (FLY / "open.json").unlink(missing_ok=True)
            job = load_job(op["job"])
            job["status"] = "cancelled"
            save_job(job)
            tg.send("❌ Pengumpulan flyer dibatalkan.")
            return True
        return False
    if cmd == "/flyer":
        rows = [f"{j['id']}: {STATUS_TEXT.get(j['status'], j['status'])}"
                + (f" · {', '.join(j.get('titles', [])[:3])}" if j.get("titles") else "") for j in jobs()[-10:]]
        tg.send("🗂️ Flyer terakhir:\n" + "\n".join(rows) if rows else "Belum ada flyer yang dikirim.")
        return True
    if cmd.startswith("/"):
        return False
    target = None
    reply = (m.get("reply_to_message") or {}).get("message_id")
    if reply:
        target = next((j for j in reversed(jobs()) if reply in j.get("msgs", [])), None)
    if target is None and editing and editing.get("until", 0) > now():
        target = load_job(editing["job"]) or None
    if target is None:
        return False
    if target.get("status") not in ("draft", "published", "edit_wait"):
        tg.send(f"Flyer {target['id']} sedang {STATUS_TEXT.get(target.get('status'), target.get('status'))}; "
                "edit bisa setelah draftnya muncul, ya.")
        return True
    _request(target["id"], "edit", text=text)
    tg.send("✏️ Oke, aku pahami dulu perintahnya...")
    start()
    return True


def on_callback(tg, cq: dict, start) -> bool:
    data = cq.get("data") or ""
    if not data.startswith("fl:"):
        return False
    if str(cq.get("message", {}).get("chat", {}).get("id")) != str(tg.chat):
        return True
    _, job_id, tok, act = (data.split(":") + ["", "", ""])[:4]
    job = load_job(job_id)
    mid = cq.get("message", {}).get("message_id")
    if not job or (job.get("ask") or {}).get("id") != tok:
        _quiet(tg, "answerCallbackQuery", callback_query_id=cq["id"], text="Tombol ini sudah kedaluwarsa.")
        _quiet(tg, "editMessageReplyMarkup", message_id=mid)
        return True
    if act == "edit":       # the draft keeps its buttons: Publish stays there if the owner changes their mind
        _save(FLY / "editing.json", {"job": job_id, "until": now() + EDIT_WINDOW_S})
        _quiet(tg, "answerCallbackQuery", callback_query_id=cq["id"])
        tg.send(f"✏️ Tulis perubahannya untuk flyer {job_id}, misalnya:\n"
                "\"untuk packing pendidikan tidak perlu dicantumkan, non pendidikan pun bisa asal bisa packing\"\n"
                "Sebut nama posisinya kalau perubahannya hanya untuk satu posisi. /batal untuk selesai.")
        return True
    _quiet(tg, "editMessageReplyMarkup", message_id=mid)
    if act in ("ok", "no"):
        (FLY / "editing.json").unlink(missing_ok=True)
    label = {"go": "▶️ Lanjut diproses", "stop": "❌ Dibatalkan", "pub": "🚀 Publish dimulai",
             "pubf": "🚀 Publish (termasuk yang dobel)", "ok": "✅ Perubahan diterapkan", "no": "❌ Perubahan dibatalkan"}
    _quiet(tg, "answerCallbackQuery", callback_query_id=cq["id"], text=label.get(act, "Oke"))
    _request(job_id, act)
    start()
    return True


def pending() -> bool:
    """A job the runner should move (the tick restarts a runner that died)."""
    return any(j.get("status") not in WAITING or any((FLY / j["id"] / "req").glob("*.json")) for j in jobs())


# ---------------------------------------------------------------------------
# duplicate checks before processing
# ---------------------------------------------------------------------------

def dhash(path: Path) -> int | None:
    try:
        from PIL import Image
        with Image.open(path) as im:
            im.draft("L", (64, 64))
            px = list(im.convert("L").resize((9, 8)).tobytes())
    except Exception:
        return None
    bits = 0
    for r in range(8):
        for c in range(8):
            bits = (bits << 1) | (px[r * 9 + c] > px[r * 9 + c + 1])
    return bits


def fingerprint(path: Path) -> dict:
    return {"sha": hashlib.sha256(path.read_bytes()).hexdigest(), "dh": dhash(path)}


def same_image(a: dict, b: dict) -> bool:
    if a.get("sha") and a["sha"] == b.get("sha"):
        return True
    return a.get("dh") is not None and b.get("dh") is not None and bin(a["dh"] ^ b["dh"]).count("1") <= DHASH_MAX


def ig_index() -> dict[str, dict]:
    """{cache file name: fingerprint} of every cached Instagram flyer, updated incrementally."""
    path = FLY / "ig-index.json"
    index = _load(path, {})
    names = {p.name for p in IMG_CACHE.glob("*.img")} if IMG_CACHE.is_dir() else set()
    for gone in set(index) - names:
        index.pop(gone)
    for name in sorted(names - set(index)):
        index[name] = fingerprint(IMG_CACHE / name)
    _save(path, index)
    return index


def ig_posts() -> dict[str, dict]:
    """{cache file name: the scraped post it belongs to}, from data/processed."""
    out: dict[str, dict] = {}
    for f in sorted((LS / "data" / "processed").glob("*/*.json")):
        for r in _load(f, {}).get("records") or []:
            post = {"url": r.get("post_url"), "account": r.get("account_username"), "date": f.parent.name,
                    "company": r.get("company_name"), "ocr": r.get("image_ocr_text") or ""}
            for url in r.get("image_urls") or []:
                out[f"{hashlib.sha256(url.encode('utf-8')).hexdigest()[:24]}.img"] = post
    return out


def portal_titles(post_url: str | None) -> list[str]:
    m = re.search(r"/(?:p|reel|tv)/([A-Za-z0-9_-]+)", post_url or "")
    if not m:
        return []
    return [r.get("title") or "" for r in _load(KA / "out" / "posted-on-site.json", [])
            if m.group(1) in (r.get("source_url") or "")]


def image_hits(job: dict, others: list[dict], ig: dict[str, dict], posts: dict[str, dict]) -> list[str]:
    """Lines naming every earlier flyer one of this job's images is."""
    lines, seen = [], set()
    for i, fp in enumerate(job["hashes"], 1):
        for o in others:
            for ofp in o.get("hashes", []):
                if same_image(fp, ofp) and (o["id"], i) not in seen:
                    seen.add((o["id"], i))
                    lines.append(f"• Gambar {i} = flyer manual {o['id']} ({STATUS_TEXT.get(o['status'], o['status'])}"
                                 + (f": {', '.join(o.get('titles', [])[:4])}" if o.get("titles") else "") + ")")
        for name, ifp in ig.items():
            if same_image(fp, ifp) and name not in seen:
                seen.add(name)
                post = posts.get(name, {})
                titles = portal_titles(post.get("url"))
                lines.append(f"• Gambar {i} = post IG {post.get('url') or '(post tidak diketahui)'}"
                             + (f" @{post['account']}" if post.get("account") else "")
                             + (f" ({post['date']})" if post.get("date") else "")
                             + (f" — sudah di portal: {', '.join(titles[:4])}" if titles else " — belum ada di portal"))
    return lines[:8]


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]{3,}", (text or "").lower()))


def text_hits(ocr: str, job_id: str, posts: dict[str, dict]) -> list[str]:
    mine = _words(ocr)
    if len(mine) < 15:
        return []
    lines, seen = [], set()
    candidates = [(p.get("url"), p) for p in posts.values()]
    for o in jobs():
        if o["id"] != job_id and o.get("ocr"):
            candidates.append((f"flyer manual {o['id']}", {"ocr": o["ocr"], "titles": o.get("titles")}))
    for label, p in candidates:
        if label in seen:
            continue
        theirs = _words(p.get("ocr", ""))
        if len(theirs) < 15:
            continue
        sim = len(mine & theirs) / len(mine | theirs)
        if sim >= TEXT_SIM:
            seen.add(label)
            titles = p.get("titles") or portal_titles(label)
            lines.append(f"• Teks flyer {sim:.0%} sama dengan {label}"
                         + (f" — sudah di portal: {', '.join(titles[:4])}" if titles else ""))
    return lines[:8]


# ---------------------------------------------------------------------------
# edits: one sentence -> checked operations
# ---------------------------------------------------------------------------

EDIT_PROMPT = f"""Kamu membantu mengedit draft lowongan kerja sebelum/sesudah tayang di portal.example. Pemberi kerja \
meminta perubahan; pemilik meneruskannya sebagai instruksi. Ubah draft PERSIS sesuai instruksi, tidak lebih.

Balas HANYA JSON: {{"pertanyaan": null atau string, "ringkasan": string, "ops": [{{"posisi": nomor atau "semua", \
"field": string, "aksi": "ubah"|"tambah"|"hapus"|"ganti", "lama": string atau null, "baru": nilai atau null}}]}}

Aturan:
- Jangan merapikan, menulis ulang, atau "memperbaiki" bagian yang tidak disebut instruksi.
- Posisi ditentukan dari nama posisi di instruksi, dicocokkan dengan judul_pekerjaan (boleh sinonim/singkatan: \
"packing" = "Staff Packing" / "Packer"). Kalau instruksi untuk perusahaan atau semua posisi, pakai "semua". Kalau \
nama posisi tidak cocok dengan satu pun, atau cocok dengan lebih dari satu dan tidak jelas yang mana, JANGAN menebak: \
ops kosong dan isi "pertanyaan" (bahasa Indonesia, singkat).
- Field daftar: {", ".join(LIST_FIELDS)}. aksi "tambah" (baru = item), "hapus" (lama = item yang ada, disalin \
PERSIS), "ganti" (lama = item yang ada disalin persis, baru = item pengganti), "ubah" (baru = seluruh daftar baru).
- Field tunggal (aksi "ubah"): {", ".join(SCALAR_FIELDS)}.
- pendidikan hanya {" / ".join(EDUCATION)}. portal tidak punya pilihan "tanpa pendidikan": kalau pendidikan tidak \
diperlukan / semua jenjang boleh, ubah pendidikan ke "SMP" (pilihan terendah), hapus item persyaratan yang menyebut \
minimal pendidikan, dan tambahkan satu item persyaratan berisi keterangan dari instruksi (mis. "Terbuka untuk semua \
latar belakang pendidikan, yang penting bisa packing").
- pengalaman hanya {" / ".join(EXPERIENCE)}. tipe_pekerjaan hanya {" / ".join(JOB_TYPES)}.
- gaji_min/gaji_max angka rupiah (3500000). deadline DD-MM-YYYY. domisili "Kota, Provinsi".
- no_telepon, email, sumber_url: hanya yang tertulis di instruksi atau teks flyer; jangan mengarang.
- Item ditulis bahasa Indonesia, singkat seperti item lain, huruf awal kapital, tanpa nomor/bullet.
- Kalau teks itu bukan permintaan perubahan lowongan, ops kosong dan "pertanyaan" berisi klarifikasi."""


def _groq(messages: list[dict]) -> dict:
    from assistant import groq_key
    key, last = groq_key(BASE), ""
    for model in EDIT_MODELS:
        body = {"model": model, "messages": messages, "temperature": 0.1, "max_tokens": 2000,
                "response_format": {"type": "json_object"}}
        req = urllib.request.Request(GROQ_URL, data=json.dumps(body).encode(), headers={
            "Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "loker-autopilot/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                content = json.load(r)["choices"][0]["message"].get("content") or "{}"
            out = json.loads(content)
            return out if isinstance(out, dict) else {}
        except urllib.error.HTTPError as exc:
            last = f"{model}: HTTP {exc.code}"
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as exc:
            last = f"{model}: {type(exc).__name__}"
    raise RuntimeError(f"model edit tidak bisa dipakai ({last})")


def _digits(text: str) -> str:
    d = re.sub(r"\D", "", text or "")
    return "0" + d[2:] if d.startswith("62") else d


def _closest(item: str, items: list[str]) -> str | None:
    if item in items:
        return item
    low = {i.lower().strip(): i for i in items}
    if item.lower().strip() in low:
        return low[item.lower().strip()]
    best = difflib.get_close_matches(item, items, n=1, cutoff=0.75)
    return best[0] if best else None


def check_ops(raw_ops: list, records: list[dict], instruction: str, flyer_text: str) -> tuple[list[dict], list[str]]:
    """The model's operations made safe: (ops to show and apply, why others were dropped)."""
    by_index = {r.get("position_index"): r for r in records}
    ok, refused = [], []
    vouch = f"{instruction}\n{flyer_text}"
    for op in raw_ops if isinstance(raw_ops, list) else []:
        if not isinstance(op, dict):
            continue
        field, act, old, new = op.get("field"), op.get("aksi"), op.get("lama"), op.get("baru")
        targets = list(by_index) if op.get("posisi") == "semua" else [op.get("posisi")]
        for idx in targets:
            try:
                idx = int(idx)
            except (TypeError, ValueError):
                refused.append(f"posisi {op.get('posisi')!r} tidak dikenal")
                continue
            r = by_index.get(idx)
            if r is None:
                refused.append(f"posisi {idx} tidak ada")
                continue
            one = {"posisi": idx, "field": field, "aksi": act}
            if field in LIST_FIELDS:
                items = list(r.get(field) or [])
                if act == "tambah" and isinstance(new, str) and new.strip():
                    if _closest(new.strip(), items):
                        continue                       # already there
                    ok.append({**one, "baru": new.strip()})
                elif act in ("hapus", "ganti") and isinstance(old, str):
                    found = _closest(old, items)
                    if not found:
                        refused.append(f"[{idx}] {field}: item \"{old}\" tidak ada di draft")
                    elif act == "hapus":
                        ok.append({**one, "lama": found})
                    elif isinstance(new, str) and new.strip():
                        ok.append({**one, "lama": found, "baru": new.strip()})
                elif act == "ubah" and isinstance(new, list):
                    ok.append({**one, "lama": items, "baru": [str(x).strip() for x in new if str(x).strip()]})
                else:
                    refused.append(f"[{idx}] {field}: aksi {act!r} tidak bisa dipakai")
                continue
            if field not in SCALAR_FIELDS or act != "ubah":
                refused.append(f"[{idx}] field {field!r} dengan aksi {act!r} tidak bisa diubah")
                continue
            why = _bad_value(field, new, vouch)
            if why:
                refused.append(f"[{idx}] {field}: {why}")
                continue
            if new == r.get(field):
                continue
            ok.append({**one, "lama": r.get(field), "baru": new})
    return ok, refused


def _bad_value(field: str, new, vouch: str) -> str | None:
    if field == "pendidikan" and new not in EDUCATION and new is not None:
        return f"\"{new}\" bukan pilihan portal ({', '.join(EDUCATION)})"
    if field == "pengalaman" and new not in EXPERIENCE:
        return f"\"{new}\" bukan pilihan portal"
    if field == "tipe_pekerjaan" and new not in JOB_TYPES:
        return f"\"{new}\" bukan pilihan portal"
    if field in ("gaji_min", "gaji_max") and not (new is None or (isinstance(new, int) and new >= 0)):
        return f"\"{new}\" bukan angka rupiah"
    if field == "deadline":
        try:
            dt.datetime.strptime(str(new), "%d-%m-%Y")
        except ValueError:
            return f"\"{new}\" bukan tanggal DD-MM-YYYY"
    if field == "no_telepon" and (not _digits(str(new)) or _digits(str(new)) not in _digits(vouch)):
        return f"nomor {new} tidak ada di instruksi atau flyer"
    if field == "email" and str(new or "").lower() not in vouch.lower():
        return f"email {new} tidak ada di instruksi atau flyer"
    if field == "sumber_url" and (not str(new or "").startswith("http") or str(new) not in vouch):
        return "link sumber harus ditulis lengkap di instruksi (https://...)"
    if field in ("judul_pekerjaan", "perusahaan") and not str(new or "").strip():
        return "tidak boleh kosong"
    return None


def apply_ops(records: list[dict], ops: list[dict]) -> set[int]:
    by_index = {r.get("position_index"): r for r in records}
    touched = set()
    for op in ops:
        r = by_index[op["posisi"]]
        f, act = op["field"], op["aksi"]
        if f in LIST_FIELDS:
            items = list(r.get(f) or [])
            if act == "tambah":
                items.append(op["baru"])
            elif act == "hapus" and op["lama"] in items:
                items.remove(op["lama"])
            elif act == "ganti" and op["lama"] in items:
                items[items.index(op["lama"])] = op["baru"]
            elif act == "ubah":
                items = list(op["baru"])
            r[f] = items
        else:
            r[f] = op["baru"]
        touched.add(op["posisi"])
    for idx in touched:
        by_index[idx]["deskripsi"] = render_deskripsi(by_index[idx])
    return touched


def render_deskripsi(r: dict) -> str:
    """The Deskripsi field from the edited lists, by the cleaner's own template."""
    if str(LS) not in sys.path:
        sys.path.insert(0, str(LS))
    from src.cleaning.cleaner import CleanRecord
    return CleanRecord(
        sumber_url="", perusahaan=None, no_telepon=None, email=None, judul_pekerjaan=r.get("judul_pekerjaan") or "",
        pic_name=None, pengalaman=None, domisili=None, alamat=r.get("alamat"), deadline=None, kategori="",
        subkategori="", benefit=list(r.get("benefit") or []), tugas=list(r.get("tugas") or []),
        lokasi=list(r.get("lokasi") or []), kontak=list(r.get("kontak") or []), berkas=list(r.get("berkas") or []),
        informasi_tambahan=list(r.get("informasi_tambahan") or [])).deskripsi_template()


def describe_ops(ops: list[dict], records: list[dict]) -> str:
    titles = {r.get("position_index"): r.get("judul_pekerjaan") for r in records}
    lines = []
    for op in ops:
        head = f"[{op['posisi']}] {titles.get(op['posisi'])} · {op['field']}"
        if op["aksi"] == "tambah":
            lines.append(f"{head}\n   + {op['baru']}")
        elif op["aksi"] == "hapus":
            lines.append(f"{head}\n   − {op['lama']}")
        elif op["aksi"] == "ganti":
            lines.append(f"{head}\n   − {op['lama']}\n   + {op['baru']}")
        elif isinstance(op.get("baru"), list):
            lines.append(f"{head} (seluruh daftar)\n" + "\n".join(f"   − {x}" for x in op["lama"] if x not in op["baru"])
                         + "\n" + "\n".join(f"   + {x}" for x in op["baru"] if x not in op["lama"]))
        else:
            lines.append(f"{head}: {op.get('lama') or '-'} → {op['baru']}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# runner: one job at a time, each step saved, so a crash resumes where it stopped
# ---------------------------------------------------------------------------

STATUS_TEXT = {"open": "mengumpulkan gambar", "new": "antre", "dup_wait": "menunggu keputusan (mirip yang lama)",
               "prep": "disiapkan", "ocr": "tahap 1 OCR", "clean": "tahap 2-3 clean", "check": "cek portal",
               "draft": "draft, menunggu publish", "editing": "memahami edit", "edit_wait": "menunggu ✅ edit",
               "applying": "menerapkan edit", "publishing": "publish", "published": "sudah tayang",
               "cancelled": "dibatalkan", "failed": "gagal"}


class Runner:
    def __init__(self, tg, py: str, env) -> None:
        self.tg, self.py, self.env = tg, py, env

    def run(self) -> int:
        while True:
            moved = False
            for job in jobs():
                moved |= self.step(job)
            if not moved:
                return 0

    def step(self, job: dict) -> bool:
        before = job.get("status")
        try:
            self._requests(job)
            fn = getattr(self, f"do_{job['status']}", None)
            if fn:
                fn(job)
        except Exception as exc:
            job["status"] = "failed"
            job["error"] = f"{type(exc).__name__}: {exc}"
            self._msg(job, f"❗ Flyer {job['id']} gagal di tahap {STATUS_TEXT.get(before, before)}: "
                           f"{job['error'][:400]}\nFile-nya tetap di {FLY / job['id']}.")
        save_job(job)
        return job.get("status") != before

    # -- helpers ------------------------------------------------------------------
    def _msg(self, job: dict, text: str, buttons: list[tuple[str, str]] | None = None, ask: str | None = None) -> None:
        if buttons:
            job["ask"] = {"id": secrets.token_hex(3), "kind": ask}
            buttons = [(t, f"fl:{job['id']}:{job['ask']['id']}:{a}") for t, a in buttons]
        mid = _send(self.tg, text, buttons)
        if mid:
            job.setdefault("msgs", []).append(mid)

    def _board(self, job: dict, line: str) -> None:
        job.setdefault("phases", []).append(line)
        text = f"⚙️ Flyer {job['id']}\n" + "\n".join(job["phases"])
        if job.get("board"):
            try:
                self.tg._call("editMessageText", chat_id=self.tg.chat, message_id=job["board"], text=text)
                return
            except Exception:
                pass
        job["board"] = _send(self.tg, text)
        job.setdefault("msgs", []).append(job["board"])
        save_job(job)

    def _run(self, job: dict, argv: list[str], cwd: Path, timeout: int, check: bool = True) -> str:
        r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=self.env(),
                           errors="replace")
        with open(FLY / job["id"] / "log.txt", "a", encoding="utf-8") as f:
            f.write(f"$ {' '.join(argv)}\n{r.stdout}\n{r.stderr}\nexit {r.returncode}\n\n")
        if check and r.returncode != 0:
            raise RuntimeError(f"{' '.join(argv[1:4])} exit {r.returncode}: {(r.stderr or r.stdout)[-300:]}")
        return r.stdout

    def _portal(self, job: dict, *args: str) -> dict:
        out = self._run(job, [self.py, "scripts/manual_flyer.py", *args], KA, 1800, check=False)
        lines = [ln for ln in out.strip().splitlines() if ln.startswith("{")]
        return json.loads(lines[-1]) if lines else {"ok": False, "error": out[-300:]}

    def draft_path(self, job: dict) -> Path:
        return DRAFTS / job["id"] / "Manual" / "debug.json"

    def records(self, job: dict) -> list[dict]:
        return _load(self.draft_path(job), {}).get("records", [])

    def _requests(self, job: dict) -> None:
        for f in sorted((FLY / job["id"] / "req").glob("*.json")):
            req = _load(f, {})
            f.unlink()
            act, st = req.get("action"), job.get("status")
            if act == "stop" and st == "dup_wait":
                job["status"] = "cancelled"
                self._msg(job, f"❌ Flyer {job['id']} dibatalkan, tidak diproses.")
            elif act == "go" and st == "dup_wait":
                job["status"] = job.pop("resume")
            elif act == "stop" and st in ("draft", "edit_wait"):
                job["status"] = "cancelled"
                self._msg(job, f"❌ Draft flyer {job['id']} dibatalkan. Tidak ada yang dikirim ke portal.")
            elif act in ("pub", "pubf") and st == "draft":
                job["status"], job["force"] = "publishing", act == "pubf"
            elif act == "edit" and st in ("draft", "published", "edit_wait"):
                job["after_edit"] = "published" if job.get("uuids") else "draft"
                job["status"], job["instruction"] = "editing", req.get("text", "")
            elif act == "ok" and st == "edit_wait":
                job["status"] = "applying"
            elif act == "no" and st == "edit_wait":
                job["status"] = job.get("after_edit", "draft")
                job.pop("ops", None)
                self._msg(job, "Oke, perubahan tidak diterapkan.")

    # -- steps ------------------------------------------------------------------
    def do_new(self, job: dict) -> None:
        job["hashes"] = [fingerprint(FLY / job["id"] / n) for n in job["images"]]
        save_job(job)
        self._board(job, "🔎 Cek dobel gambar (flyer manual + semua flyer Instagram)...")
        others = [o for o in jobs() if o["id"] != job["id"] and o.get("status") != "cancelled"]
        hits = image_hits(job, others, ig_index(), ig_posts())
        self._board(job, f"🔎 Cek gambar: {'⚠️ ' + str(len(hits)) + ' kemiripan' if hits else '✓ belum pernah ada'}")
        if hits:
            job["status"], job["resume"] = "dup_wait", "prep"
            self._msg(job, f"⚠️ Flyer {job['id']} sepertinya sudah pernah masuk:\n" + "\n".join(hits)
                      + "\n\nTetap diproses?", [("▶️ Tetap proses", "go"), ("❌ Batal", "stop")], ask="dup")
        else:
            job["status"] = "prep"

    def do_prep(self, job: dict) -> None:
        caption = job.get("caption") or ""
        url = next(iter(_URL.findall(caption)), "")
        image_urls = []
        for name in job["images"]:
            key = f"manual://{job['id']}/{name}"
            dest = IMG_CACHE / f"{hashlib.sha256(key.encode('utf-8')).hexdigest()[:24]}.img"
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(FLY / job["id"] / name, dest)
            image_urls.append(key)
        stamp = dt.datetime.now(WIB)
        record = {"post_id": f"manual-{job['id']}", "post_url": url, "account_username": None,
                  "published_at_local": stamp.strftime("%Y-%m-%dT%H:%M:%S+0700"),
                  "published_at": stamp.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                  "caption": _URL.sub("", caption).strip(), "hashtags": [], "mentions": [], "image_urls": image_urls,
                  "image_ocr_text": None, "image_ocr_slides": [], "ocr_status": "skipped", "is_job_post": True,
                  "job_confidence": 1.0, "province": None, "city": None, "source": "manual", "source_url": url,
                  "extraction_source": "manual", "media_type": "carousel" if len(image_urls) > 1 else "image"}
        _save(MANUAL / job["id"] / "processed.json", {"province": "Manual", "count": 1, "job_posts": 1,
                                                       "records": [record]})
        job["source_url"] = url
        job["status"] = "ocr"

    def do_ocr(self, job: dict) -> None:
        self._board(job, "1️⃣ OCR...")
        out = self._run(job, [self.py, "scripts/manual_flyer_ocr.py", str(MANUAL / job["id"] / "processed.json")],
                        LS, 900, check=False)
        last = out.strip().splitlines()[-1] if out.strip() else ""
        if last.startswith("ocr engine_unavailable"):
            # The VPS has no OCR engine (the weekly scrape OCRs on the laptop): vision reads the image itself,
            # only the text-overlap dup check and the OCR cross-check of phone numbers are missing.
            job["ocr"] = ""
            self._board(job, "1️⃣ OCR ✗ mesin OCR tidak terpasang di VPS — lanjut, vision membaca gambarnya langsung")
        elif not last.startswith("ocr "):
            raise RuntimeError(f"OCR gagal: {out[-300:]}")
        else:
            rec = _load(MANUAL / job["id"] / "processed.json", {})["records"][0]
            job["ocr"] = rec.get("image_ocr_text") or ""
            self._board(job, f"1️⃣ OCR ✓ ({last}, {len(job['ocr'])} huruf)")
        hits = text_hits(job["ocr"], job["id"], ig_posts())
        if hits:
            job["status"], job["resume"] = "dup_wait", "clean"
            self._msg(job, f"⚠️ Teks flyer {job['id']} mirip lowongan yang sudah ada:\n" + "\n".join(hits)
                      + "\n\nTetap diproses?", [("▶️ Tetap proses", "go"), ("❌ Batal", "stop")], ask="dup")
        else:
            job["status"] = "clean"

    def do_clean(self, job: dict) -> None:
        src = str(MANUAL / job["id"] / "processed.json")
        found = {}
        for tag, flag, label in (("text", "--no-vision", "2️⃣ Clean teks"), ("vision", "--vision", "3️⃣ Clean vision")):
            self._board(job, f"{label}...")
            out_dir = MANUAL / job["id"] / tag
            self._run(job, [self.py, "-m", "src", "clean", "--input", src, "--output-dir", str(out_dir), flag], LS, 1800)
            recs = _load(out_dir / "Manual" / "debug.json", {}).get("records", [])
            found[tag] = recs
            via = sorted({r.get("extractor", "?") for r in recs})
            self._board(job, f"{label} ✓ {len(recs)} posisi ({', '.join(via) or '-'})")
        chosen = "vision" if found["vision"] else "text"
        self.draft_path(job).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(MANUAL / job["id"] / chosen / "Manual" / "debug.json", self.draft_path(job))
        job["chosen"] = chosen
        job["status"] = "check" if found[chosen] else "failed"
        if not found[chosen]:
            job["error"] = "tidak ada posisi yang terbaca dari flyer"
            self._msg(job, f"😣 Flyer {job['id']}: tidak ada lowongan yang bisa aku baca dari gambarnya. "
                           "Coba kirim ulang sebagai File (bukan Foto) supaya tidak dikompres, ya.")

    def do_check(self, job: dict) -> None:
        self._board(job, "4️⃣ Cek dobel ke seluruh lowongan di portal (dibaca ulang sekarang)...")
        ded = self._portal(job, "dedup", str(DRAFTS), job["id"])
        if not ded.get("ok"):
            raise RuntimeError(f"daftar portal tidak terbaca, draft ditahan: {ded.get('error')}")
        self._run(job, [self.py, "-m", "src.main", "--clean-root", str(DRAFTS), "--date", job["id"]], KA, 600)
        prev = _load(KA / "out" / f"preview-{job['id']}.json", {})
        job["dedup"], job["preview"] = ded["positions"], {
            "ready": [i["title"] for i in prev.get("ready", [])],
            "skipped": {i["title"]: i.get("reasons", []) for i in prev.get("skipped", [])}}
        self._board(job, f"4️⃣ Cek portal ✓ ({ded.get('rows')} lowongan dibandingkan)")
        job["status"] = "draft"
        self.send_draft(job)

    def send_draft(self, job: dict) -> None:
        records = self.records(job)
        job["titles"] = [r.get("judul_pekerjaan") for r in records]
        dups = {d["index"]: d for d in job.get("dedup", [])}
        ready, skipped = set(job["preview"]["ready"]), job["preview"]["skipped"]
        company = next((r.get("perusahaan") for r in records if r.get("perusahaan")), "(perusahaan belum terbaca)")
        src = next((r.get("sumber_url") for r in records if r.get("sumber_url")), "")
        lines = [f"📝 Draft flyer {job['id']} · {company} · {len(records)} posisi",
                 f"Sumber: {src}" if src else "⚠️ Belum ada link sumber (wajib di portal). Balas pesan ini: "
                                               "\"link sumbernya https://...\""]
        can, dup_n = 0, 0
        for r in records:
            i, t = r.get("position_index"), r.get("judul_pekerjaan")
            d = dups.get(i, {})
            if d.get("dup"):
                dup_n += 1
                h = d["dup"][0]
                state = f"⛔ SUDAH ADA di portal: \"{h.get('title')}\" · {h.get('company')} ({h.get('status') or '-'}; {h.get('why')})"
            elif t in ready:
                can += 1
                state = "✅ siap"
            else:
                state = "⚠️ belum bisa dikirim: " + "; ".join(skipped.get(t, ["tidak lolos syarat form"]))
            gaji = r.get("gaji_min")
            lines += ["", f"[{i}] {t} — {state}",
                      f"Pendidikan {r.get('pendidikan') or '-'} · {r.get('pengalaman') or '-'} · "
                      f"{r.get('tipe_pekerjaan') or '-'}" + (f" · Gaji {gaji:,}".replace(",", ".") if gaji else ""),
                      f"Lokasi {r.get('domisili') or '-'} · Deadline {r.get('deadline') or '-'} · "
                      f"Kontak {r.get('no_telepon') or '-'}"]
            for f, label in (("persyaratan", "Persyaratan"), ("tugas", "Tugas"), ("benefit", "Benefit")):
                items = r.get(f) or []
                lines.append(f"{label}: " + ("; ".join(items[:8]) + (" ..." if len(items) > 8 else "") if items else "-"))
            if d.get("same_company") and not d.get("dup"):
                lines.append("ℹ️ Perusahaan ini sudah punya di portal: " + ", ".join(
                    h.get("title") or "" for h in d["same_company"][:5]))
        lines.append(f"\nTahap: OCR {'✓' if job.get('ocr') else '✗ (tidak tersedia)'} · teks ✓ · vision ✓ "
                     f"(draft dari hasil {job.get('chosen')})")
        if job.get("uuids"):
            titles = {str(r.get("position_index")): r.get("judul_pekerjaan") for r in records}
            lines.append("Sudah tayang: " + ", ".join(titles.get(i, i) for i in job["uuids"]))
        buttons = [("✏️ Edit", "edit")]
        if job["status"] == "draft":
            if can:
                buttons.insert(0, (f"✅ Publish ({can} siap)", "pub"))
            if dup_n:
                buttons.append((f"⚠️ Publish termasuk {dup_n} yang dobel", "pubf"))
            buttons.append(("❌ Batal", "stop"))
        self._msg(job, "\n".join(lines), buttons, ask="draft")

    def do_publishing(self, job: dict) -> None:
        self._board(job, "🚀 Cek ulang portal lalu publish...")
        res = self._portal(job, "publish", str(DRAFTS), job["id"], *(["--force"] if job.get("force") else []))
        if not res.get("ok"):
            job["status"] = "draft"
            self._msg(job, f"⛔ Publish flyer {job['id']} dibatalkan: {res.get('error')}")
            return
        by_title = res.get("uuids") or {}
        for r in self.records(job):          # keyed by position: an edited title must not lose its listing
            if r.get("judul_pekerjaan") in by_title:
                job.setdefault("uuids", {})[str(r.get("position_index"))] = by_title[r["judul_pekerjaan"]]
        parts = []
        if res.get("published"):
            parts.append("✅ Tayang di portal: " + ", ".join(res["published"])
                         + "\n(dicatat di wa-skip: tidak dikirimi pesan konfirmasi WA)")
        if res.get("refused_dup"):
            parts.append("⛔ Tidak dikirim karena sudah ada: " + ", ".join(res["refused_dup"]))
        if res.get("failed"):
            parts.append("⚠️ Gagal/terlewati: " + ", ".join(res["failed"]) + " (lihat log)")
        job["status"] = "published" if job.get("uuids") else "draft"
        self._msg(job, f"🚀 Flyer {job['id']}\n" + ("\n".join(parts) or "Tidak ada yang terkirim.")
                  + "\nMau ubah isinya? Balas pesan ini dengan perubahannya.", [("✏️ Edit", "edit")], ask="draft")

    def do_editing(self, job: dict) -> None:
        records = self.records(job)
        fields = ("position_index",) + SCALAR_FIELDS + LIST_FIELDS
        history = job.setdefault("history", [])
        user = json.dumps({"instruksi": job["instruction"], "instruksi_sebelumnya": history[-5:],
                           "posisi": [{k: r.get(k) for k in fields} for r in records],
                           "teks_flyer": (job.get("ocr") or "")[:3000], "caption": job.get("caption", "")},
                          ensure_ascii=False)
        out = _groq([{"role": "system", "content": EDIT_PROMPT}, {"role": "user", "content": user}])
        ops, refused = check_ops(out.get("ops"), records, job["instruction"] + "\n" + job.get("caption", ""),
                                 job.get("ocr", ""))
        history.append(job["instruction"])
        if out.get("pertanyaan") and not ops:
            job["status"] = job["after_edit"]
            self._msg(job, f"🤔 {out['pertanyaan']}\n(Balas pesan ini dengan jawabannya.)")
            return
        if not ops:
            job["status"] = job["after_edit"]
            self._msg(job, "Hmm, aku tidak menemukan apa yang perlu diubah dari perintah itu."
                      + ("\nYang aku tolak:\n" + "\n".join(refused) if refused else "")
                      + "\nCoba sebut posisinya dan apa yang diubah, ya.")
            return
        job["ops"], job["status"] = ops, "edit_wait"
        live = " (juga langsung diubah di portal)" if job["after_edit"] == "published" else ""
        self._msg(job, f"✏️ Perubahan untuk flyer {job['id']}{live}:\n{describe_ops(ops, records)}"
                  + (f"\n\nCatatan: {out['ringkasan']}" if out.get("ringkasan") else "")
                  + ("\n\nTidak aku ikutkan:\n" + "\n".join(refused) if refused else ""),
                  [("✅ Terapkan", "ok"), ("❌ Batal", "no")], ask="edit")

    def do_applying(self, job: dict) -> None:
        path = self.draft_path(job)
        payload = _load(path, {})
        touched = apply_ops(payload["records"], job.pop("ops"))
        _save(path, payload)
        if job.get("after_edit") != "published":
            job["status"] = "check"
            return
        by_title = {r.get("position_index"): r.get("judul_pekerjaan") for r in payload["records"]}
        report = []
        for idx in sorted(touched):
            uuid = job["uuids"].get(str(idx))
            if not uuid:
                report.append(f"[{idx}] {by_title.get(idx)}: belum tayang, hanya draft yang diubah")
                continue
            res = self._portal(job, "edit", str(DRAFTS), job["id"], str(idx), uuid)
            report.append(f"[{idx}] {by_title.get(idx)}: " + ("✅ portal sudah berubah (dicek ulang)" if res.get("ok")
                                                             else f"❗ gagal: {res.get('error') or res.get('detail')}"))
        job["titles"] = [r.get("judul_pekerjaan") for r in payload["records"]]
        job["status"] = "published"
        self._msg(job, "✏️ Edit flyer " + job["id"] + ":\n" + "\n".join(report), [("✏️ Edit lagi", "edit")],
                  ask="draft")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] != ["run"]:
        print("usage: python flyer.py run")
        return 2
    import autopilot as ap
    with ap.single_instance("flyer.lock") as mine:
        if not mine:
            return 0
        return Runner(ap.tg, ap.python_exe(), ap.child_env).run()


if __name__ == "__main__":
    sys.exit(main())
