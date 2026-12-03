# X Keywords Tracker

The best crypto alpha shows up on X first, but you can't sit there refreshing all day. This bot watches the accounts and keywords you care about, scores the tweets, and sends the good ones straight to your Telegram.

It works without an official X API key.

## Features
- Monitors 30+ curated crypto alpha accounts
- Keyword search rotation across DeFi, NFT, memecoin, and launch categories
- Tweet scoring by followers, engagement, and chain priority
- Home timeline scanning
- Follow tracker — alerts when tracked accounts follow new projects
- Auto cookie refresh via Playwright browser login
- Custom keyword and account management via Telegram commands
- SQLite persistence

## Stack
- Python 3 + httpx (async)
- Playwright (browser-based fallback scraping)
- python-telegram-bot
- SQLite

## Setup
```bash
pip install -r requirements.txt
cp .env.example .env
# Fill in your Twitter cookies and Telegram bot token
python3 bot.py
```

## Getting Twitter Cookies
See COOKIE_GUIDE.md for step-by-step instructions.

## License

MIT, see [LICENSE](LICENSE).

---

[GitHub](https://github.com/lorris02) • [Portfolio](https://jonathanilori.com/) • [Email](mailto:ilorijonathan947@gmail.com)
