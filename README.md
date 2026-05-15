# Motoex Oy — Automated Workshop Quote Pipeline

Automates the full quote workflow: AutoJerry → Claude AI → parts pricing → Telegram approval → AutoJerry submission.

```
AutoJerry (new request)
       │
       ▼
autojerry_poller.py  ──POST──▶  n8n webhook
                                    │
                              Claude: parse Finnish description
                                    │
                              varaosamaailma.fi parts lookup
                                    │
                              Claude: generate Finnish quote
                                    │
                              Telegram: ✅ Approve / ✏️ Edit
                                    │ (approved)
                              autojerry_submitter.py
                                    │
                              AutoJerry: quote submitted ✅
```

---

## Prerequisites

| Tool | Version | Where to get it |
|------|---------|-----------------|
| Python | 3.11+ | python.org |
| pip | bundled with Python | — |
| ngrok | any | ngrok.com |
| n8n cloud account | — | n8n.io |
| Telegram bot | — | @BotFather |

---

## Step 1 — Install Python

1. Download Python 3.11+ from https://python.org/downloads
2. During installation check **"Add Python to PATH"**
3. Verify: open Command Prompt and run:
   ```
   python --version
   ```

---

## Step 2 — Clone and set up the project

```bat
cd C:\
mkdir motoex-pipeline
cd motoex-pipeline
:: Copy all project files here
```

Install dependencies:

```bat
pip install -r requirements.txt
python -m playwright install chromium
```

---

## Step 3 — Configure environment variables

```bat
copy .env.template .env
notepad .env
```

Fill in every value:

| Variable | Where to find it |
|----------|-----------------|
| `AUTOJERRY_USERNAME` | Your AutoJerry login email |
| `AUTOJERRY_PASSWORD` | Your AutoJerry password |
| `VARAOSAMAAILMA_USERNAME` | Your varaosamaailma.fi login email |
| `VARAOSAMAAILMA_PASSWORD` | Your varaosamaailma.fi password |
| `ANTHROPIC_API_KEY` | console.anthropic.com → API Keys |
| `N8N_WEBHOOK_URL` | From n8n after importing the workflow (Step 5) |
| `TELEGRAM_BOT_TOKEN` | From @BotFather on Telegram |
| `TELEGRAM_CHAT_ID` | Your personal chat ID (use @userinfobot) |
| `NGROK_AUTH_TOKEN` | dashboard.ngrok.com → Your Authtoken |

---

## Step 4 — Set up Telegram Bot

1. Open Telegram → search **@BotFather**
2. Send `/newbot` and follow prompts to create a bot
3. Copy the **HTTP API token** → paste into `TELEGRAM_BOT_TOKEN` in `.env`
4. Start a chat with your new bot (send any message)
5. Open Telegram → search **@userinfobot** → send `/start`
6. Copy the **Id** number → paste into `TELEGRAM_CHAT_ID` in `.env`

---

## Step 5 — Import n8n workflow

1. Log into your n8n cloud instance
2. Go to **Workflows** → click **Import from file**
3. Select `n8n_workflow.json`
4. Set up credentials inside n8n:
   - Go to **Credentials** → **New credential**
   - Create a **Telegram API** credential using your `TELEGRAM_BOT_TOKEN`
   - Name it exactly: `Motoex Telegram Bot`
5. Set environment variables inside n8n:
   - Go to **Settings** → **Variables**
   - Add `ANTHROPIC_API_KEY` = your key
   - Add `PARTS_SCRAPER_URL` = your ngrok URL for parts_scraper (Step 6)
   - Add `SUBMITTER_URL` = your ngrok URL for autojerry_submitter (Step 6)
6. Activate the workflow (toggle top-right)
7. Copy the webhook URL shown on node **"1 · New Request Webhook"**
   → paste into `N8N_WEBHOOK_URL` in your local `.env`

---

## Step 6 — Start ngrok tunnels

You need three separate tunnels (one per Flask server). Open three Command Prompt windows.

**Terminal 1 — Parts scraper tunnel:**
```bat
ngrok http 5001
```
Copy the `https://....ngrok-free.app` URL → paste into n8n variable `PARTS_SCRAPER_URL`

**Terminal 2 — Submitter tunnel:**
```bat
ngrok http 5002
```
Copy the URL → paste into n8n variable `SUBMITTER_URL`

**Terminal 3 — Poller tunnel (optional, for manual triggers):**
```bat
ngrok http 5000
```

> **Tip:** The free ngrok plan generates a new URL every time you restart.
> To get stable URLs, upgrade to a paid ngrok plan and set reserved domains.

---

## Step 7 — Start the three Flask servers

Open three more Command Prompt windows in the project folder.

**Server 1 — AutoJerry Poller:**
```bat
cd C:\motoex-pipeline
python autojerry_poller.py
```

**Server 2 — Parts Scraper:**
```bat
cd C:\motoex-pipeline
python parts_scraper.py
```

**Server 3 — AutoJerry Submitter:**
```bat
cd C:\motoex-pipeline
python autojerry_submitter.py
```

Verify each is running by visiting:
- http://localhost:5000/health
- http://localhost:5001/health
- http://localhost:5002/health

---

## Step 8 — Set up Windows Task Scheduler (15-minute poller)

1. Press **Win + R** → type `taskschd.msc` → Enter
2. Click **Create Basic Task…**
3. Name: `Motoex AutoJerry Poller`
4. Trigger: **Daily**, then change to repeat every **15 minutes**:
   - After creating, double-click the task → **Triggers** tab
   - Edit trigger → check **Repeat task every:** `15 minutes`
   - Set duration: `Indefinitely`
5. Action: **Start a program**
   - Program: `python`
   - Arguments: `C:\motoex-pipeline\autojerry_poller.py`
   - Start in: `C:\motoex-pipeline`
6. Click **Finish**

> Alternatively, the poller's built-in scheduler (the `schedule` library) runs automatically
> when the script is started. Task Scheduler is a safety net to restart it after reboots.

---

## Step 9 — Test the pipeline end to end

1. Make sure all 3 servers are running and ngrok tunnels are active
2. Trigger a manual poll:
   ```
   curl -X POST http://localhost:5000/trigger
   ```
   Or wait for a real request to appear in AutoJerry.
3. Watch `pipeline.log` for activity:
   ```bat
   type pipeline.log
   ```
4. You should receive a Telegram message with the generated quote and two buttons.
5. Tap **✅ Hyväksy ja lähetä** — the quote should appear in AutoJerry within 60 seconds.

---

## File reference

| File | Purpose |
|------|---------|
| `autojerry_poller.py` | Polls AutoJerry, detects new requests, forwards to n8n |
| `parts_scraper.py` | Scrapes varaosamaailma.fi for parts pricing |
| `autojerry_submitter.py` | Submits approved quotes back to AutoJerry |
| `n8n_workflow.json` | Complete n8n workflow — import this |
| `.env.template` | Copy to `.env` and fill in credentials |
| `requirements.txt` | Python dependencies |
| `seen_requests.json` | Tracks processed request IDs (auto-created) |
| `pipeline.log` | All activity and errors logged here |

---

## Troubleshooting

### "Login failed" errors
- Double-check credentials in `.env`
- Try logging in manually in a browser with the same credentials
- AutoJerry or varaosamaailma.fi may have changed their login page — update the CSS selectors in the relevant script

### Telegram messages not arriving
- Verify `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are correct
- Make sure you have sent at least one message to the bot first
- Check n8n execution logs for Telegram node errors

### ngrok URL changed
- Update the n8n environment variables (`PARTS_SCRAPER_URL`, `SUBMITTER_URL`) every time ngrok restarts
- Consider upgrading ngrok for static subdomains

### Parts not found
- varaosamaailma.fi may require login — check credentials
- The site's HTML structure may differ from what the scraper expects
- Check `pipeline.log` for specific error messages

### Quote not appearing in AutoJerry
- Check `pipeline.log` for submitter errors
- The CSS selectors for the quote input field may need adjustment for your AutoJerry plan
- Try running `autojerry_submitter.py` with headless=False temporarily to watch what happens

---

## Adjusting CSS selectors

All three scripts use CSS selectors to find page elements. If a site updates its UI, edit the relevant selectors in the script. They are clearly marked with comments and grouped near the top of each function.

To debug selectors, temporarily change `headless=True` to `headless=False` in the `launch()` call — this opens a real browser window you can inspect.

---

## Security notes

- Never commit `.env` to git — add it to `.gitignore`
- The ngrok tunnels are publicly reachable URLs — do not share them
- The Flask servers have no authentication — they are designed to run only locally behind ngrok
- Rotate your API keys regularly
