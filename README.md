# Smartlead deliverability monitor

A password-protected page that shows whether cold email deliverability is stable or dropping, overall and per sending domain and inbox. It also has an "Ask" box: ask in plain English ("how did hitch-advising.com do in the past 7 days?") and it answers and draws the chart.

## What it shows
- **Verdict cards** (All / Gmail / Outlook): the last 7 days vs the 28 days before. It says Dropping only when the change is too big to be day-to-day noise. The newest 2 days are left out because replies are still coming in.
- **Reply rate and bounce rate per day**: daily bars plus a 7-day average line. You can pick any segment, domain or inbox.
- **Domain and inbox tables**: each gets an OK / Watch / Problem status with the reason. The window is the last 14 days vs the 28 days before.
  - **Problem**: servers blocking us on 2%+ of sends, 5%+ of warmup landing in spam, or 0 replies on 100+ sends.
  - **Watch**: bounce rate 3%+, reply rate halved, or warmup reputation under 90%.
- **Lead mail providers** (Google, Microsoft, Mimecast, Proofpoint and so on) over the last 30 days.

## How it gets data
Once a day (06:00 US Eastern), and whenever someone presses "Refresh data now", it pulls from the Smartlead API:
- per-email stats for every campaign (send time, reply time, bounce). Campaigns are skipped if they are drafts or have "TEST" in the name.
- which inbox sent each lead, from message history. It only looks up leads it hasn't seen before. The first run backfills every lead, which takes about an hour.
- each inbox's warmup stats. Smartlead keeps only 7 days of these, so the monitor stores them to build a longer history.
- the MX record for each lead's domain.

Everything is kept in SQLite on a Render disk mounted at `DATA_DIR`.

## The Ask box
The AI model (`gpt-4o-mini`) only decides *what* to look at: which domains or inboxes, which dates and which metrics. The server computes every number from the stored data. The model then writes a short answer using only those numbers. The model is sent the question and the list of sending domains and inboxes. Lead data is never sent.

## Environment variables
| Name | What |
|---|---|
| `SMARTLEAD_API_KEY` | Smartlead API key |
| `OPENAI_API_KEY` | for the Ask box |
| `DASHBOARD_PASSWORD` | password for the page (any username) |
| `DATA_DIR` | where the SQLite file lives (`/var/data` on Render) |
| `REFRESH_HOUR_ET` | daily refresh hour, US Eastern (default 6) |
| `SKIP_CAMPAIGN_WORDS` | comma list; campaigns with these words are skipped (default `TEST`) |

## Run locally
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
SMARTLEAD_API_KEY=... OPENAI_API_KEY=... DATA_DIR=./data .venv/bin/python app.py
```
