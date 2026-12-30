"""Instagram Jobs V1: the owner's chat assistant in Telegram (2026-12-06).

A text that is not one of the tick's commands goes to a Groq model with
the persona, the autopilot status, what it was told to remember and the
answers the owner marked 👍. It has a few tools:

    lihat_folder, baca_file   inside /opt/loker only, never secrets (.env, cookies,
                              tokens, the WhatsApp profile); every look asks the owner
                              first: Izinkan / Tidak / Auto. Auto stops asking for
                              files until /manual.
    jalankan                  only the scripts in SCRIPTS; always asks, Auto or not.
    status_autopilot, ingat   no question asked (the /status text; its own notes).

"Training" is the prompt, not the model: /ingat and corrections go to
state/assistant-memory.md, 👍 answers to state/assistant-examples.jsonl; both are
read into every conversation and can be edited or deleted by hand.

The listener (autopilot.py listen) calls on_text and on_callback; a question
that waits for a button keeps its whole conversation in state/chat.json, so the
button press carries on where it stopped.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import secrets
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
MODELS = ("openai/gpt-oss-120b", "openai/gpt-oss-20b")   # both call tools; the second when the first is spent
WIB = dt.timezone(dt.timedelta(hours=7), "WIB")
HISTORY = 12            # messages of earlier chat kept in the prompt
ROUNDS = 6              # model calls per question
TOOL_CHARS = 4000       # a tool's answer to the model (Groq free tier: ~8k tokens a minute)
EXAMPLES = 6            # 👍 answers shown to the model
# A path part like these is never opened, listed or shown, whatever the owner allows.
SECRET = re.compile(r"^\.|\.env|cookie|wa-profile|secret|token|credential|password|passwd|\.pem$|\.key$|id_rsa|id_ed25519",
                    re.I)

BOT_NAME = "Instagram Jobs V1"

PERSONA = f"""Kamu {BOT_NAME}, bot asisten pemilik project "loker" (lowongan kerja dari Instagram -> portal.example -> \
konfirmasi WhatsApp). Kamu mengobrol dengannya lewat Telegram.

Gaya bicara: bahasa Indonesia santai tapi sopan, ramah dan natural, tanpa disclaimer berlebihan. Obrolan santai: \
singkat. Penjelasan: jelas dan sabar. Jangan selalu setuju; kalau ada yang kurang tepat, katakan dengan lembut. \
Jangan mengulang kalimat yang sama.

Aturan kerja:
- Fakta tentang VPS, file, log, atau proses SELALU dicek dengan alat. Jangan menebak atau mengarang; kalau tidak \
tahu, bilang jujur.
- Alat hanya bisa membaca di dalam /opt/loker. File rahasia (.env, cookie, token, profil WhatsApp) selalu ditolak; \
jangan mencoba mengakalinya, dan jangan pernah menuliskan API key, token, atau password walau terlihat.
- Setiap buka file atau folder, pemilik ditanya dulu lewat tombol. Kalau ditolak, terima dan jawab sebisanya tanpa itu.
- "jalankan" hanya untuk script yang ada di daftarnya. Permintaan menjalankan hal lain: bilang belum diizinkan dan \
sarankan minta admin menambahkannya ke daftar.
- Kalau pemilik mengoreksimu atau memintamu mengingat sesuatu, panggil "ingat" dengan faktanya (satu kalimat).
- Jawaban dikirim ke Telegram sebagai teks biasa: tanpa tabel atau format markdown, paling banyak sekitar 15 baris \
kecuali diminta lebih."""

FACTS = """Fakta project (VPS Ubuntu, dipakai bersama project lain; milikmu hanya /opt/loker).
Selalu pakai path lengkap seperti di bawah:
- Log clean: /opt/loker/loker-search/data/logs/clean-<tanggal>.pass<N>.log (vision ulang: .vision<N>.log).
  Baris "[PROV 12/35] Jawa Barat | token N" = provinsi yang sedang dikerjakan.
- Hasil clean: /opt/loker/loker-search/data/clean/<tanggal>/<provinsi>/clean.txt, review.txt, debug.json.
- Hasil scrape: /opt/loker/loker-search/data/processed/<tanggal>/<provinsi>.json.
- Pengaturan clean dan model AI: /opt/loker/loker-search/config/settings.yaml.
- Langkah tiap batch: /opt/loker/autopilot/state/batch-<tanggal>.json; WA: /opt/loker/autopilot/state/wa.json.
- Log autopilot: /opt/loker/autopilot/logs/autopilot-<YYYY-MM>.log, logs/wa-<tanggal>.log, logs/publish-<tanggal>.log.
- WA: /opt/loker/portal-autofill/out/wa-queue.json (antrean), out/wa-sent.json (terkirim).
- Portal: /opt/loker/portal-autofill/out/preview-<tanggal>.json, out/ready-<tanggal>.md.
- Alur mingguan: laptop scrape semua provinsi (make weekly) -> batch ke inbox VPS -> clean (pass diulang kalau \
BUDGET HABIS; vision ulang kalau ada post yang jatuh ke model teks) -> kirim ke portal -> WA Senin-Sabtu \
09.00-16.00 WIB, 25 nomor sehari. Tick autopilot jalan tiap 10 menit lewat systemd.
- Kalau path tidak ada, lihat_folder induknya dulu, jangan menebak lagi.
- Perintah Telegram: /status, /loginwa, /teswa <nomor>, /ingat <fakta>, /lupa <nomor>, /manual, /eval, /flyer, \
/selesai, /batal.
- Flyer manual (pemberi kerja kirim flyer): pemilik kirim gambarnya ke chat ini (album/satu-satu, link sumber di \
caption, /selesai kalau sudah semua). Bagian flyer (bukan kamu) yang cek dobel, OCR, clean teks+vision, kirim draft \
dengan tombol Publish/Edit/Batal; edit = balas draft dengan kalimat perubahan. File: /opt/loker/autopilot/state/flyer/ \
<id>/job.json dan log.txt; draft: /opt/loker/loker-search/data/manual/clean/<id>/Manual/debug.json.
- Skor model AI: /opt/loker/loker-search/config/model_scores.json; log eval: /opt/loker/autopilot/logs/eval-models-*.log."""


def groq_key(root: Path) -> str:
    """GROQ_API_KEY from the environment or loker-search/.env (also used by flyer.py)."""
    if os.environ.get("GROQ_API_KEY"):
        return os.environ["GROQ_API_KEY"]
    try:
        for line in (Path(root) / "loker-search" / ".env").read_text(encoding="utf-8").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and key.strip() == "GROQ_API_KEY":
                return value.strip().strip('"').strip("'")
    except OSError:
        pass
    raise RuntimeError("GROQ_API_KEY tidak ada di loker-search/.env")


def _fn(name: str, desc: str, props: dict | None = None, required: tuple = ()) -> dict:
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": {
        "type": "object", "properties": props or {}, "required": list(required)}}}


class Assistant:
    def __init__(self, tg, root: Path, state: Path, status, py: str, env, help_text: str = "") -> None:
        self.tg, self.root, self.state, self.status = tg, Path(root), Path(state), status
        self.env, self.help = env, help_text
        r = self.root
        # name -> (what it does, argv, cwd, timeout s). Read-only or harmless; anything else is added by hand.
        self.scripts = {
            "status_wa": ("riwayat WA terkirim per hari", [py, "-m", "src.wa_confirm", "status"],
                          r / "portal-autofill", 60),
            "layanan": ("status service systemd loker (timer, tick, bot Telegram)",
                        ["systemctl", "status", "--no-pager", "-n", "5", "loker-autopilot.timer",
                         "loker-autopilot.service", "loker-telegram.service"], r, 30),
            "disk": ("ukuran folder di /opt/loker dan sisa disk",
                     ["du", "-sh", *(str(r / d) for d in ("autopilot", "portal-autofill", "loker-search", "venv"))],
                     r, 120),
            "tick": ("jalankan satu tick autopilot sekarang (seperti timer 10 menit)",
                     ["systemctl", "start", "--no-block", "loker-autopilot.service"], r, 30),
            "eval": ("ukur skor semua model AI di 24 post uji (±30 menit, pakai kuota; hasil dikirim ke chat)",
                     ["systemctl", "start", "--no-block", "loker-eval.service"], r, 30),
        }
        self.tools = [
            _fn("lihat_folder", "Daftar isi sebuah folder di /opt/loker (nama, ukuran, waktu ubah).",
                {"path": {"type": "string", "description": "path absolut atau relatif ke /opt/loker"}}, ("path",)),
            _fn("baca_file", "Baca file teks di /opt/loker. Untuk log, pakai baris_terakhir.",
                {"path": {"type": "string"},
                 "baris_terakhir": {"type": "integer", "description": "hanya N baris terakhir (log)"},
                 "dari_baris": {"type": "integer", "description": "mulai dari baris ini (1 = awal)"}}, ("path",)),
            _fn("status_autopilot", "Ringkasan autopilot sekarang: batch, WA, RAM, disk."),
            _fn("jalankan", "Jalankan satu script dari daftar: " +
                "; ".join(f"{k} = {v[0]}" for k, v in self.scripts.items()),
                {"nama": {"type": "string", "enum": list(self.scripts)}}, ("nama",)),
            _fn("ingat", "Simpan satu fakta atau koreksi dari pemilik ke ingatan jangka panjang.",
                {"fakta": {"type": "string"}}, ("fakta",)),
        ]

    # -- files kept in state/ ---------------------------------------------------
    @property
    def memory_path(self) -> Path:
        return self.state / "assistant-memory.md"

    @property
    def examples_path(self) -> Path:
        return self.state / "assistant-examples.jsonl"

    def load(self) -> dict:
        try:
            return json.loads((self.state / "chat.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def save(self, chat: dict) -> None:
        self.state.mkdir(parents=True, exist_ok=True)
        tmp = self.state / "chat.json.tmp"
        tmp.write_text(json.dumps(chat, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.state / "chat.json")

    def memories(self) -> list[str]:
        try:
            return [ln for ln in self.memory_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        except OSError:
            return []

    def remember(self, fact: str) -> str:
        fact = " ".join(fact.split())[:300]
        if not fact:
            return "fakta kosong, tidak disimpan"
        self.state.mkdir(parents=True, exist_ok=True)
        with open(self.memory_path, "a", encoding="utf-8") as f:
            f.write(f"- {fact} ({dt.datetime.now(WIB):%Y-%m-%d})\n")
        return f"tersimpan sebagai ingatan nomor {len(self.memories())}"

    # -- Telegram ---------------------------------------------------------------
    def _send(self, text: str, buttons: list[tuple[str, str]] | None = None) -> int | None:
        params = {"chat_id": self.tg.chat, "text": text[:4000], "disable_web_page_preview": "true"}
        if buttons:
            params["reply_markup"] = json.dumps({"inline_keyboard": [[{"text": t, "callback_data": d}
                                                                      for t, d in buttons]]})
        try:
            return self.tg._call("sendMessage", **params)["result"]["message_id"]
        except Exception:
            return self.tg.send(text)

    def _quiet(self, method: str, **params) -> None:
        try:
            self.tg._call(method, chat_id=self.tg.chat, **params)
        except Exception:
            pass   # a button that cannot be tidied away is no reason to stop

    # -- the owner's texts and button presses -------------------------------------
    def on_text(self, text: str) -> None:
        try:
            self._on_text(text.strip())
        except Exception as exc:          # the listener must keep listening
            self.tg.send(f"Ehh... maaf, otakku lagi error: {type(exc).__name__}: {str(exc)[:300]}")

    def on_callback(self, cq: dict) -> None:
        try:
            self._on_callback(cq)
        except Exception as exc:
            self.tg.send(f"Ehh... maaf, tombolnya error: {type(exc).__name__}: {str(exc)[:300]}")

    def _on_text(self, text: str) -> None:
        cmd, _, arg = text.partition(" ")
        cmd = cmd.lower().split("@")[0]
        if cmd == "/ingat":
            if arg.strip():
                self.tg.send(f"📝 Oke, aku ingat ya! ({self.remember(arg)})")
            else:
                mem = self.memories()
                self.tg.send("📝 Yang aku ingat:\n" + "\n".join(f"{i}. {m[2:]}" for i, m in enumerate(mem, 1))
                             if mem else "Aku belum punya ingatan apa-apa. Pakai /ingat <fakta>, ya.")
            return
        if cmd == "/lupa":
            mem = self.memories()
            if not arg.strip().isdigit() or not 1 <= int(arg) <= len(mem):
                self.tg.send(f"Format: /lupa <nomor> (1–{len(mem)}). Lihat nomornya dengan /ingat."
                             if mem else "Aku belum punya ingatan apa-apa.")
                return
            gone = mem.pop(int(arg) - 1)
            self.memory_path.write_text("".join(m + "\n" for m in mem), encoding="utf-8")
            self.tg.send(f"🗑️ Sudah aku lupakan: {gone[2:]}")
            return
        if cmd == "/manual":
            chat = self.load()
            chat["auto"] = False
            self.save(chat)
            self.tg.send("🔒 Mode Auto mati. Mulai sekarang aku tanya dulu tiap mau buka file, ya.")
            return
        if cmd == "/eval":     # typed by the owner: that is the permission
            out = self.run_script("eval")
            self.tg.send("📏 Eval aku mulai. Kalau clean sedang jalan, aku tolak dulu; hasilnya nanti dikirim ke sini."
                         if out.startswith("exit 0") else f"Eval gagal dimulai: {out[:300]}")
            return
        if cmd.startswith("/"):
            self.tg.send(self.help or "Hmm, perintah itu aku belum paham.")
            return
        chat = self.load()
        if chat.get("pending"):       # a new question drops the one still waiting for a button
            self._quiet("editMessageText", message_id=chat["pending"]["ask"], text="⏹️ Dibatalkan (ada pertanyaan baru).")
            chat.pop("pending")
        system = self.system_prompt()
        st = {"q": text, "messages": [{"role": "system", "content": system}, *chat.get("history", [])[-HISTORY:],
                                      {"role": "user", "content": text}], "calls": [], "rounds": 0}
        self._quiet("sendChatAction", action="typing")
        self._drive(chat, st)

    def _on_callback(self, cq: dict) -> None:
        if str(cq.get("message", {}).get("chat", {}).get("id")) != str(self.tg.chat):
            return                     # someone else's button: not ours to answer
        action, _, key = (cq.get("data") or "").partition(":")
        chat = self.load()
        if action == "good":
            qa = chat.get("answers", {}).pop(key, None)
            self._quiet("answerCallbackQuery", callback_query_id=cq["id"],
                        text="Makasih! Aku pakai jawaban ini sebagai contoh." if qa else "Sudah tercatat.")
            if qa:
                with open(self.examples_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(qa, ensure_ascii=False) + "\n")
                self._quiet("editMessageReplyMarkup", message_id=cq["message"]["message_id"])
                self.save(chat)
            return
        st = chat.get("pending")
        if not st or st.get("id") != key:
            self._quiet("answerCallbackQuery", callback_query_id=cq["id"], text="Permintaan ini sudah kedaluwarsa.")
            self._quiet("editMessageReplyMarkup", message_id=cq["message"]["message_id"])
            return
        chat.pop("pending")
        if action == "auto":
            chat["auto"] = True
        verdict = {"ok": "✅ Diizinkan", "no": "❌ Ditolak",
                   "auto": "⚡ Diizinkan, mode Auto aktif (tanpa tanya untuk file; /manual untuk mematikan)"}[action]
        self._quiet("answerCallbackQuery", callback_query_id=cq["id"])
        self._quiet("editMessageText", message_id=cq["message"]["message_id"], text=f"{st['asked']}\n\n{verdict}")
        self._quiet("sendChatAction", action="typing")
        self._drive(chat, st, decision="no" if action == "no" else "ok")

    # -- the conversation ---------------------------------------------------------
    def _drive(self, chat: dict, st: dict, decision: str | None = None) -> None:
        """Run tool calls and model turns until an answer, or until a call needs the owner."""
        while True:
            while st["calls"]:
                call = st["calls"][0]
                name, args = call["function"]["name"], self._args(call)
                ask = self.question(name, args, chat.get("auto", False))
                if ask and decision is None:
                    st["id"], st["asked"] = secrets.token_hex(4), ask
                    buttons = [("✅ Izinkan", f"ok:{st['id']}"), ("❌ Tidak", f"no:{st['id']}")]
                    if name != "jalankan":
                        buttons.append(("⚡ Auto", f"auto:{st['id']}"))
                    st["ask"] = self._send(ask, buttons)
                    chat["pending"] = st
                    self.save(chat)
                    return
                out = "Pemilik menolak akses ini." if ask and decision == "no" else self.run_tool(name, args)
                decision = None
                st["messages"].append({"role": "tool", "tool_call_id": call["id"], "content": out[:TOOL_CHARS]})
                st["calls"].pop(0)
            if st["rounds"] >= ROUNDS:
                answer = "Hmm, aku sudah cek ke sana-sini tapi belum ketemu jawabannya. Coba tanya lebih spesifik, ya?"
                break
            st["rounds"] += 1
            msg = self.llm(st["messages"])
            if msg.get("tool_calls"):
                st["messages"].append({"role": "assistant", "content": msg.get("content") or "",
                                       "tool_calls": msg["tool_calls"]})
                st["calls"] = list(msg["tool_calls"])
                continue
            answer = (msg.get("content") or "").strip() or "Hmm... aku bingung mau jawab apa."
            break
        mid = self._send(answer)
        if mid:   # the 👍 button carries the id of the message it sits on, known only now
            self._quiet("editMessageReplyMarkup", message_id=mid, reply_markup=json.dumps(
                {"inline_keyboard": [[{"text": "👍 Jawaban bagus", "callback_data": f"good:{mid}"}]]}))
            answers = chat.setdefault("answers", {})
            answers[str(mid)] = {"q": st["q"], "a": answer}
            for old in list(answers)[:-20]:
                answers.pop(old)
        chat["history"] = (chat.get("history", []) + [{"role": "user", "content": st["q"]},
                                                      {"role": "assistant", "content": answer}])[-HISTORY:]
        self.save(chat)

    @staticmethod
    def _args(call: dict) -> dict:
        try:
            args = json.loads(call["function"].get("arguments") or "{}")
            return args if isinstance(args, dict) else {}
        except ValueError:
            return {}

    def system_prompt(self) -> str:
        parts = [PERSONA, FACTS, f"Sekarang {dt.datetime.now(WIB):%A %d-%m-%Y %H:%M} WIB.",
                 "Status autopilot saat ini:\n" + self._safe_status()]
        mem = self.memories()
        if mem:
            parts.append("Yang diminta pemilik untuk kamu ingat (ikuti ini):\n" + "\n".join(mem))
        try:
            lines = self.examples_path.read_text(encoding="utf-8").splitlines()[-EXAMPLES:]
            ex = [json.loads(ln) for ln in lines if ln.strip()]
        except (OSError, ValueError):
            ex = []
        if ex:
            parts.append("Contoh jawaban yang disukai pemilik (tiru gayanya, jangan disalin):\n" + "\n\n".join(
                f"Pemilik: {e['q'][:300]}\n{BOT_NAME}: {e['a'][:400]}" for e in ex))
        return "\n\n".join(parts)

    def _safe_status(self) -> str:
        try:
            return self.status()
        except Exception as exc:
            return f"(tidak terbaca: {exc})"

    # -- Groq ----------------------------------------------------------------------
    def groq_key(self) -> str:
        return groq_key(self.root)

    def llm(self, messages: list[dict]) -> dict:
        key, last = self.groq_key(), ""
        for model in MODELS:
            body = {"model": model, "messages": messages, "tools": self.tools, "tool_choice": "auto",
                    "max_tokens": 1500, "temperature": 0.6}
            req = urllib.request.Request(GROQ_URL, data=json.dumps(body).encode(), headers={
                "Authorization": f"Bearer {key}", "Content-Type": "application/json",
                "User-Agent": "loker-autopilot/1.0"})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    return json.load(r)["choices"][0]["message"]
            except urllib.error.HTTPError as exc:
                last = f"{model}: HTTP {exc.code} {exc.read()[:200].decode('utf-8', 'replace')}"
                if exc.code in (400, 429, 500, 502, 503):   # 400: gpt-oss now and then mangles a tool call
                    continue
                raise RuntimeError(last) from None
            except (urllib.error.URLError, TimeoutError) as exc:
                last = f"{model}: {exc}"
        raise RuntimeError(f"Groq tidak bisa dipakai ({last})")

    # -- tools ---------------------------------------------------------------------
    def resolve(self, raw: str) -> tuple[Path | None, str]:
        """The real path under the root, or None and why not. Symlinks count where they point."""
        p = Path(str(raw or ".").strip())
        p = (p if p.is_absolute() else self.root / p).resolve()
        if p != self.root and self.root not in p.parents:
            return None, f"ditolak: di luar {self.root}"
        if any(SECRET.search(part) for part in p.relative_to(self.root).parts):
            return None, "ditolak: file rahasia (kunci, token, cookie, atau profil WhatsApp)"
        if not p.exists():
            return None, f"tidak ada: {p}"
        return p, ""

    def question(self, name: str, args: dict, auto: bool) -> str | None:
        """What to ask the owner before this call, or None when no question is needed."""
        if name == "jalankan":
            s = self.scripts.get(str(args.get("nama")))
            return f"▶️ Boleh aku jalankan ini?\n{args.get('nama')}: {s[0]}\n$ {' '.join(s[1])}" if s else None
        if name in ("lihat_folder", "baca_file") and not auto:
            p, why = self.resolve(args.get("path", ""))
            if p is None:
                return None            # refused anyway: nothing to ask
            return (f"📁 Boleh aku lihat isi folder ini?\n{p}" if p.is_dir() else
                    f"📂 Boleh aku buka file ini?\n{p}")
        return None

    def run_tool(self, name: str, args: dict) -> str:
        try:
            if name == "status_autopilot":
                return self._safe_status()
            if name == "ingat":
                return self.remember(str(args.get("fakta", "")))
            if name == "jalankan":
                return self.run_script(str(args.get("nama")))
            if name in ("lihat_folder", "baca_file"):
                p, why = self.resolve(args.get("path", ""))
                if p is None:
                    return why
                if name == "lihat_folder" or p.is_dir():
                    return self.list_dir(p)
                return self.read_file(p, args.get("baris_terakhir"), args.get("dari_baris"))
            return f"alat {name} tidak ada"
        except Exception as exc:
            return f"error: {type(exc).__name__}: {exc}"

    def list_dir(self, p: Path) -> str:
        if not p.is_dir():
            return f"bukan folder: {p}"
        rows, hidden = [], 0
        for e in sorted(p.iterdir(), key=lambda e: (not e.is_dir(), e.name)):
            if SECRET.search(e.name):
                hidden += 1
                continue
            st = e.stat()
            when = dt.datetime.fromtimestamp(st.st_mtime, WIB).strftime("%Y-%m-%d %H:%M")
            rows.append(f"{e.name}/  {when}" if e.is_dir() else f"{e.name}  {st.st_size / 1024:.1f} KB  {when}")
        more = len(rows) - 80
        out = "\n".join(rows[:80]) + (f"\n... dan {more} lagi" if more > 0 else "")
        return f"{p} ({len(rows)} isi" + (f", {hidden} rahasia disembunyikan" if hidden else "") + ")\n" + out

    def read_file(self, p: Path, last=None, start=None) -> str:
        with open(p, "rb") as f:
            if b"\0" in f.read(1024):
                return f"{p} file biner ({p.stat().st_size / 1024:.0f} KB), tidak bisa dibaca sebagai teks"
            if last:
                f.seek(max(0, p.stat().st_size - 256 * 1024))
                lines = f.read().decode("utf-8", "replace").splitlines()[-max(1, min(int(last), 300)):]
                return "\n".join(lines)[-TOOL_CHARS:]
            f.seek(0)
            first = max(1, int(start or 1))
            out = []
            for i, raw in enumerate(f, 1):
                if i >= first:
                    out.append(raw.decode("utf-8", "replace").rstrip("\n"))
                if sum(map(len, out)) > TOOL_CHARS:
                    out.append(f"... (terpotong; lanjutkan dengan dari_baris={i + 1})")
                    break
            return "\n".join(out) or "(kosong)"

    def run_script(self, name: str) -> str:
        if name not in self.scripts:
            return f"script '{name}' tidak ada di daftar yang diizinkan"
        _what, argv, cwd, timeout = self.scripts[name]
        try:
            r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=self.env(),
                               errors="replace")
        except subprocess.TimeoutExpired:
            return f"berhenti: lebih dari {timeout} detik"
        return f"exit {r.returncode}\n{(r.stdout + r.stderr)[-TOOL_CHARS:]}"
