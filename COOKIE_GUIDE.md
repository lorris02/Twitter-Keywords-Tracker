# How to get your Twitter cookies

Twitter's login page uses JavaScript that changes frequently, which breaks automated login.
The most reliable fix is to log in through your browser and copy two cookies.

## Steps (Chrome / Edge / Brave)

1. Go to **https://x.com** and log in normally
2. Press **F12** to open DevTools
3. Click the **Application** tab (top menu)
4. In the left sidebar: **Storage → Cookies → https://x.com**
5. Find and copy these two values:

| Cookie name | Where to paste in .env |
|---|---|
| `auth_token` | `TWITTER_AUTH_TOKEN=` |
| `ct0` | `TWITTER_CT0=` |

## Steps (Firefox)

1. Go to **https://x.com** and log in normally
2. Press **F12** → **Storage** tab → **Cookies** → **https://x.com**
3. Find `auth_token` and `ct0`, copy their values

## Example .env

```
TWITTER_AUTH_TOKEN=abc123def456...   ← long hex string
TWITTER_CT0=xyz789...                ← another long hex string
```

After editing .env, restart the bot:
```
python3 bot.py
```

The bot saves the cookies to `twitter_cookies.json` so you only need to do this once.
Cookies typically last 30–60 days before needing refresh.
