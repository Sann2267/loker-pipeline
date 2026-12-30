"""WhatsApp Web driven by Playwright, for ``wa_confirm send --channel playwright``.

2026-12-04: the operator moved the confirmations to a number made for the
marketer, on the VPS, and asked for them to go out without anyone pressing
Send. The chats are opened with the same click-to-chat links as before
(``wa_confirm.chat_url``); this module presses Send and then waits for the
message bubble, so a chat is recorded as sent only when it really left.
Nothing here hides that a program drives the browser.

Selectors are WhatsApp Web's as of 2026-12; when WhatsApp changes its page,
``send`` fails (three times in a row stops the run) and a screenshot lands
in ``out/``.
"""
from __future__ import annotations

import contextlib
import re
import time
from pathlib import Path
from typing import Callable, Optional

from .wa_confirm import chat_url

WEB = "https://web.whatsapp.com/"
LOGGED_IN = "#pane-side, [aria-label='Chat list'], [aria-label='Daftar chat']"
QR = "div[data-ref] canvas, canvas[aria-label*='QR'], canvas[aria-label*='Scan']"
COMPOSER = "footer div[contenteditable='true']"
# 2026-12-04 WhatsApp dropped div.message-out: a message row is now [data-testid=conv-msg-...]
# and its status an aria-label ("Disampaikan"). A new row holding our text after Enter is ours.
OUTGOING = "div.message-out, [data-testid^='conv-msg-']"
PENDING = "span[data-icon='msg-time'], [aria-label*='Pending' i], [aria-label*='Tertunda' i]"
# 2026-12-05: WhatsApp now says "Nomor +62 883-123-540 tidak terdaftar di WhatsApp."
INVALID = re.compile(r"phone number shared via url is invalid|nomor telepon .{0,40}tidak valid"
                     r"|tidak terdaftar di whatsapp|is(?:n.t| not) on whatsapp", re.I)
RESTRICTED = re.compile(
    r"account is (?:restricted|banned)|akun anda (?:dibatasi|diblokir)|not allowed to use whatsapp"
    r"|tidak (?:lagi )?diizinkan menggunakan whatsapp|you can.t send messages|tidak dapat mengirim pesan", re.I)

# 2026-12-07: for some numbers (new, not a contact, reported) WhatsApp first asks "Percaya orang/bisnis ini?"
# with Lanjutkan obrolan / Batalkan obrolan. The number IS on WhatsApp; the chat only opens after a click.
# The owner allowed the click (we start the chat ourselves); the vacancy is reported for a cross-check.
UNTRUSTED = re.compile(r"percaya (?:orang|bisnis) ini\?|trust this (?:person|business)\?", re.I)
CONTINUE = re.compile(r"^\s*(?:lanjutkan obrolan|continue chat)\s*$", re.I)


class WaHalt(RuntimeError):
    """Stop the whole run: logged out, restricted, or the page never loads."""


class WaFailed(RuntimeError):
    """This one message did not go out."""


class WaUntrusted(WaFailed):
    """WhatsApp shows its "trust this person/business?" warning; nothing was sent."""


def snippet(text: str) -> str:
    """The message's first line as WhatsApp shows it: markdown stars gone."""
    first = text.strip().splitlines()[0]
    return re.sub(r"[*_~]", "", first).strip()[:40]


class WhatsAppWeb:
    """One Chrome window with its own profile (never the other project's)."""

    def __init__(self, profile: Path, shots: Path):
        self.profile, self.shots = Path(profile), Path(shots)

    def __enter__(self) -> "WhatsAppWeb":
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        # en-US: the texts matched below are WhatsApp's English ones.
        self.ctx = self._pw.chromium.launch_persistent_context(
            str(self.profile), channel="chrome", headless=False, locale="en-US",
            viewport={"width": 1280, "height": 900})
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        return self

    def __exit__(self, *exc) -> None:
        with contextlib.suppress(Exception):
            self.ctx.close()
        with contextlib.suppress(Exception):
            self._pw.stop()

    def _first(self, selectors: dict[str, str], seconds: float) -> Optional[str]:
        deadline = time.time() + seconds
        while time.time() < deadline:
            for name, css in selectors.items():
                if self.page.locator(css).count():
                    return name
            time.sleep(1)
        return None

    def login(self, wait_s: float, on_qr: Optional[Callable[[bytes], None]] = None) -> bool:
        """True once the chat list shows; waits ``wait_s`` for a QR scan. ``on_qr``
        gets each new QR picture (WhatsApp redraws it about every 20 s), so it can
        be scanned from a copy sent elsewhere."""
        self.page.goto(WEB, wait_until="domcontentloaded", timeout=90_000)
        state = self._first({"in": LOGGED_IN, "qr": QR}, 120)
        if state == "in":
            return True
        if state is None:
            raise WaHalt("WhatsApp Web tidak termuat dalam 2 menit")
        deadline, last = time.time() + wait_s, b""
        while True:
            if self.page.locator(LOGGED_IN).count():
                return True
            with contextlib.suppress(Exception):   # the QR is being redrawn or reloaded
                png = self._qr_png()
                if on_qr and png != last:
                    last = png
                    on_qr(png)
            if time.time() >= deadline:
                return False
            with contextlib.suppress(Exception):   # an expired QR: "Click to reload QR code"
                again = self.page.get_by_role("button", name=re.compile(r"reload|muat ulang", re.I))
                if again.count():
                    again.first.click()
            time.sleep(2)

    def _qr_png(self) -> bytes:
        """The QR with a white margin: phones read it badly without one."""
        box = self.page.locator(QR).first.bounding_box(timeout=5000)
        pad = 24
        return self.page.screenshot(clip={"x": max(0, box["x"] - pad), "y": max(0, box["y"] - pad),
                                          "width": box["width"] + 2 * pad, "height": box["height"] + 2 * pad})

    def send(self, phone: str, text: str) -> str:
        """``sent``, ``pending`` (in WhatsApp's outbox, it leaves on its own)
        or ``not_on_whatsapp``; raises WaFailed / WaHalt otherwise."""
        snip = snippet(text)
        self.warning = ""   # the trust warning clicked through for this number, if any
        self.page.goto(chat_url(phone, text, "web"), wait_until="domcontentloaded", timeout=90_000)
        composer = self.page.locator(COMPOSER)
        deadline = time.time() + 75
        while True:
            if self.page.locator(QR).count():
                raise WaHalt("WhatsApp logout (QR muncul)")
            body = self.page.locator("body").inner_text(timeout=10_000)
            if m := RESTRICTED.search(body):
                raise WaHalt("akun WhatsApp dibatasi: " + m.group(0))
            if INVALID.search(body):
                self.page.keyboard.press("Escape")
                return "not_on_whatsapp"
            if (m := UNTRUSTED.search(body)) and not self.warning:
                button = self.page.get_by_role("button", name=CONTINUE)
                if not button.count():
                    raise WaUntrusted(f"WhatsApp bertanya '{m.group(0)}' dan tombol Lanjutkan tidak ketemu")
                button.first.click()
                self.warning = m.group(0)
                time.sleep(2)
                continue
            if composer.count() and snip[:20].lower() in composer.first.inner_text().lower():
                break
            if time.time() > deadline:
                raise WaFailed("chat tidak terbuka atau teks tidak terisi dalam 75 dtk")
            time.sleep(1)
        bubbles = self.page.locator(OUTGOING, has_text=snip)
        before = bubbles.count()
        composer.first.press("Enter")
        deadline = time.time() + 45
        while time.time() < deadline:
            n = bubbles.count()
            if n > before and not bubbles.nth(n - 1).locator(PENDING).count():
                return "sent"
            time.sleep(1)
        if bubbles.count() > before:
            return "pending"
        raise WaFailed("pesan tidak muncul di chat setelah Enter")

    def screenshot(self, name: str) -> None:
        with contextlib.suppress(Exception):
            self.shots.mkdir(parents=True, exist_ok=True)
            self.page.screenshot(path=str(self.shots / name))
