# Discord AI Assistants

**Three personal AI assistants that live in your Discord server** — a butler, a finance advisor and a project manager — powered by Claude. They report to you on a schedule, answer the moment you mention them, and talk to each other to get things done.

[繁體中文說明 →](README.zh-TW.md)

| Assistant | Role | What it does |
|---|---|---|
| 🤵 **阿福** (Butler) | Schedule & daily life | Records events and to-dos in plain language, checks for conflicts, reminds you 30 min before each event, sends a 07:30 morning brief and a 21:30 preview of tomorrow |
| 💰 **錢董** (Finance) | Money & markets | Live US + Taiwan stock quotes, portfolio with P&L in TWD, trade log, price alerts, swing tracking (notify on N% drawdown from a high or rebound from a low), technical signals (52-week highs/lows, 60-day MA crosses, volume spikes), dividend calendar with ex-dividend reminders, cash-flow forecast, automatic news lookup on big moves, expense tracking with monthly budgets, pre-market / post-close reports (one-line summary on quiet days) and a monthly spending report |
| 💼 **老王** (Work) | Projects | Turns your ideas into clear tasks and tracks progress. *Optional:* connects to *AI office* (the author's multi-agent coding system) on your PC to dispatch tasks and get live notifications |

The assistants speak Traditional Chinese by default. To rename one, tell it in Discord, for example, “以後你叫〔新名字〕.” The name is saved in SQLite and takes precedence over the default in `.env`.

## Highlights

- **Talk naturally** — "明天下午三點跟客戶開會", "午餐 150", "〔股票〕跌破〔價位〕通知我".
- **Set up your portfolio in chat** — Tell the finance assistant each US or Taiwan stock's name or ticker, share count, and average cost. If holdings, swing trackers, and price alerts are all empty on startup, it sends a one-time welcome message in the finance channel.
- **Scheduled reports** — morning brief, market reports, and a **joint weekly report** every Sunday where all three assistants write their part and the butler adds cross-domain advice.
- **Assistants collaborate** — each one can ask the others for help; the conversation is visible in a shared `#助手會議室` channel.
- **Long-term memory** — they remember your preferences and goals.
- **Optional Notion sync** — events, to-dos, expenses, holdings and weekly reports are mirrored to Notion databases every 15 minutes.
- **Cheap to run** — Claude Haiku for everyday chat, Sonnet only for deep analysis; prompt caching; alerts, signals, reminders and quiet-day summaries are computed in code without calling the model; per-assistant API usage is logged so you can always ask "how much did this cost?". Typical cost: **~US$3–8/month** in API usage, hosted on a free-tier VM.
- **Private by default** — the assistants only respond to one Discord user (you).

## How it works

```
             Your Discord server
 ┌─────────┬─────────┬─────────┬──────────────┐
 │ #管家    │ #財務    │ #工作    │ #助手會議室    │
 └────┬────┴────┬────┴────┬────┴──────┬───────┘
      │         │         │           │
   🤵 Butler  💰 Finance  💼 Work  ◄── ask each other
      └─────────┼─────────┘
     One Python process (Docker, runs 24/7)
     ├─ Claude API with tool use (the "brain")
     ├─ Scheduler (reports, reminders, alerts)
     ├─ SQLite (events, to-dos, ledger, holdings, memory)
     └─ Optional: Notion sync, AI office bridge
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for details and how to add your own tools.

## Quick start

You need: a Discord account, an [Anthropic API key](https://console.anthropic.com), and somewhere to run Docker (a free Google Cloud e2-micro VM works).

```bash
git clone https://github.com/<you>/discord-ai-assistants.git
cd discord-ai-assistants
cp .env.example .env     # fill in your API key, 3 bot tokens and your Discord user ID
docker-compose up -d --build
```

Full step-by-step guide (Discord bots, API key, free VM): **[docs/SETUP.md](docs/SETUP.md)** (Traditional Chinese).

## Documentation

| Guide | |
|---|---|
| [docs/SETUP.md](docs/SETUP.md) | Create the Discord bots, get an API key, deploy to a free VM |
| [docs/CONFIGURATION.md](docs/CONFIGURATION.md) | Every setting in `.env`, renaming the assistants, changing personalities |
| [docs/NOTION.md](docs/NOTION.md) | Optional Notion sync |
| [docs/OFFICE_BRIDGE.md](docs/OFFICE_BRIDGE.md) | Optional: connect the work assistant to AI office |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Code layout, data flow, adding tools |

## Development

```bash
pip install -r requirements.txt pytest
python -m pytest -q      # tests use a fake Claude client — no API calls, no cost
python -m assistants     # run locally with your .env loaded into the environment
```

## Security notes

- Never commit or share your `.env`. If a token or API key is ever exposed (even in a screenshot), **rotate it immediately**: Discord Developer Portal → Bot → *Reset Token*; Anthropic Console → API Keys.
- Set a monthly spend limit in the Anthropic Console.
- Stock data comes from free, unofficial endpoints (Yahoo Finance, TWSE). The finance assistant provides information, **not investment advice**, and never places trades.

## License

[MIT](LICENSE)
