#!/usr/bin/env bash
set -e

echo "=== XTrackerBot Setup ==="

# Install Python deps
pip install -r requirements.txt

# Copy env if not present
if [ ! -f .env ]; then
    cp .env.example .env
    echo ""
    echo ">>> Created .env — edit it with your Twitter credentials before starting! <<<"
fi

echo ""
echo "=== Setup complete ==="
echo ""
echo "Next steps:"
echo "  1. Edit .env and fill in TWITTER_USERNAME, TWITTER_PASSWORD, TWITTER_EMAIL"
echo "  2. Run: python bot.py"
echo ""
echo "The bot will:"
echo "  • Auto-login to Twitter and save cookies for future runs"
echo "  • Send instant alerts to your Telegram DM + channel"
echo "  • Send daily report at 10:00 AM Toronto time"
