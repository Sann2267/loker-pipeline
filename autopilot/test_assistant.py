"""python -m pytest -q autopilot/ -- the bot's chat: permission buttons, Auto, the path fence, memory."""
import json

import pytest

from assistant import BOT_NAME, Assistant


class FakeTG:
    chat = "42"

    def __init__(self):
        self.calls, self.sent, self.next_id = [], [], 100

    def _call(self, method, **params):
        self.calls.append((method, params))
        self.next_id += 1
        return {"result": {"message_id": self.next_id}}

    def send(self, text):
        self.sent.append(text)

    def texts(self):
        return [p["text"] for m, p in self.calls if m == "sendMessage"]

    def buttons(self):
        """callback_data of the last message sent with buttons."""
        for m, p in reversed(self.calls):
            if m in ("sendMessage", "editMessageReplyMarkup") and "reply_markup" in p:
                return [b["callback_data"] for b in json.loads(p["reply_markup"])["inline_keyboard"][0]]


def press(tg, bot, data):
    bot.on_callback({"id": "cq", "data": data, "message": {"chat": {"id": 42}, "message_id": 5}})


def tool_call(name, **args):
    return {"tool_calls": [{"id": f"c{name}", "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)}}]}


@pytest.fixture
def bot(tmp_path):
    root = tmp_path / "loker"
    (root / "autopilot" / "logs").mkdir(parents=True)
    (root / "autopilot" / "logs" / "a.log").write_text("satu\ndua\ntiga\n")
    (root / "portal-autofill").mkdir()
    (root / "portal-autofill" / ".env").write_text("TELEGRAM_TOKEN=rahasia\n")
    (root / "portal-autofill" / "wa-profile").mkdir()
    (tmp_path / "luar.txt").write_text("bukan punya kita")
    (root / "autopilot" / "kabur").symlink_to(tmp_path / "luar.txt")
    tg = FakeTG()
    b = Assistant(tg, root, root / "autopilot" / "state", lambda: "batch 2026-12-06: clean pass 2", "python",
               lambda: {}, "HELP")
    return tg, b


def script(bot, *replies):
    seen = []

    def llm(messages):
        seen.append(messages)
        return replies[len(seen) - 1]
    bot.llm = llm
    return seen


def test_a_file_is_opened_only_after_the_owner_allows_it(bot):
    tg, b = bot
    seen = script(b, tool_call("baca_file", path="autopilot/logs/a.log", baris_terakhir=2), {"content": "Isinya dua dan tiga!"})
    b.on_text("log a isinya apa?")
    assert "Boleh aku buka file ini?" in tg.texts()[-1] and len(seen) == 1   # waiting, nothing read yet
    ok, no, auto = tg.buttons()
    assert ok.startswith("ok:") and no.startswith("no:") and auto.startswith("auto:")
    press(tg, b, ok)
    assert seen[1][-1] == {"role": "tool", "tool_call_id": "cbaca_file", "content": "dua\ntiga"}
    assert tg.texts()[-1] == "Isinya dua dan tiga!"
    assert b.load()["history"][-2:] == [{"role": "user", "content": "log a isinya apa?"},
                                        {"role": "assistant", "content": "Isinya dua dan tiga!"}]


def test_no_keeps_the_file_closed_and_auto_stops_asking_until_manual(bot):
    tg, b = bot
    seen = script(b, tool_call("lihat_folder", path="autopilot"), {"content": "Oke, nggak aku buka."},
                  tool_call("lihat_folder", path="autopilot"), {"content": "a"},
                  tool_call("baca_file", path="autopilot/logs/a.log"), {"content": "b"})
    b.on_text("isi folder autopilot?")
    press(tg, b, tg.buttons()[1])                                  # Tidak
    assert seen[1][-1]["content"] == "Pemilik menolak akses ini."
    b.on_text("sekarang boleh")
    press(tg, b, tg.buttons()[2])                                  # Auto
    assert "logs/" in seen[3][-1]["content"] and b.load()["auto"] is True
    asks = sum("Boleh aku" in t for t in tg.texts())
    b.on_text("baca a.log")                                        # no question this time
    assert sum("Boleh aku" in t for t in tg.texts()) == asks and "satu" in seen[5][-1]["content"]
    b.on_text("/manual")
    assert b.load()["auto"] is False


def test_running_a_script_always_asks_even_in_auto(bot):
    tg, b = bot
    chat = b.load()
    chat["auto"] = True
    b.save(chat)
    script(b, tool_call("jalankan", nama="tick"), {"content": "x"})
    b.on_text("jalankan tick")
    assert "Boleh aku jalankan ini?" in tg.texts()[-1] and len(tg.buttons()) == 2   # no Auto button
    b.run_script = lambda name: "exit 0"
    press(tg, b, tg.buttons()[1])
    assert b.load().get("pending") is None


def test_the_fence_secrets_outside_and_symlinks_are_refused_without_asking(bot):
    tg, b = bot
    for path in ("portal-autofill/.env", "/etc/passwd", "../luar.txt", "autopilot/kabur", "portal-autofill/wa-profile"):
        p, why = b.resolve(path)
        assert p is None and why.startswith("ditolak"), path
        assert b.question("baca_file", {"path": path}, auto=False) is None
        assert b.run_tool("baca_file", {"path": path}).startswith("ditolak")
    listing = b.run_tool("lihat_folder", {"path": "portal-autofill"})
    assert ".env" not in listing and "wa-profile" not in listing and "2 rahasia disembunyikan" in listing
    assert "tidak ada di daftar" in b.run_tool("jalankan", {"nama": "rm -rf /"})


def test_a_new_question_cancels_the_one_waiting_for_a_button(bot):
    tg, b = bot
    script(b, tool_call("baca_file", path="autopilot/logs/a.log"), {"content": "halo juga!"})
    b.on_text("baca a.log")
    old = tg.buttons()[0]
    b.on_text("halo")
    assert tg.texts()[-1] == "halo juga!"
    press(tg, b, old)
    assert ("answerCallbackQuery", {"chat_id": "42", "callback_query_id": "cq",
                                    "text": "Permintaan ini sudah kedaluwarsa."}) in tg.calls


def test_ingat_lupa_and_thumbs_up_feed_the_next_prompt(bot):
    tg, b = bot
    b.on_text("/ingat PT Mata Elang Prima itu loker rusak")
    b.on_text("/ingat Batch dikirim tiap Minggu")
    b.on_text("/lupa 2")
    assert len(b.memories()) == 1 and "Mata Elang" in b.memories()[0]
    script(b, {"content": "Siap!"})
    b.on_text("tes")
    good = tg.buttons()[0]
    assert good.startswith("good:") and good != "good:"
    press(tg, b, good)
    prompt = b.system_prompt()
    assert "Mata Elang" in prompt and f"Pemilik: tes\n{BOT_NAME}: Siap!" in prompt
    assert "batch 2026-12-06: clean pass 2" in prompt


def test_eval_command_starts_the_eval_service_without_asking(bot):
    tg, b = bot
    ran = []
    b.run_script = lambda name: ran.append(name) or "exit 0\n"
    b.on_text("/eval")
    assert ran == ["eval"] and "Eval aku mulai" in tg.sent[-1]
    assert b.scripts["eval"][1][-1] == "loker-eval.service"
