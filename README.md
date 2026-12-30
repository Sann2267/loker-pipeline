# Loker Pipeline

<p align="center">
  <img src="docs/assets/banner.svg" width="900" alt="Flow diagram: job flyers get read, tidied, checked, then posted to a job portal" />
</p>

<p align="center">
  <b>Turns job flyers on Instagram into clean, structured listings that are ready to post.</b><br />
  Python, local OCR, free text and vision models, all run from a Telegram bot.
</p>

<p align="center">
  <a href="#the-problem">Problem</a> ·
  <a href="#what-i-built">What I built</a> ·
  <a href="#how-it-went">Results</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#design-choices">Design choices</a> ·
  <a href="#setup">Setup</a> ·
  <a href="#everyday-commands">Commands</a> ·
  <a href="#whats-in-the-repo">Repo map</a>
</p>

> "Loker" is short for *lowongan kerja*, Indonesian for job vacancy. You'll see it everywhere in the code.

## The problem

Tons of jobs in Indonesia only ever get announced as a picture on Instagram. Getting those onto a job portal means opening every post, squinting at the flyer, copying out the role, requirements, perks and phone number, then filling in a form. One by one. All day.

This project does the boring part. People still make the calls that matter: which kinds of listings may go out on their own, and a yes or no on every flyer an employer sends in directly.

## What I built

| Piece | What it does |
| --- | --- |
| **Account finder** | Guesses account names from place names, checks each one against Instagram itself, and gives it a 0 to 100 score with the evidence to back it up. |
| **Scraper** | Reads public posts from 656 accounts across 38 provinces. If Instagram starts throttling, that province goes to the back of the queue and picks up where it left off. |
| **Flyer reader** | Local OCR for the text, then a vision model that looks at the actual image. If every model is out of quota, plain old regex takes over. |
| **Cleaner** | Splits one flyer into its separate roles, tells duties from requirements, and sorts out phone numbers, dates, places and categories. |
| **Form filler** | Maps clean data onto the job portal's form, refuses anything incomplete, and blocks duplicates. It only previews unless you tell it to submit. |
| **Autopilot** | Runs the whole thing on a server with systemd, recovers on its own after a crash, and reports to Telegram. |
| **Instagram Jobs V1** | The Telegram bot. Takes commands, answers questions about what's going on, and handles flyers that employers send over directly. |

### My favourite bit: editing a listing in plain language

Employers love asking for changes over chat. So you just reply to the bot's draft like you'd text a coworker. The bot speaks Indonesian; this one says "for the packing role, no need to list education, anyone who can pack is fine":

```text
Untuk packing, pendidikan tidak perlu dicantumkan. Non pendidikan pun bisa asal bisa packing.
```

The model doesn't get to rewrite the listing. It can only suggest small edits to the role and fields you mentioned. Each edit gets validated, shown as a before and after, and applied only once you approve. If your message is too vague, the bot asks instead of guessing.

## How it went

Real numbers from real use, September to December 2026:

| | |
| --- | --- |
| Unique posts collected | **24,615** over 24 batches |
| Listings sent to the portal | **3,389** |
| WhatsApp messages to employers | **1,516** logged |
| Automated tests, no network needed | **684** |

To see how well the models read flyers, I scored each model against 24 posts with hand-checked labels:

| Model | Type | Score | Fully correct |
| --- | --- | --- | --- |
| gemini-3.5-flash-lite | vision | 100.0 | 24 of 24 |
| gemini-3.1-flash-lite | vision | 100.0 | 24 of 24 |
| qwen3.8-27b | text | 99.2 | 23 of 24 |
| gpt-oss-20b | text | 94.4 | 20 of 24 |
| nemotron-3-ultra (free) | text | 73.8 | 10 of 24 |

Only models that answered all 24 are listed. And yeah, 24 posts is a small sample. It's enough to pick a running order and notice when something breaks, not enough to promise those scores on every flyer out there. Anything under 50 doesn't get used.

## How it works

```mermaid
flowchart LR
    A[Account finder] -->|verified accounts| B[Scraper]
    B --> C[Local OCR]
    C --> D[Vision and<br/>text models]
    D --> E[Validation]
    E -->|complete| F[Audit and ranking]
    E -->|missing stuff| R[Human review]
    F --> G[Duplicate check]
    G --> H[(Job portal)]
    H --> I[WhatsApp follow-up]
    T[Flyer via Telegram] --> G2[Duplicate image check] --> C
    W[Instagram Jobs V1] -.->|commands and approvals| F
```

1. **Collect.** Grab posts for a date range, province by province, and keep the raw responses.
2. **Read.** OCR runs on your own machine. The image and caption then go to a model that answers in JSON.
3. **Validate.** Every phone number and email has to actually be in the source. If it isn't, it's gone.
4. **Audit.** Whatever survives gets ranked by how complete it is: description, perks, location, requirements.
5. **Post.** The portal's current listings are read again right before submitting. If that fails, nothing gets sent.
6. **Follow up.** Employers get a WhatsApp message, within a daily cap and working hours. If they asked for the listing themselves, they don't get one.

## Design choices

**Models read, they don't make things up.** Numbers and emails are checked digit by digit. Categories have to come from the portal's own list. No source link? The bot asks for one.

**Duplicates get caught in three places.** Images are compared by sha256 and perceptual hash, so a re-compressed copy still gets spotted. OCR text is compared with older posts. Finally, company and title are matched after cleanup, so "PT. Maju Jaya" and "Maju Jaya" count as the same company.

**Waiting beats retrying.** During one 3 h 52 min run, 172 requests timed out and not a single one answered late. So timeouts are short now, and a throttled province gets parked for later instead of hammered.

**Everything can resume.** Each batch saves its state after every step. Reboot the server halfway through and it carries on without redoing work or posting twice.

**It runs on free models.** Answers are cached, and when the good models hit their quota the pipeline waits for the reset rather than dropping to a bad one.

## Setup

You'll need Python 3.10+, Git and GNU Make on Linux, macOS or WSL.

```bash
git clone https://github.com/Sann2267/loker-pipeline.git
cd loker-pipeline

# Scraper, OCR, cleaner and autopilot
python3 -m venv loker-search/.venv
loker-search/.venv/bin/pip install -r loker-search/requirements.txt pytest
cp loker-search/.env.example loker-search/.env

# Form filler
python3 -m venv portal-autofill/venv
portal-autofill/venv/bin/pip install -r portal-autofill/requirements.txt
cp portal-autofill/.env.example portal-autofill/.env

make test
```

| Variable | File | What it's for |
| --- | --- | --- |
| `GROQ_API_KEY` | `loker-search/.env` | Text models and the bot's chat |
| `GEMINI_API_KEY`, `ZAI_API_KEY`, `OPENROUTER_API_KEY` | `loker-search/.env` | Vision models and backups; only fill in what you use |
| `PORTAL_EMAIL`, `PORTAL_PASSWORD` | `portal-autofill/.env` | Portal login, needed for previewing and submitting |
| `PORTAL_MARKETER_NAME` | `portal-autofill/.env` | Who the WhatsApp messages are from |
| `TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID` | `portal-autofill/.env` | The Telegram bot |

## Everyday commands

```bash
make scrape PROV="Jawa Barat" START=2026-12-01 END=2026-12-07   # collect
make clean DATE=2026-12-07                                       # read and tidy up
make preview DATES=2026-12-07                                    # look first, sends nothing
make audit                                                       # keep what's good enough to post
make submit PICK=out/pickall.json LIMIT=5 DATES=2026-12-07       # the real thing
make help                                                        # quick cheat sheet
```

### Letting it run by itself

The autopilot expects to live in `/opt/loker` on an Ubuntu server. Copy `autopilot/`, `loker-search/` and `portal-autofill/` over (with their `.env` files), install `xvfb` and Google Chrome, then:

```bash
python3 -m venv /opt/loker/venv
/opt/loker/venv/bin/pip install -r /opt/loker/autopilot/requirements-vps.txt
mkdir -p /opt/loker/autopilot/inbox
bash /opt/loker/autopilot/install_systemd.sh
systemctl enable --now loker-autopilot.timer loker-telegram
```

From your laptop, `make weekly` scrapes everything since the last batch and ships it to an SSH host called `loker` (or use `VPS=your-host`). No autopilot over there? The batch stays put and you get the commands to finish it locally.

| Telegram command | What it does |
| --- | --- |
| `/status` | Where the batch is, today's WhatsApp count, memory and disk |
| `/flyer`, `/selesai`, `/batal` | List flyers, start processing, cancel |
| `/loginwa`, `/teswa <number>` | Log in to WhatsApp by QR and send a test message |
| `/ingat`, `/lupa`, `/manual` | Teach the bot a fact, make it forget one, switch file permissions back to asking |
| `/eval` | Score all the models again |

## What's in the repo

| Folder | Job | Start here |
| --- | --- | --- |
| `loker-account-search/` | Finds and verifies job accounts per region | `python research.py discover --province Lampung` |
| `loker-search/` | Scraping, OCR and cleaning | [App README](loker-search/README.md) |
| `loker-search/src/cleaning/` | The cleaning library, also used by `portal-autofill` | [Library README](loker-search/src/cleaning/README.md) |
| `portal-autofill/` | Form mapping, audit, duplicate checks, WhatsApp | `make preview` |
| `autopilot/` | Scheduler, Telegram bot and the hand-sent flyer flow | `python autopilot.py status` |

## Four things to know

**Instagram's rules.** Instagram's `robots.txt` says no to automated collection, and running this scraper probably breaks its terms of use. By default it only reads public pages without logging in, and it never gets around CAPTCHAs. Running it is your call and your responsibility. Set `compliance.robots_txt: enforce` and it won't send a single request.

**No data included.** Scraped posts, the evaluation set and the submission history are full of real people's contact details, so they stay out of the repo. Phone numbers in the tests and examples are swapped out.

**The portal has a stand-in name.** The real one isn't mine to show off, so the code says `portal.example` everywhere. Search for it in `portal-autofill/src/`, put your own portal there, and expect to adjust the form mapping.

**Keep a human in the loop.** Models still put a sentence in the wrong place now and then, and forms or pages can change overnight. Start with a preview and a small batch.
