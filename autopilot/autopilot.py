#!/usr/bin/env python3
"""Autopilot: a weekly loker batch from upload to WhatsApp, on the VPS.

The laptop scrapes and uploads ``inbox/batch-<date>.tar`` (weekly.sh).
Task Scheduler runs ``autopilot.py tick`` every 10 minutes. A tick does at
most one long step and keeps its progress in ``state/``, so a reboot or a
killed run resumes where it stopped:

    clean (up to 4 passes while the clean reports BUDGET HABIS)
      -> if any post fell back to text: wait for the Gemini free-tier reset,
         then clean again (vision), as loker-search/scripts/clean_all.sh does
      -> publish: preview, strict audit, rank, pick dblp/db-p/d-lp/-blp,
         submit to portal.example
    and, Monday-Saturday 09:00-16:00 WIB, the WhatsApp confirmations:
    rebuild the queue, then wa_confirm send --channel playwright (25 a day).

Clean and WhatsApp never run at the same time: the VPS has 3 GB and another
project's Chrome on it. 2026-12-04 the owner allowed going over 70% RAM on
that condition, with a Telegram alert above 85%. Below 300 MB of free commit
our own job is stopped, so the other project never runs out of memory.

Telegram: alerts and summaries go to TELEGRAM_CHAT_ID;
/status, /loginwa and /teswa are answered within seconds: ``autopilot.py listen``
(its own task) long-polls Telegram, files each message in state/telegram-inbox
and starts a tick. Token and chat id: portal-autofill/.env.

    python autopilot.py tick                      # what Task Scheduler runs
    python autopilot.py listen                    # Telegram listener (task loker-telegram)
    python autopilot.py status                    # the /status text
    python autopilot.py wa-login                  # open WhatsApp Web for a QR scan
    python autopilot.py enqueue 2026-11-30 --step publish --dry-run
    python autopilot.py pair-telegram             # the one-time link that sets TELEGRAM_CHAT_ID
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import re
import shutil
import signal
import ssl
import subprocess
import sys
import time
import traceback
import urllib.parse
import urllib.request
from pathlib import Path

import flyer
from batch_files import batch_files
from assistant import BOT_NAME, Assistant

HERE = Path(__file__).resolve().parent
BASE = HERE.parent                      # /opt/loker on the VPS (C:\loker until 2026-12-06)
LS = BASE / "loker-search"
KA = BASE / "portal-autofill"
INBOX, STATE, LOGS = HERE / "inbox", HERE / "state", HERE / "logs"

WIB = dt.timezone(dt.timedelta(hours=7), "WIB")       # Indonesia has no DST
CODES = ("dblp", "db-p", "d-lp", "-blp")              # 2026-12-04: submitted without asking
WA_DAYS, WA_FROM, WA_UNTIL = range(6), 9, 16          # Monday-Saturday, 09:00-16:00 WIB
WA_CAP = 25
WA_SEND = ["--channel", "playwright", "--limit", str(WA_CAP), "--daily-cap", str(WA_CAP),
           "--delay", "60", "--delay-max", "120", "--until", f"{WA_UNTIL:02d}:00",
           "--login-wait", "0"]                       # logged out: stop and pause, /loginwa resumes
MAX_PASSES = 4
RAM_ALERT_PCT = 85
COMMIT_FLOOR_MB = 300
POLL_S = 2      # memory guard: Chrome took 200+ MB between two 20 s samples (2026-12-04)
LISTEN_S = 30   # Telegram long poll
COMMANDS = (("status", "ringkasan autopilot"), ("loginwa", "buka WhatsApp Web di VPS untuk scan QR"),
            ("teswa", "08xxxxxxxxxx: pesan uji WA ke nomor kamu sendiri"),
            ("ingat", "<fakta>: bot mengingatnya (tanpa teks: daftar ingatan)"),
            ("lupa", "<nomor>: hapus satu ingatan bot"),
            ("manual", "matikan mode Auto: tanya dulu tiap buka file"),
            ("eval", "ukur skor semua model AI di 24 post uji (±30 menit)"),
            ("flyer", "daftar flyer manual dan statusnya"),
            ("selesai", "flyer: semua gambar sudah terkirim, mulai proses"),
            ("batal", "flyer: hentikan pengumpulan gambar atau mode edit"))
TICK_COMMANDS = ("/status", "/loginwa", "/teswa")     # the rest of "/..." and plain texts: assistant.py
LOW_MEMORY, TIMED_OUT = -201, -202
WA_UNTESTED = "belum dites"   # after the first login: one message to the owner before any employer
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

for _stream in (sys.stdout, sys.stderr):   # an ssh console on Windows is cp1252; pythonw has none
    if _stream is not None and hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def now_wib() -> dt.datetime:
    return dt.datetime.now(WIB)


def log(msg: str) -> None:
    LOGS.mkdir(parents=True, exist_ok=True)
    line = f"{now_wib():%Y-%m-%d %H:%M:%S} {msg}"
    with open(LOGS / f"autopilot-{now_wib():%Y-%m}.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")
    print(line, flush=True)   # nothing under pythonw (Task Scheduler)


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def read_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    with contextlib.suppress(OSError):
        for line in path.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and not key.startswith("#"):
                env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def grab(pattern: str, text: str, default=None):
    m = re.search(pattern, text, re.M)
    return int(m.group(1)) if m else default


def tail(text: str, n: int = 6) -> str:
    return "\n".join(text.strip().splitlines()[-n:])[-900:]


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

def tls() -> ssl.SSLContext:
    """Windows roots plus certifi's. Windows fetches a missing root only for its own TLS
    (Schannel), so Python alone failed on api.telegram.org's new GoDaddy root (2026-12-04)."""
    ctx = ssl.create_default_context()
    with contextlib.suppress(ImportError):
        import certifi                      # comes with curl_cffi
        ctx.load_verify_locations(certifi.where())
    return ctx


class Telegram:
    def __init__(self) -> None:
        env = read_env(KA / ".env")
        self.token = os.environ.get("TELEGRAM_TOKEN") or env.get("TELEGRAM_TOKEN", "")
        self.chat = os.environ.get("TELEGRAM_CHAT_ID") or env.get("TELEGRAM_CHAT_ID", "")

    def _call(self, method: str, http_timeout: float = 30, **params) -> dict:
        req = urllib.request.Request(f"https://api.telegram.org/bot{self.token}/{method}",
                                     data=urllib.parse.urlencode(params).encode())
        with urllib.request.urlopen(req, timeout=http_timeout, context=tls()) as r:
            return json.load(r)

    def send(self, text: str) -> int | None:
        """Returns the message id (None when it could not be sent)."""
        log("TG " + text.replace("\n", " | ")[:300])
        if not (self.token and self.chat):
            return None
        try:
            res = self._call("sendMessage", chat_id=self.chat, text=text[:4000], disable_web_page_preview="true")
            return res["result"]["message_id"]
        except Exception as exc:      # a notification must never stop the pipeline
            log(f"telegram gagal: {type(exc).__name__}: {exc}")
            return None

    def edit(self, message_id: int, text: str) -> None:
        if not (self.token and self.chat):
            return
        try:
            self._call("editMessageText", chat_id=self.chat, message_id=message_id, text=text[:4000],
                       disable_web_page_preview="true")
        except Exception as exc:
            log(f"telegram edit gagal: {type(exc).__name__}: {exc}")

    def photo(self, png: bytes, caption: str, edit: int | None = None) -> int | None:
        """Send a picture, or swap it into message ``edit``; returns the message id."""
        if not (self.token and self.chat):
            return None
        b = os.urandom(16).hex()
        fields = {"chat_id": self.chat}
        if edit:
            method, fields["message_id"] = "editMessageMedia", edit
            fields["media"] = json.dumps({"type": "photo", "media": "attach://pic", "caption": caption})
        else:
            method, fields["caption"], fields["photo"] = "sendPhoto", caption, "attach://pic"
        body = b"".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                        for k, v in fields.items())
        body += (f'--{b}\r\nContent-Disposition: form-data; name="pic"; filename="qr.png"\r\n'
                 f"Content-Type: image/png\r\n\r\n").encode() + png + f"\r\n--{b}--\r\n".encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{self.token}/{method}", data=body,
                                     headers={"Content-Type": f"multipart/form-data; boundary={b}"})
        try:
            with urllib.request.urlopen(req, timeout=30, context=tls()) as r:
                res = json.load(r)["result"]
            return edit or res["message_id"]
        except Exception as exc:
            log(f"telegram foto gagal: {type(exc).__name__}: {exc}")
            return edit

    def updates(self, wait: int = 0) -> list[dict]:
        """The raw updates (a "message" or a "callback_query" each). Only the listener
        calls this: Telegram allows one getUpdates caller at a time."""
        if not self.token:
            return []
        st = load_json(STATE / "telegram.json", {})
        try:
            res = self._call("getUpdates", http_timeout=wait + 30, offset=st.get("offset", 0), timeout=wait)
        except Exception as exc:
            log(f"telegram getUpdates gagal: {type(exc).__name__}: {exc}")
            return []
        ups = res.get("result", [])
        for u in ups:
            st["offset"] = u["update_id"] + 1
        save_json(STATE / "telegram.json", st)
        return ups

    def commands(self) -> list[str]:
        """The owner's texts the listener filed, oldest first; each is read once."""
        texts = []
        for f in sorted((STATE / "telegram-inbox").glob("*.txt")):
            texts.append(f.read_text(encoding="utf-8"))
            f.unlink()
        return texts


tg = Telegram()


def alert_every(key: str, text: str, seconds: float) -> None:
    seen = load_json(STATE / "alerts.json", {})
    if time.time() - seen.get(key, 0) >= seconds:
        seen[key] = time.time()
        save_json(STATE / "alerts.json", seen)
        tg.send(text)


# ---------------------------------------------------------------------------
# running a child: memory guard, Telegram commands, log watching
# ---------------------------------------------------------------------------

def memory() -> tuple[int, int]:
    """(RAM in use %, memory that can still be committed, MB)."""
    if os.name == "nt":
        import ctypes

        class Status(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong)] + [
                (n, ctypes.c_ulonglong) for n in ("total_phys", "avail_phys", "total_commit", "avail_commit",
                                                  "total_virtual", "avail_virtual", "avail_ext")]
        s = Status()
        s.dwLength = ctypes.sizeof(Status)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(s))
        # The pagefile grows on demand up to its set maximum (C: 6144-8192 MB since 2026-12-04), so
        # the commit limit of the moment is not the ceiling.
        # shortcut: counts free space of C: only; check each pagefile's drive if one ever moves.
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management") as k:
                pf_max = pagefile_max_mb(winreg.QueryValueEx(k, "PagingFiles")[0])
        except OSError:
            pf_max = 0
        grow = max(0, pf_max - ((s.total_commit - s.total_phys) >> 20))
        grow = min(grow, shutil.disk_usage("C:\\").free >> 20)
        return int(s.dwMemoryLoad), int(s.avail_commit >> 20) + grow
    info = {k: int(v.split()[0]) for k, v in
            (line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())}
    return 100 - 100 * info["MemAvailable"] // info["MemTotal"], info["MemAvailable"] >> 10


def pagefile_max_mb(entries: list[str]) -> int:
    """Sum of the set maxima in PagingFiles ("C:\\pagefile.sys 6144 8192"); 0 when Windows sizes them."""
    return sum(int(p[2]) for p in (e.split() for e in entries) if len(p) == 3 and p[2].isdigit())


def python_exe() -> str:
    exe = Path(sys.executable)
    console = exe.with_name("python.exe")    # pythonw has no stdout for the children to inherit
    return str(console if exe.name.lower() == "pythonw.exe" and console.exists() else exe)


def child_env() -> dict[str, str]:
    # TZ: the VPS clock is US Pacific; with this, every "today" in the children
    # (expiry checks, the WhatsApp daily cap) is the WIB date.
    return {**os.environ, "TZ": "WIB-7", "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"}


def kill_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":   # Chrome hangs below the Playwright child: take the whole tree, ours only
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)
    else:   # its own session (run starts it so): Chrome and Playwright's driver go with it
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(Exception):
        proc.wait(timeout=60)


def run(args: list[str], cwd: Path, log_path: Path, what: str, timeout_h: float = 12.0,
        watch=None) -> tuple[int, str]:
    """Run a child into ``log_path``; returns (exit code, what it printed)."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    start = log_path.stat().st_size if log_path.exists() else 0
    with open(log_path, "a", encoding="utf-8") as out:
        out.write(f"MULAI {now_wib():%Y-%m-%d %H:%M:%S} {what}\n")
        out.flush()
        proc = subprocess.Popen(args, cwd=cwd, stdout=out, stderr=subprocess.STDOUT, env=child_env(),
                                creationflags=NO_WINDOW, start_new_session=os.name != "nt")
        peak, floor = memory()
        seen, warned = start, False
        deadline = time.time() + timeout_h * 3600
        while True:
            try:
                rc = proc.wait(timeout=POLL_S)
                break
            except subprocess.TimeoutExpired:
                pass
            load, commit = memory()
            peak, floor = max(peak, load), min(floor, commit)
            if commit < COMMIT_FLOOR_MB:
                kill_tree(proc)
                rc = LOW_MEMORY
                tg.send(f"⛔ Maaf, {what} aku hentikan dulu ya. Memori VPS tinggal {commit} MB, dan aku nggak mau "
                        "project lain di VPS ini ikut kesusahan. Nanti aku coba lagi 30 menit lagi.")
                break
            if load >= RAM_ALERT_PCT and not warned:
                warned = True   # once per step: a clean pass can sit above 85% for hours
                tg.send(f"⚠️ Hmm... RAM VPS sudah {load}% waktu {what}. Batas peringatannya {RAM_ALERT_PCT}%, "
                        "jadi aku kabari dulu, ya.")
            if time.time() > deadline:
                kill_tree(proc)
                rc = TIMED_OUT
                tg.send(f"⛔ {what} sudah jalan lebih dari {timeout_h:g} jam, jadi aku hentikan. Sepertinya ada yang "
                        "macet; tolong dicek, ya.")
                break
            answer_commands(busy_with=what)
            seen = _watch(log_path, seen, watch)
        _watch(log_path, seen, watch)
        out.write(f"EXITCODE={rc} {now_wib():%Y-%m-%d %H:%M:%S}\n")
    log(f"{what}: exit {rc}; RAM puncak {peak}%, commit tersisa terendah {floor} MB")
    with open(log_path, "rb") as f:
        f.seek(start)
        return rc, f.read().decode("utf-8", "replace")


def _watch(path: Path, offset: int, watch) -> int:
    """Hand ``watch`` the whole lines written since ``offset`` (a byte position)."""
    if watch is None:
        return offset
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read()
    cut = data.rfind(b"\n") + 1
    if cut:
        watch(data[:cut].decode("utf-8", "replace"))
    return offset + cut


# ---------------------------------------------------------------------------
# reading what the tools print
# ---------------------------------------------------------------------------

def clean_alerts(text: str) -> list[tuple[str, str]]:
    """(dedup key, Telegram text) for what the owner wants to hear about."""
    found = []
    for m in re.finditer(r"^(\S+): jatah habis, istirahat (\d+) menit", text, re.M):
        found.append((f"quota:{m[1]}", f"⚠️ Kuota {m[1]} habis, istirahat {m[2]} menit. Tenang, clean tetap lanjut pakai model lain."))
    for m in re.finditer(r"^(\S+): HTTP (\d{3}): (.*)$", text, re.M):
        if m[2] != "429":
            found.append((f"http:{m[1]}:{m[2]}", f"❗ Ah, {m[1]} menjawab HTTP {m[2]}: {m[3][:200]}"))
    if "BUDGET HABIS" in text:
        found.append(("budget", "⚠️ BUDGET HABIS: batas token harian clean sudah tercapai. Nggak apa-apa, pass berikutnya menyusul."))
    if "Traceback (most recent call last)" in text:
        found.append(("crash", "❗ Ehh, clean crash (ada Traceback). Maaf... tolong lihat log-nya di VPS, ya."))
    return found


class CleanBoard:
    """One Telegram message per clean pass, edited as the log grows: province x/35,
    loker so far, which models are resting, tokens, RAM. 2026-12-06: one evening
    sent twelve separate "kuota habis" messages. Errors still get their own message."""
    EVERY_S = 60

    def __init__(self, title: str) -> None:
        self.title, self.msg, self.text, self.shown = title, None, "", 0.0
        self.models: list[str] = []
        self.paused: dict[str, float] = {}      # model -> when its quota is back (epoch)
        self.at = self.total = self.loker = self.siap = self.tokens = 0
        self.prov, self.seen = "", set()

    def __call__(self, new: str) -> None:
        for key, text in clean_alerts(new):
            if key not in self.seen and not key.startswith(("quota:", "budget")):
                self.seen.add(key)
                tg.send(text)
        if m := re.search(r"^\[LLM\] vision: (.*?) \(", new, re.M):
            self.models = [x.strip() for x in m[1].split(",")]
        for m in re.finditer(r"^(\S+): jatah habis, istirahat (\d+) menit", new, re.M):
            self.paused[m[1]] = time.time() + int(m[2]) * 60
        for m in re.finditer(r"^\[PROV (\d+)/(\d+)\] (.*?) \| token (\d+)", new, re.M):
            self.at, self.total, self.prov, self.tokens = int(m[1]), int(m[2]), m[3], int(m[4])
        s = clean_summary(new)
        self.loker, self.siap = self.loker + s["loker"], self.siap + s["siap"]
        if m := re.search(r"\| token (\d+)\+(\d+) \|", new):
            self.tokens = int(m[1]) + int(m[2])
        self.render()

    def body(self, end: str = "") -> str:
        where = end or (f"{self.at}/{self.total} (sedang: {self.prov})" if self.total else "menyiapkan...")
        lines = [self.title, f"Provinsi: {where}", f"Loker: {self.loker} diproses · {self.siap} siap entry"]
        if self.models:
            now = time.time()
            lines.append("Model: " + " · ".join(
                m.split("/")[-1] + (f" ⏸ s/d {dt.datetime.fromtimestamp(self.paused[m], WIB):%H:%M}"
                                    if self.paused.get(m, 0) > now else " ✅") for m in self.models))
        lines.append(f"Token: {self.tokens / 1e6:.2f} jt · RAM {memory()[0]}% · {now_wib():%H:%M} WIB")
        return "\n".join(lines)

    def render(self, end: str = "") -> None:
        if not end and time.time() - self.shown < self.EVERY_S:
            return
        text = self.body(end)
        if text == self.text:
            return
        self.text, self.shown = text, time.time()
        if self.msg is None:
            self.msg = tg.send(text)
        else:
            tg.edit(self.msg, text)


def stopped_at(text: str) -> str:
    """The province clean was in when the strong models ran out ("20/35 (Lampung)")."""
    head = text.split("MODEL KUAT HABIS", 1)[0]
    m = re.findall(r"^\[PROV (\d+/\d+)\] (.*?) \|", head, re.M)
    return f"{m[-1][0]} ({m[-1][1]})" if m else "?"


def clean_summary(text: str) -> dict:
    rows = re.findall(r"^\S.*?\s(\d+) loker \|\s+(\d+) siap entry", text, re.M)
    return {"provinsi": len(rows), "loker": sum(int(r[0]) for r in rows),
            "siap": sum(int(r[1]) for r in rows), "fallback": grab(r"fallback teks (\d+)", text, 0)}


def pick_rows(tsv_text: str) -> tuple[list[dict], list[str], dict[str, int]]:
    """Rows of rank_ready_by_completeness's TSV with a code in CODES, as the
    {source_url, title} pick file; plus the picked rows that carry a note."""
    rows = [line.split("\t") for line in tsv_text.splitlines()[1:] if line.strip()]
    chosen = [r for r in rows if len(r) > 6 and r[1] in CODES]
    picks = [{"source_url": r[6], "title": r[2]} for r in chosen]
    noted = [f"{r[2]} — {r[3]}: {r[7]}" for r in chosen if len(r) > 7 and r[7].strip()]
    return picks, noted, {c: sum(1 for r in chosen if r[1] == c) for c in CODES}


def ringkasan(text: str) -> dict:
    m = re.search(r"^RINGKASAN (.*)$", text, re.M)
    return dict(kv.split("=", 1) for kv in m[1].split(" ")) if m else {}


def wa_due(now: dt.datetime) -> bool:
    return now.weekday() in WA_DAYS and WA_FROM <= now.hour < WA_UNTIL


# ---------------------------------------------------------------------------
# batches
# ---------------------------------------------------------------------------

def batch_path(date: str) -> Path:
    return STATE / f"batch-{date}.json"


def batches() -> list[dict]:
    return [load_json(p, {}) for p in sorted(STATE.glob("batch-*.json"))]


def save_batch(st: dict) -> None:
    save_json(batch_path(st["date"]), st)


def ocr_share(date: str) -> tuple[int, int]:
    """(posts with images whose OCR read text, posts with images) in a received batch."""
    ok = total = 0
    for f in (LS / "data" / "processed" / date).glob("*.json"):
        for r in (load_json(f, {}) or {}).get("records") or []:
            if r.get("image_urls"):
                total += 1
                ok += r.get("ocr_status") == "ok"
    return ok, total


def receive_inbox() -> None:
    for tar in sorted(INBOX.glob("batch-*.tar")):
        name = tar.name.removeprefix("batch-").removesuffix(".tar")
        dry = name.endswith(".uji")          # weekly.sh push --uji: everything but the submit
        date = name.removesuffix(".uji")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            continue
        res = subprocess.run(["tar", "-xf", str(tar), "-C", str(LS)], capture_output=True, text=True,
                             creationflags=NO_WINDOW)
        if res.returncode:
            tar.rename(tar.with_name(tar.name + ".rusak"))
            tg.send(f"❗ Aduh, {tar.name} gagal aku bongkar: {res.stderr.strip()[-300:]}")
            continue
        tar.unlink()
        n = len(list((LS / "data" / "processed" / date).glob("*.json")))
        save_batch({"date": date, "step": "clean", "tag": "pass", "pass": 1, "fails": 0, "dry_run": dry,
                    "received": now_wib().isoformat(timespec="seconds")})
        ok, total = ocr_share(date)
        tg.send(f"📥 Batch {date} sudah sampai ({n} provinsi){' — UJI, tanpa submit' if dry else ''}. "
                "Aku mulai clean sekarang, ya!"
                # 2026-10-23..12-06 OCR read ~1% of posts unnoticed (onnxruntime missing on the laptop)
                + (f"\n⚠️ Tapi OCR cuma berhasil di {ok} dari {total} post bergambar. OCR di laptop kemungkinan "
                   "rusak (cek log scrape); tanpa teks OCR, email/nomor yang hanya ada di gambar bisa terbuang."
                   if total and ok < total / 2 else ""))


def fail(st: dict, what: str, text: str) -> None:
    st["fails"] = st.get("fails", 0) + 1
    if st["fails"] >= 3:
        st["failed_step"], st["step"] = st["step"], "error"
        tg.send(f"❌ Batch {st['date']}: {what} gagal 3 kali. Maaf, batch ini aku hentikan dulu dan perlu "
                f"kamu cek.\n{tail(text)}")
    else:
        st["retry_at"] = time.time() + 1800
        tg.send(f"⚠️ Batch {st['date']}: {what} gagal (percobaan {st['fails']}/3). Aku coba lagi 30 menit "
                f"lagi, ya.\n{tail(text)}")
    save_batch(st)


def seconds_to_gemini_reset() -> int:
    """Until midnight US Pacific, when Gemini's free tier resets (15:00 WIB in
    winter, 14:00 in summer); same rule as loker-search's
    llm_transport.seconds_until_pacific_midnight. Needs tzdata on Windows."""
    from zoneinfo import ZoneInfo
    la = dt.datetime.now(ZoneInfo("America/Los_Angeles"))
    midnight = (la + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return int((midnight - la).total_seconds())


def step_clean(st: dict) -> None:
    date, tag, n = st["date"], st["tag"], st["pass"]
    logs = LS / "data" / "logs"
    if tag == "vision" and n == 1:
        done, backup = LS / "data" / "clean" / date, LS / "data" / "clean" / f"{date}.before-vision-rerun"
        if done.is_dir() and not backup.exists():
            shutil.copytree(done, backup)
    log_path = logs / f"clean-{date}.{tag}{n}.log"
    log_path.unlink(missing_ok=True)       # a pass a reboot cut short starts over
    board = CleanBoard(f"🧹 Clean batch {date} · {'vision ' if tag == 'vision' else ''}pass {n}")
    rc, text = run([python_exe(), "-m", "src", "clean", "--date", date], LS, log_path,
                   f"clean {date} {tag} {n}", watch=board)
    board.render(end="selesai ✅" if rc == 0 else f"berhenti (kode {rc})")
    if rc == LOW_MEMORY:
        st["retry_at"] = time.time() + 1800
        return save_batch(st)
    if rc != 0:
        return fail(st, f"clean {tag} pass {n}", text)
    st["fails"] = 0
    s = clean_summary(text)
    done = f"{s['loker']} loker, {s['siap']} siap entry, fallback teks {s['fallback']}"
    if "MODEL KUAT HABIS" in text:
        # Only models scoring below min_score were left (loker-search config/model_scores.json):
        # the rest of this pass was read without AI. Same pass again after the reset; what the
        # strong models already read is in the answer cache, so nothing is paid twice.
        wait = seconds_to_gemini_reset() + 300
        st.update({"step": "wait_reset", "pass": n + 1, "wait_until": time.time() + wait})
        at = now_wib() + dt.timedelta(seconds=wait)
        tg.send(f"⏸️ Batch {date}: model AI yang kuat (skor ≥ 50) sudah habis kuotanya di provinsi "
                f"{stopped_at(text)}. Model yang tersisa terlalu lemah, jadi clean aku hentikan dulu. "
                f"Aku lanjutkan sekitar {at:%a %H:%M} WIB setelah kuota reset. Yang sudah terbaca tersimpan, "
                "jadi nggak diulang.")
        return save_batch(st)
    if "BUDGET HABIS" in text and n < MAX_PASSES:
        st["pass"] = n + 1
        tg.send(f"🧹 Batch {date}: clean{' vision' if tag == 'vision' else ''} pass {n} selesai ({done}). "
                f"Pass {n + 1} menyusul, ya.")
        return save_batch(st)
    texts = [text] if tag == "vision" else [
        (logs / f"clean-{date}.pass{i}.log").read_text(encoding="utf-8", errors="replace") for i in range(1, n + 1)]
    fell_back = any(re.search(r"fallback teks [1-9]", t) for t in texts)
    if tag == "pass" and fell_back:
        wait = seconds_to_gemini_reset() + 300
        st.update({"step": "wait_reset", "tag": "vision", "pass": 1, "wait_until": time.time() + wait})
        at = now_wib() + dt.timedelta(seconds=wait)
        tg.send(f"🧹 Batch {date}: clean selesai ({done}). Ada post yang jatuh ke teks, jadi nanti aku clean "
                f"ulang dengan vision setelah kuota Gemini reset, sekitar {at:%a %H:%M} WIB.")
    else:
        st["step"] = "publish"
        note = " Hmm, masih ada yang fallback teks setelah vision." if tag == "vision" and fell_back else ""
        tg.send(f"🧹 Batch {date}: clean{' vision' if tag == 'vision' else ''} selesai ({done}).{note} "
                "Sekarang lanjut kirim ke portal!")
    save_batch(st)


def step_publish(st: dict) -> None:
    date, py, dry = st["date"], python_exe(), st.get("dry_run", False)
    log_path = LOGS / f"publish-{date}.log"
    rc, text = run([py, "-m", "src.main", "--date", date, "--refresh-posted"], KA, log_path, "preview", 1)
    if rc:
        return fail(st, "preview", text)
    ready = grab(r"siap dikirim\s*:\s*(\d+)", text)
    rc, text = run([py, "scripts/strict_audit.py", f"out/preview-{date}.json", "--pick", "2000",
                    "--out", f"out/pickall-{date}.json"], KA, log_path, "strict audit", 1)
    if rc:
        return fail(st, "strict audit", text)
    rc, text = run([py, "scripts/rank_ready_by_completeness.py", f"out/preview-{date}.json", f"out/pickall-{date}.json",
                    f"out/ready-{date}.tsv", f"out/ready-{date}.md"], KA, log_path, "ranking", 1)
    if rc:
        return fail(st, "ranking", text)
    audited = grab(r"^(\d+) rows;", text)
    picks, noted, per_code = pick_rows((KA / "out" / f"ready-{date}.tsv").read_text(encoding="utf-8"))
    pick_file = KA / "out" / f"pick-auto-{date}.json"
    save_json(pick_file, picks)
    ok = failed = would = 0
    if picks:
        args = [py, "-m", "src.main", "--date", date, "--pick", f"out/{pick_file.name}",
                "--limit", str(len(picks)), "--delay", "4", "--refresh-posted" if dry else "--submit"]
        rc, text = run(args, KA, log_path, "submit (uji, tanpa kirim)" if dry else "submit", 6)
        if rc:
            return fail(st, "submit", text)
        if dry:
            would = grab(r"siap dikirim\s*:\s*(\d+)", text, 0)
        else:
            ok, failed = grab(r"berhasil:\s*(\d+)", text, 0), grab(r"gagal:\s*(\d+)", text, 0)
    st.update(step="done", fails=0, published={"preview": ready, "audit": audited, "picked": len(picks),
                                               "ok": ok, "failed": failed, "dry_run_new": would})
    save_batch(st)
    lines = [f"{'🧪 UJI (tanpa kirim) ' if dry else '✅ Yay! '}Batch {date} ke portal",
             f"• Preview siap: {ready} · lolos strict audit: {audited}",
             "• Dipilih " + ", ".join(f"{c} {n}" for c, n in per_code.items()) + f" = {len(picks)}",
             f"• Akan terkirim (baris baru): {would}" if dry else f"• Submit: berhasil {ok}, gagal {failed}"]
    if noted:
        lines.append(f"• Baris bercatatan (tetap aku kirim, tolong dicek, ya): {len(noted)}")
        lines += [f"   - {n[:200]}" for n in noted[:10]]
    tg.send("\n".join(lines))


def advance_batches() -> None:
    """One step of the oldest batch that has work it can do now."""
    for st in batches():
        if st.get("step") in ("done", "error") or st.get("retry_at", 0) > time.time():
            continue
        if st["step"] == "wait_reset":
            if time.time() < st["wait_until"]:
                continue
            st["step"] = "clean"
            save_batch(st)
        if st["step"] == "clean":
            return step_clean(st)
        if st["step"] == "publish":
            return step_publish(st)


def prune_images() -> None:
    """Flyer images of batches older than 14 days, unless a newer batch uses them."""
    cutoff = (now_wib().date() - dt.timedelta(days=14)).isoformat()
    every = batches()
    old = [s for s in every if s["date"] < cutoff and s.get("step") == "done" and "images_pruned" not in s]
    if not old:
        return
    keep = {p for s in every if s["date"] >= cutoff for p in _images(s["date"])}
    for st in old:
        gone = 0
        for p in _images(st["date"]) - keep:
            with contextlib.suppress(OSError):
                (LS / p).unlink()
                gone += 1
        st["images_pruned"] = gone
        save_batch(st)
        log(f"batch {st['date']}: {gone} gambar lama dihapus")


def _images(date: str) -> set[Path]:
    with contextlib.suppress(SystemExit):
        return {p for p in batch_files(date, LS) if p.suffix == ".img"}
    return set()


# ---------------------------------------------------------------------------
# WhatsApp
# ---------------------------------------------------------------------------

def wa_counts() -> tuple[int, int]:
    """(sent today WIB, queue entries not yet messaged)."""
    sent = load_json(KA / "out" / "wa-sent.json", [])
    today = now_wib().date().isoformat()
    n_today = sum(1 for s in sent if str(s.get("sent_at", ""))[:10] == today and s.get("channel") != "tidak-terdaftar")
    done = {s.get("phone") for s in sent}
    left = sum(1 for q in load_json(KA / "out" / "wa-queue.json", []) if q.get("phone") not in done)
    return n_today, left


def wa_step() -> bool:
    """Today's WhatsApp run, when it is due; True when it took the tick."""
    today = now_wib().date().isoformat()
    wa = load_json(STATE / "wa.json", {"paused": "belum login"})
    if wa.get("paused") or wa.get("done") == today or wa.get("retry_at", 0) > time.time():
        return False
    py = python_exe()
    log_path = LOGS / f"wa-{today}.log"
    if wa.get("built") != today:
        rc, text = run([py, "-m", "src.wa_confirm", "build", "--show", "0"], KA, log_path, "antrean WA", 1)
        if rc == 0:
            wa["built"] = today
        else:
            tg.send(f"⚠️ Antrean WA gagal aku susun ulang, jadi aku pakai antrean yang lama dulu.\n{tail(text)}")
    n_today, left = wa_counts()
    if n_today >= WA_CAP:
        wa["done"] = today
    elif not left:
        wa["retry_at"] = time.time() + 3600          # nothing queued: look again in an hour
    if n_today >= WA_CAP or not left:
        save_json(STATE / "wa.json", wa)
        return False
    seen: set = set()

    rc, text = run([py, "-m", "src.wa_confirm", "send", *WA_SEND], KA, log_path, "WA", 8)
    r = ringkasan(text)
    n_today, left = wa_counts()
    if warned := wa_warnings(text):   # sent before any halt notice: these went out either way
        tg.send(warned)
    if rc == 3:
        halt = r.get("halt", "?")
        if halt.startswith("logout") or "QR" in halt:
            wa["paused"] = "logout"
            tg.send(f"⛔ WA berhenti: {halt}. Aku jeda dulu sampai login lagi. Kirim /loginwa, nanti QR-nya "
                    "aku kirim ke sini.")
        else:
            wa["done"] = today
            tg.send(f"⛔ WA aku hentikan untuk hari ini: {halt}. Terkirim {r.get('terkirim', 0)}, "
                    f"gagal {r.get('gagal', 0)}. Screenshot-nya ada di portal-autofill/out/ di VPS."
                    + "".join("\n" + x for x in wa_failures(text)))
    elif rc == 0:
        if n_today >= WA_CAP or "jam kirim habis" in text:
            wa["done"] = today
        else:
            wa["retry_at"] = time.time() + 3600
        if r:
            tg.send(f"💬 Laporan WA: {r.get('terkirim', 0)} terkirim, {r.get('tidak_terdaftar', 0)} nomor tidak "
                    f"terdaftar, {r.get('gagal', 0)} gagal. Hari ini {n_today}/{WA_CAP}; antrean tinggal {left} nomor."
                    + (" Kerjaan WA hari ini beres! Ahh, rasanya pengin makan kue..." if wa.get("done") == today else "")
                    + "".join("\n" + x for x in wa_failures(text)))
    else:
        wa["retry_at"] = time.time() + 1800
        if rc != LOW_MEMORY:
            tg.send(f"❗ WA error (kode {rc}). Aku coba lagi 30 menit lagi, ya.\n{tail(text)}")
    save_json(STATE / "wa.json", wa)
    return True


QR_CAPTION = ("Ini QR-nya! Scan dari HP nomor marketer: WhatsApp → Perangkat tertaut → Tautkan perangkat. "
              "Gambarnya aku perbarui sendiri tiap ±20 detik (maks. 15 menit).")


def wa_login() -> int:
    tg.send("📱 WhatsApp Web sudah aku buka di VPS. Tunggu sebentar, QR-nya segera aku kirim ke sini.")
    qr_file, shown = KA / "out" / "wa-qr.png", {"id": None, "mtime": 0.0}
    qr_file.unlink(missing_ok=True)

    def send_qr(_line: str) -> None:   # wa_confirm writes each new QR to out/wa-qr.png
        if qr_file.exists() and qr_file.stat().st_mtime != shown["mtime"]:
            shown["mtime"] = qr_file.stat().st_mtime
            shown["id"] = tg.photo(qr_file.read_bytes(), QR_CAPTION, shown["id"])

    rc, text = run([python_exe(), "-m", "src.wa_confirm", "login", "--wait", "900"], KA, LOGS / "wa-login.log",
                   "login WA", 0.5, watch=send_qr)
    qr_file.unlink(missing_ok=True)
    if shown["id"]:   # a stale QR is useless, but it is a login link: take it away
        with contextlib.suppress(Exception):
            tg._call("deleteMessage", chat_id=tg.chat, message_id=shown["id"])
    if rc == 0:
        wa = load_json(STATE / "wa.json", {})
        wa.pop("retry_at", None)
        if wa.get("tested"):
            wa.pop("paused", None)
            tg.send("✅ Yay, WhatsApp Web sudah login! WA otomatis aktif lagi (Senin–Sabtu 09.00–16.00 WIB).")
        else:
            wa["paused"] = WA_UNTESTED
            tg.send("✅ Yay, WhatsApp Web sudah login! Sebelum WA ke pemberi kerja jalan, kirim /teswa 08xxxxxxxxxx "
                    "(nomor HP kamu sendiri). Pesan pertama antrean + pesan lanjutannya aku kirim ke nomor itu dulu, biar kamu bisa lihat hasilnya.")
        save_json(STATE / "wa.json", wa)
    else:
        tg.send("❌ Login WhatsApp belum berhasil, QR-nya nggak di-scan dalam 15 menit. Nggak apa-apa, "
                "kirim /loginwa kalau mau coba lagi.")
    return rc


def wa_test(number: str) -> int:
    rc, text = run([python_exe(), "-m", "src.wa_confirm", "test", number], KA, LOGS / "wa-test.log", "tes WA", 0.25)
    if rc != 0:
        tg.send(f"❌ Maaf, pesan uji ke {number} gagal (kode {rc}).\n{tail(text)}")
        return rc
    wa = load_json(STATE / "wa.json", {})
    wa["tested"] = True
    if wa.get("paused") == WA_UNTESTED:
        wa.pop("paused")
    save_json(STATE / "wa.json", wa)
    tg.send(f"✅ Pesan uji sudah terkirim ke {number}, coba cek HP kamu! "
            + (f"WA masih dijeda: {wa['paused']}." if wa.get("paused") else
               "WA otomatis aktif (Senin–Sabtu 09.00–16.00 WIB)."))
    return 0


# ---------------------------------------------------------------------------
# status and commands
# ---------------------------------------------------------------------------

def status_text() -> str:
    now = now_wib()
    lines = [f"📊 Laporan {BOT_NAME}, {now:%a %d-%m %H:%M} WIB"]
    every = batches()
    for st in every:
        step = st.get("step")
        if step == "done" and st is not every[-1]:
            continue
        if step == "clean":
            what = f"clean {st['tag']} pass {st['pass']}"
        elif step == "wait_reset":
            what = f"menunggu reset Gemini sampai {dt.datetime.fromtimestamp(st['wait_until'], WIB):%a %H:%M} WIB"
        elif step == "done":
            p = st.get("published", {})
            what = f"selesai: {p.get('picked', 0)} dipilih, {p.get('ok', 0)} terkirim ke portal"
        else:
            what = {"publish": "kirim ke portal", "error": f"ERROR di {st.get('failed_step')}"}.get(step, step)
        if st.get("retry_at", 0) > time.time():
            what += f" (coba lagi {dt.datetime.fromtimestamp(st['retry_at'], WIB):%H:%M})"
        lines.append(f"• Batch {st['date']}: {what}")
    if not every:
        lines.append("• Belum ada batch. Aku tunggu kiriman dari laptop, ya.")
    n_today, left = wa_counts()
    paused = load_json(STATE / "wa.json", {"paused": "belum login"}).get("paused")
    hint = "kirim /teswa <nomor kamu>" if paused == WA_UNTESTED else "kirim /loginwa"
    window = (f"DIJEDA: {paused}, {hint}" if paused else
              "sedang jam kirim" if wa_due(now) else "jam kirim Senin–Sabtu 09.00–16.00 WIB")
    lines.append(f"• WA hari ini {n_today}/{WA_CAP}, antrean {left} nomor ({window})")
    load, commit = memory()
    free = shutil.disk_usage(BASE).free / 2**30
    lines.append(f"• RAM {load}% · memori tersisa {commit} MB · disk kosong {free:.1f} GB")
    auto = load_json(STATE / "chat.json", {}).get("auto")
    lines.append(f"• Buka file: {'mode Auto (tanpa tanya, /manual untuk mematikan)' if auto else 'tanya dulu'}")
    return "\n".join(lines)


HELP = ("Hmm, aku cuma paham perintah ini, ya:\n/status — ringkasan autopilot\n"
        "/loginwa — buka WhatsApp Web dan kirim QR-nya ke sini\n"
        "/teswa 08xxxxxxxxxx — kirim pesan uji WA ke nomor kamu sendiri\n"
        "/ingat <fakta> · /lupa <nomor> · /manual — ingatan dan izin file\n"
        "/eval — ukur skor model AI (hasil dikirim ke sini)\n"
        "Flyer dari pemberi kerja: kirim gambarnya ke sini (album atau satu-satu, sebaiknya sebagai File), "
        "link sumber di caption. /selesai kalau sudah semua · /flyer daftar · /batal\n"
        "Selain itu, ngobrol biasa saja! Aku bisa cek file dan log di VPS (dengan izinmu).")


#: What a failure line of wa_confirm means, and whether the next run tries again by itself.
WA_WHY = (
    ("tidak terdaftar", "nomor ini tidak terdaftar di WhatsApp (WhatsApp sendiri yang bilang). Tidak dicoba lagi."),
    ("percaya", "WhatsApp memunculkan peringatan \"Percaya orang/bisnis ini?\" tapi tombol \"Lanjutkan obrolan\" "
                "tidak ketemu (tampilan WhatsApp berubah?). Dicoba lagi otomatis; kalau terus begini, kabari aku."),
    ("tidak terisi", "chat tidak terbuka dalam 75 detik (WhatsApp Web lambat atau tertutup jendela lain). "
                     "Dicoba lagi otomatis di putaran berikutnya."),
    ("setelah enter", "pesan tidak muncul di chat setelah dikirim. Dicoba lagi otomatis."),
)


def wa_failures(text: str) -> list[str]:
    """One line per number that did not get its message, with why: "• RHE Group (+62...): ..."."""
    out, who = [], None
    for line in text.splitlines():
        if m := re.match(r"\[\d+/\d+\] (.*?) -- .* -- (\+\d+)", line.strip()):
            who = f"{m[1]} ({m[2]})"
        elif who and ("GAGAL:" in line or "tidak terdaftar di WhatsApp" in line):
            raw = line.split("GAGAL:", 1)[-1].strip()
            why = next((w for k, w in WA_WHY if k in raw.lower()), raw.split(": ", 1)[-1][:200])
            out.append(f"• {who}: {why}")
            who = None
    return out


def wa_warnings(text: str) -> str:
    """Numbers sent after clicking through WhatsApp's trust warning, with the vacancy to cross-check."""
    out, head = [], None
    for line in text.splitlines():
        if m := re.match(r"\[\d+/\d+\] (.*?) -- (.*) -- (\+\d+)", line.strip()):
            head = m
        elif head and "PERINGATAN WA:" in line:
            warn = re.search(r"'(.*?)'", line)
            loc = re.search(r"lokasi: (.*?) \|", line)
            links = re.findall(r"https://\S+", line)
            ig = [u for u in links if "instagram.com" in u]
            pv = [u for u in links if "job-preview" in u]
            out.append(f"• {head[1]} ({head[3]})\n  Posisi: {head[2]}\n  Lokasi: {loc[1] if loc else '-'}"
                       f"\n  WhatsApp bilang: \"{warn[1] if warn else '?'}\"\n  Flyer IG: {' '.join(ig) or '-'}"
                       + (f"\n  Preview portal: {pv[0]}" if pv else ""))
            head = None
    if not out:
        return ""
    return ("⚠️ Nomor ini tetap aku kirimi (Lanjutkan obrolan aku klik), tapi WhatsApp memberi peringatan untuk "
            "akunnya (nomor baru/bukan kontak, kadang pernah dilaporkan). Tolong crosscheck lowongannya, ya:\n\n"
            + "\n\n".join(out))


def answer_commands(busy_with: str | None = None) -> str | None:
    """Reply to the owner's commands; returns a WhatsApp job asked for now
    ("/loginwa" or "/teswa <number>")."""
    job = None
    for text in tg.commands():
        words = text.split()
        cmd = words[0].lower().split("@")[0] if words else ""
        if cmd == "/status":
            tg.send(status_text())
        elif cmd == "/teswa" and len(words) < 2:
            tg.send("Ah, nomornya belum ada. Format: /teswa 08xxxxxxxxxx (nomor HP kamu sendiri).")
        elif cmd in ("/loginwa", "/teswa"):
            if busy_with:
                tg.send(f"Sebentar ya, aku lagi {busy_with}. Kirim {cmd} lagi setelah selesai.")
            else:
                job = " ".join([cmd] + words[1:])   # "0813 9876 5432" stays one number
        else:
            tg.send(HELP)
    return job


# ---------------------------------------------------------------------------
# entry points
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def single_instance(name: str = "autopilot.lock"):
    """Only one autopilot process at a time (also guards the Chrome profile)."""
    STATE.mkdir(parents=True, exist_ok=True)
    f = open(STATE / name, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        yield False
        return
    try:
        yield True
    finally:
        f.close()   # releases the lock


def tick() -> int:
    with single_instance() as mine:
        if not mine:
            return 0
        try:
            INBOX.mkdir(parents=True, exist_ok=True)
            ensure_listener()
            cmd, _, arg = (answer_commands() or "").partition(" ")
            if cmd == "/loginwa":
                return wa_login()
            if cmd == "/teswa":
                return wa_test(arg)
            receive_inbox()
            prune_images()
            if flyer.pending():          # a flyer runner that died mid-way resumes
                schtask("loker-flyer")
            if wa_due(now_wib()) and wa_step():
                return 0
            advance_batches()
        except Exception:
            log(traceback.format_exc())
            alert_every("crash", f"❗ Ehh, autopilot error... Maaf, tolong dicek, ya:\n{tail(traceback.format_exc(), 8)}", 3600)
            return 1
    return 0


def pair_link() -> str:
    """A one-time t.me link; whoever opens it and presses Start gets the alerts.
    Only that chat is ever answered, so finding the bot is not enough."""
    st = load_json(STATE / "telegram.json", {})
    if not st.get("pair_code"):
        import secrets
        st["pair_code"] = secrets.token_urlsafe(12)
        save_json(STATE / "telegram.json", st)
    me = tg._call("getMe")["result"]["username"]
    return f"https://t.me/{me}?start={st['pair_code']}"


def schtask(name: str) -> None:
    """Start a scheduled job now; one still running is left alone (and keeps the lock)."""
    if os.name == "nt":
        subprocess.run(["schtasks", "/run", "/tn", name], capture_output=True, creationflags=NO_WINDOW)
    else:   # systemd units of install_systemd.sh; --no-block: never wait for a tick to finish
        subprocess.run(["systemctl", "start", "--no-block", f"{name}.service"], capture_output=True)


def ensure_listener() -> None:
    if time.time() - load_json(STATE / "listener.json", {}).get("alive", 0) > 3 * LISTEN_S + 60:
        schtask("loker-telegram")


def owners(msgs: list[dict]) -> list[dict]:
    """The owner's texts; anyone else is ignored."""
    return [m for m in msgs if str(m.get("chat", {}).get("id")) == str(tg.chat) and m.get("text")]


def for_tick(text: str) -> bool:
    return text.split()[0].lower().split("@")[0] in TICK_COMMANDS if text.split() else False


def file_commands(msgs: list[dict]) -> bool:
    """File the owner's /status, /loginwa, /teswa for the tick. True when something was filed."""
    box = STATE / "telegram-inbox"
    box.mkdir(parents=True, exist_ok=True)
    filed = False
    for m in owners(msgs):
        if for_tick(m["text"]):
            tmp = box / f"{m['message_id']:012d}.tmp"
            tmp.write_text(m["text"], encoding="utf-8")
            tmp.replace(tmp.with_suffix(".txt"))      # the tick never sees half a file
            filed = True
    return filed


class FlyerSide:
    """flyer.py's listener calls; an error there is reported, never stops the listener."""
    @staticmethod
    def start() -> None:
        schtask("loker-flyer")

    def __call__(self, name: str, *args):
        try:
            return getattr(flyer, name)(*args)
        except Exception as exc:
            log(f"flyer.{name}: {traceback.format_exc()}")
            tg.send(f"Ehh, bagian flyer error: {type(exc).__name__}: {str(exc)[:300]}")
            return name in ("on_text", "on_callback")   # handled (badly): not passed on as chat


def listen() -> int:
    """Long-poll Telegram so a command gets its answer in seconds: file it and start a tick.
    A busy tick reads the files every POLL_S; one that is just finishing gets a new start
    when its files are still there on the next round."""
    with single_instance("telegram.lock") as mine:
        if not mine:
            return 0
        with contextlib.suppress(Exception):   # the "/" menu in Telegram
            tg._call("setMyCommands", commands=json.dumps([{"command": c, "description": d} for c, d in COMMANDS]))
        bot = Assistant(tg, BASE, STATE, status_text, python_exe(), child_env, HELP)
        while True:
            save_json(STATE / "listener.json", {"alive": time.time()})
            started = time.time()
            ups = tg.updates(wait=8 if flyer.collecting() else LISTEN_S)   # an album seals within seconds
            msgs = [u["message"] for u in ups if u.get("message")]
            if not tg.chat:
                pair_telegram(msgs)
            else:
                if file_commands(msgs) or any((STATE / "telegram-inbox").glob("*.txt")):
                    schtask("loker-autopilot")
                fl = FlyerSide()
                fl("receive", tg, msgs)
                for m in owners(msgs):          # the chat answers itself, in seconds
                    if not for_tick(m["text"]) and not fl("on_text", tg, m, fl.start):
                        bot.on_text(m["text"])
                for u in ups:
                    if u.get("callback_query") and not fl("on_callback", tg, u["callback_query"], fl.start):
                        bot.on_callback(u["callback_query"])
                fl("seal", tg, fl.start)
            if not ups and time.time() - started < 5:
                time.sleep(15)                         # Telegram unreachable: no busy loop


def pair_telegram(msgs: list[dict]) -> None:
    """Before a chat is set: take the one that sent /start <pair code>."""
    code = load_json(STATE / "telegram.json", {}).get("pair_code")
    if tg.chat or not code:
        return
    for m in msgs:
        if (m.get("text") or "").strip() == f"/start {code}" and m.get("chat", {}).get("type") == "private":
            env_path = KA / ".env"
            lines = [ln for ln in env_path.read_text(encoding="utf-8").splitlines()
                     if not ln.startswith("TELEGRAM_CHAT_ID=")]
            env_path.write_text("\n".join(lines + [f"TELEGRAM_CHAT_ID={m['chat']['id']}"]) + "\n", encoding="utf-8")
            tg.chat = str(m["chat"]["id"])
            st = load_json(STATE / "telegram.json", {})
            st.pop("pair_code", None)
            save_json(STATE / "telegram.json", st)
            tg.send(f"Halo, {m['chat'].get('first_name', '')}! Aku {BOT_NAME}. Mulai sekarang semua kabar autopilot "
                    "loker aku kirim ke sini, ya. Senang bisa bantu!\n\nPerintah yang aku paham:\n"
                    + HELP.split("\n", 1)[1])
            return


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("tick", "listen", "status", "wa-login", "pair-telegram"):
        sub.add_parser(name)
    n = sub.add_parser("notify")
    n.add_argument("text")
    e = sub.add_parser("enqueue", help="(re)start a batch already in loker-search/data at a given step")
    e.add_argument("date")
    e.add_argument("--step", choices=("clean", "publish", "done"), default="clean",
                   help="done: an already published batch, only so its images are pruned after 14 days")
    e.add_argument("--dry-run", action="store_true", help="publish without submitting (a test)")
    a = ap.parse_args(argv)
    if a.cmd == "tick":
        return tick()
    if a.cmd == "listen":
        return listen()
    if a.cmd == "status":
        print(status_text())
        return 0
    if a.cmd == "notify":
        tg.send(a.text)
        return 0
    if a.cmd == "pair-telegram":
        print(pair_link())
        return 0
    if a.cmd == "enqueue":
        save_batch({"date": a.date, "step": a.step, "tag": "pass", "pass": 1, "fails": 0, "dry_run": a.dry_run,
                    "received": now_wib().isoformat(timespec="seconds")})
        print(f"batch {a.date}: mulai di langkah {a.step}{' (uji, tanpa submit)' if a.dry_run else ''}")
        return 0
    with single_instance() as mine:   # wa-login
        if not mine:
            tg.send("Sebentar ya, aku lagi sibuk (clean/WA). Kirim /loginwa lagi nanti.")
            return 1
        return wa_login()


if __name__ == "__main__":
    sys.exit(main())
