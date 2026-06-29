#!/usr/bin/env python3
"""
One-shot Twitter cookie refresher with persistent browser state.
Exit codes:
  0 = success (cookies saved to .env)
  1 = failure (wrong credentials, network error, etc.)
  2 = needs verification code (run again with --code XXXXX)

Usage:
  python3 refresh_cookies.py              # Full login flow
  python3 refresh_cookies.py --code 12345 # Provide 2FA code
"""
import asyncio, re, sys, os, logging
from pathlib import Path
from urllib.parse import urlparse
from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger("cookie_refresh")

TW_USERNAME  = os.getenv("TWITTER_USERNAME", "")
TW_PASSWORD  = os.getenv("TWITTER_PASSWORD", "")
TW_EMAIL     = os.getenv("TWITTER_EMAIL", "")
TW_PROXY_URL = os.getenv("TWITTER_PROXY_URL", "")

# Persistent browser state — lets Twitter recognise this as a known device
STATE_FILE = Path(__file__).parent / "browser_state.json"
ENV_PATH   = Path(__file__).parent / ".env"

# Code to fill in verify step (set via --code arg)
VERIFY_CODE = ""
for i, arg in enumerate(sys.argv[1:]):
    if arg == "--code" and i + 1 < len(sys.argv) - 1:
        VERIFY_CODE = sys.argv[i + 2]


def _save_cookies_to_env(auth_token: str, ct0: str):
    text = ENV_PATH.read_text()
    text = re.sub(r"^TWITTER_AUTH_TOKEN=.*$",
                  f"TWITTER_AUTH_TOKEN={auth_token}", text, flags=re.MULTILINE)
    text = re.sub(r"^TWITTER_CT0=.*$",
                  f"TWITTER_CT0={ct0}", text, flags=re.MULTILINE)
    ENV_PATH.write_text(text)
    log.info("Cookies saved to .env! auth_token=%s...", auth_token[:8])


async def do_refresh() -> int:
    """Returns exit code: 0=success, 1=error, 2=needs_code"""
    from playwright.async_api import async_playwright

    # No proxy for login — proxy triggers 2FA every time
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=["--no-sandbox","--disable-dev-shm-usage","--disable-gpu",
                  "--disable-extensions","--single-process","--mute-audio",
                  "--js-flags=--max-old-space-size=128"],
        )

        # Load persistent state if available (preserves kdt / known-device token)
        ctx_opts = dict(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            locale="en-US",
        )
        if STATE_FILE.exists():
            ctx_opts["storage_state"] = str(STATE_FILE)
            log.info("Loading saved browser state...")

        context = await browser.new_context(**ctx_opts)
        page = await context.new_page()

        # Block media
        await page.route("**/*.{png,jpg,jpeg,gif,webp,svg,woff,woff2,ttf,mp4}",
                         lambda r: r.abort())

        try:
            # ── Try using existing session first ─────────────────────────
            if STATE_FILE.exists():
                log.info("Checking existing session...")
                await page.goto("https://x.com/home",
                                wait_until="domcontentloaded", timeout=30_000)
                await asyncio.sleep(4)
                url = page.url
                if "/login" not in url and "/flow" not in url and "/jf" not in url:
                    log.info("Existing session still valid! URL: %s", url)
                    cookies = await context.cookies()
                    cmap = {c["name"]: c["value"] for c in cookies}
                    auth_token = cmap.get("auth_token", "")
                    ct0        = cmap.get("ct0", "")
                    if auth_token and ct0:
                        _save_cookies_to_env(auth_token, ct0)
                        await context.storage_state(path=str(STATE_FILE))
                        await browser.close()
                        return 0
                log.info("Session expired, doing full login...")

            # ── Full login flow ──────────────────────────────────────────
            log.info("Navigating to login page...")
            await page.goto("https://x.com/i/flow/login",
                            wait_until="domcontentloaded", timeout=60_000)
            log.info("Waiting for React to render (8s)...")
            await asyncio.sleep(8)

            # Step 1: username
            UN_SEL = 'input[name="username_or_email"]'
            await page.wait_for_selector(UN_SEL, timeout=30_000)
            log.info("Filling username...")
            await page.fill(UN_SEL, TW_USERNAME)
            await page.keyboard.press("Enter")
            await asyncio.sleep(3)

            # Step 2: password
            PW_SEL = '#jf-input-password, input[name="password"]:not([aria-hidden])'
            try:
                await page.wait_for_selector(PW_SEL, timeout=15_000)
            except Exception:
                log.error("Password field not found. Current URL: %s", page.url)
                return 1
            log.info("Filling password...")
            await page.fill(PW_SEL, TW_PASSWORD)
            await page.keyboard.press("Enter")
            await asyncio.sleep(7)

            current_url = page.url
            log.info("After password URL: %s", current_url)

            # Step 3: verification code (if 2FA triggered)
            if "verify_code" in current_url:
                if VERIFY_CODE:
                    log.info("Filling verification code: %s", VERIFY_CODE)
                    # Code input — try common selectors
                    CODE_SEL = '#jf-input-code, input[name="code"]'
                    try:
                        await page.wait_for_selector(CODE_SEL, timeout=10_000)
                        await page.fill(CODE_SEL, VERIFY_CODE)
                        await page.keyboard.press("Enter")
                        await asyncio.sleep(5)
                        current_url = page.url
                        log.info("After code URL: %s", current_url)
                    except Exception as e:
                        log.error("Could not fill verification code: %s", e)
                        return 1
                else:
                    log.warning("Twitter requires verification code — run with --code XXXXX")
                    return 2

            # Check if we're logged in
            if "login" in current_url or "i/flow" in current_url or "verify_code" in current_url or "i/jf" in current_url:
                log.error("Login failed or still needs more steps: %s", current_url)
                return 1

            # ── Extract cookies ──────────────────────────────────────────
            cookies = await context.cookies()
            cmap = {c["name"]: c["value"] for c in cookies}
            auth_token = cmap.get("auth_token", "")
            ct0        = cmap.get("ct0", "")

            if not auth_token or not ct0:
                log.error("Logged in but no auth cookies found (url=%s)", current_url)
                return 1

            _save_cookies_to_env(auth_token, ct0)

            # Save browser state for future sessions (preserves kdt / known-device)
            await context.storage_state(path=str(STATE_FILE))
            log.info("Browser state saved to %s", STATE_FILE)
            return 0

        except Exception as e:
            log.error("Cookie refresh error: %s", e)
            return 1
        finally:
            await browser.close()
            log.info("Browser closed")


if __name__ == "__main__":
    if not TW_USERNAME or not TW_PASSWORD:
        log.error("TWITTER_USERNAME and TWITTER_PASSWORD must be set in .env")
        sys.exit(1)
    code = asyncio.run(do_refresh())
    sys.exit(code)
