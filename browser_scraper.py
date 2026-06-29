from urllib.parse import urlparse
"""
Browser-based Twitter search using Playwright.
Launches headless Chromium with real cookies → the browser generates the
x-client-transaction-id automatically → SearchTimeline works perfectly.
"""
import asyncio
import json
import logging
import urllib.parse

from playwright.async_api import async_playwright, Page, BrowserContext

import config
from scraper import Tweet, TweetUser, _extract_tweets_from_instructions

log = logging.getLogger(__name__)


def _parse_search_response(data: dict) -> list[Tweet]:
    """Parse a SearchTimeline GraphQL response into Tweet objects."""
    try:
        instructions = (
            data["data"]["search_by_raw_query"]
            ["search_timeline"]["timeline"]["instructions"]
        )
        tweets = _extract_tweets_from_instructions(instructions)
        if not tweets:
            # Fallback: walk all entries regardless of structure
            tweets = _deep_extract_tweets(instructions)
        return tweets
    except (KeyError, TypeError) as e:
        log.debug("_parse_search_response error: %s", e)
        return []


def _deep_extract_tweets(instructions: list) -> list[Tweet]:
    """Fallback deep-walk to extract tweets from any instruction structure."""
    tweets = []
    for instr in instructions:
        for entry in instr.get("entries", []):
            _walk_entry(entry, tweets)
    return tweets


def _walk_entry(node, out: list):
    if not isinstance(node, dict):
        return
    tr = node.get("tweet_results", {})
    if tr:
        result = tr.get("result", {})
        if result.get("__typename") == "TweetWithVisibilityResults":
            result = result.get("tweet", result)
        legacy = result.get("legacy", {})
        user_result = (result.get("core", {})
                       .get("user_results", {})
                       .get("result", {}))
        user_legacy = user_result.get("legacy", {})
        # Twitter moved screen_name from legacy → core in newer API responses
        user_core   = user_result.get("core", {})
        screen_name = user_legacy.get("screen_name") or user_core.get("screen_name")
        if legacy and screen_name:
            # Merge core fields into legacy so _parse_user_legacy gets everything
            merged = {**user_legacy, **{k: v for k, v in user_core.items() if k not in user_legacy}}
            merged.setdefault("screen_name", screen_name)
            from scraper import _parse_user_legacy
            out.append(Tweet(
                id=str(legacy.get("id_str", "")),
                text=legacy.get("full_text") or legacy.get("text", ""),
                user=_parse_user_legacy(merged),
                favorite_count=legacy.get("favorite_count", 0),
                retweet_count=legacy.get("retweet_count", 0),
                created_at=legacy.get("created_at", ""),
            ))
    for v in node.values():
        if isinstance(v, dict):
            _walk_entry(v, out)
        elif isinstance(v, list):
            for item in v:
                _walk_entry(item, out)


def _parse_following_response(data: dict) -> list[dict]:
    """Extract user info from a Following GraphQL response."""
    users = []
    try:
        instructions = (
            data["data"]["user"]["result"]["timeline"]["timeline"]["instructions"]
        )
        for instr in instructions:
            for entry in instr.get("entries", []):
                try:
                    item = (entry.get("content", {})
                                 .get("itemContent", {})
                                 .get("user_results", {})
                                 .get("result", {}))
                    legacy = item.get("legacy", {})
                    if not legacy or not legacy.get("screen_name"):
                        continue
                    users.append({
                        "id":             item.get("rest_id", legacy.get("id_str", "")),
                        "screen_name":    legacy.get("screen_name", ""),
                        "name":           legacy.get("name", ""),
                        "followers_count": legacy.get("followers_count", 0),
                        "description":    legacy.get("description", ""),
                    })
                except Exception:
                    continue
    except (KeyError, TypeError):
        pass
    return users


class BrowserScraper:
    def __init__(self):
        self._pw       = None
        self._browser  = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._ready    = False
        self._query_index = 0
        self._queries  = self._build_queries()
        self._lock     = asyncio.Lock()   # one navigation at a time

    # ── Query list ────────────────────────────────────────────────────────────

    def _build_queries(self, custom_keywords: list[str] = None) -> list[tuple[str, str]]:
        queries = []
        for cat, kws in config.CATEGORY_KEYWORDS.items():
            for i in range(0, len(kws), 5):
                chunk = kws[i : i + 5]
                q = " OR ".join(f'"{kw}"' for kw in chunk)
                queries.append((q, cat))
        for q in config.COMBINED_QUERIES:
            queries.append((q, "combined"))
        for kw in (custom_keywords or []):
            queries.append((f'"{kw}"', "custom"))
        return queries

    def refresh_queries(self, custom_keywords: list[str]):
        """Rebuild the query rotation, injecting custom keywords."""
        self._queries = self._build_queries(custom_keywords)
        log.info("BrowserScraper: %d queries in rotation (%d custom)",
                 len(self._queries), len(custom_keywords))

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    async def start(self) -> bool:
        """Launch the browser and authenticate with Twitter cookies."""
        if not config.TW_AUTH_TOKEN or not config.TW_CT0:
            log.error("BrowserScraper: auth cookies not set in .env")
            return False

        try:
            self._pw = await async_playwright().start()
            proxy_cfg = None
            if config.TW_PROXY_URL:
                _pu = urlparse(config.TW_PROXY_URL)
                proxy_cfg = {"server": f"{_pu.scheme}://{_pu.hostname}:{_pu.port}"}
                if _pu.username:
                    proxy_cfg["username"] = _pu.username
                if _pu.password:
                    proxy_cfg["password"] = _pu.password
            self._browser = await self._pw.chromium.launch(
                headless=True,
                proxy=proxy_cfg,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--disable-extensions",
                    "--disable-background-networking",
                    "--disable-default-apps",
                    "--disable-sync",
                    "--disable-translate",
                    "--hide-scrollbars",
                    "--metrics-recording-only",
                    "--mute-audio",
                    "--no-first-run",
                    "--js-flags=--max-old-space-size=128",
                    "--renderer-process-limit=1",
                    "--single-process",
                ],
            )
            self._context = await self._browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/122.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1280, "height": 800},
                locale="en-US",
            )

            # Inject auth cookies for both x.com and twitter.com
            await self._context.add_cookies([
                {"name": "auth_token", "value": config.TW_AUTH_TOKEN,
                 "domain": ".x.com",       "path": "/"},
                {"name": "ct0",        "value": config.TW_CT0,
                 "domain": ".x.com",       "path": "/"},
                {"name": "auth_token", "value": config.TW_AUTH_TOKEN,
                 "domain": ".twitter.com", "path": "/"},
                {"name": "ct0",        "value": config.TW_CT0,
                 "domain": ".twitter.com", "path": "/"},
            ])

            self._page = await self._context.new_page()

            # Block images/fonts/media to save bandwidth
            await self._page.route("**/*.{png,jpg,jpeg,gif,webp,svg,woff,woff2,ttf,mp4,m3u8}",
                                   lambda r: r.abort())

            # Navigate to Twitter home to initialise the session properly
            log.info("BrowserScraper: launching browser, navigating to Twitter…")
            await self._page.goto(
                "https://x.com/home",
                wait_until="domcontentloaded",
                timeout=60_000,
            )
            await asyncio.sleep(2)

            # Verify we're logged in
            url = self._page.url
            if "login" in url or "i/flow" in url:
                log.warning("BrowserScraper: cookies expired — trying browser login...")
                auth_token, ct0 = await self._do_login_page()
                if not auth_token:
                    await self.close()
                    return False
                # Apply fresh cookies to context
                await self._context.add_cookies([
                    {"name": "auth_token", "value": auth_token, "domain": ".x.com",       "path": "/"},
                    {"name": "ct0",        "value": ct0,        "domain": ".x.com",       "path": "/"},
                    {"name": "auth_token", "value": auth_token, "domain": ".twitter.com", "path": "/"},
                    {"name": "ct0",        "value": ct0,        "domain": ".twitter.com", "path": "/"},
                ])
                # Also save to .env / cookies file for REST scraper
                import re as _re
                from pathlib import Path as _Path
                try:
                    env_path = _Path(".env")
                    text = env_path.read_text()
                    text = _re.sub(r"^TWITTER_AUTH_TOKEN=.*$", f"TWITTER_AUTH_TOKEN={auth_token}", text, flags=_re.MULTILINE)
                    text = _re.sub(r"^TWITTER_CT0=.*$", f"TWITTER_CT0={ct0}", text, flags=_re.MULTILINE)
                    env_path.write_text(text)
                    log.info("BrowserScraper: .env updated with fresh cookies from browser login")
                except Exception as _e:
                    log.warning("BrowserScraper: could not update .env: %s", _e)

            self._ready = True
            log.info("BrowserScraper: ready (%d queries in rotation)", len(self._queries))
            return True

        except Exception as e:
            log.error("BrowserScraper: startup failed: %s", e)
            await self.close()
            return False


    async def _do_login_page(self) -> tuple:
        """Navigate login form and return (auth_token, ct0) or (None, None)."""
        page = None
        try:
            # Clear stale auth cookies so we actually land on the login page
            await self._context.clear_cookies()

            page = await self._context.new_page()
            log.info("BrowserScraper: navigating to x.com login flow…")
            await page.goto("https://x.com/i/flow/login", wait_until="domcontentloaded", timeout=60_000)
            await asyncio.sleep(3)

            # Step 1 — username (multiple fallback selectors)
            UN_SEL = 'input[autocomplete="username"], input[name="text"], [data-testid="ocfEnterTextTextInput"]'
            try:
                await page.wait_for_selector(UN_SEL, timeout=20_000)
            except Exception:
                log.error("BrowserScraper: login page did not show username input (url=%s)", page.url)
                return None, None
            await page.fill(UN_SEL, config.TW_USERNAME)
            await page.keyboard.press("Enter")
            await asyncio.sleep(2)

            # Step 2 — sometimes X asks for email/phone verification
            try:
                body = await page.content()
                if any(k in body.lower() for k in ("unusual login", "enter your phone", "enter your email", "confirm your")):
                    verify = await page.query_selector('input[name="text"]')
                    if verify:
                        await verify.fill(config.TW_EMAIL or config.TW_USERNAME)
                        await page.keyboard.press("Enter")
                        await asyncio.sleep(2)
            except Exception:
                pass

            # Step 3 — password
            try:
                await page.wait_for_selector('input[name="password"]', timeout=20_000)
            except Exception:
                log.error("BrowserScraper: login page did not show password input (url=%s)", page.url)
                return None, None
            await page.fill('input[name="password"]', config.TW_PASSWORD)
            await page.keyboard.press("Enter")
            await asyncio.sleep(7)

            # Check we are not still on a login/flow page
            if "login" in page.url or "i/flow" in page.url:
                log.error("BrowserScraper: browser login failed — wrong credentials or 2FA/challenge required (url=%s)", page.url)
                return None, None

            # Extract cookies from the context
            cookies = await self._context.cookies()
            cmap = {c["name"]: c["value"] for c in cookies}
            auth_token = cmap.get("auth_token", "")
            ct0 = cmap.get("ct0", "")
            if auth_token and ct0:
                log.info("BrowserScraper: browser login OK, got fresh cookies")
                return auth_token, ct0
            log.error("BrowserScraper: login page navigated but no auth cookies found (url=%s)", page.url)
            return None, None
        except Exception as exc:
            log.error("BrowserScraper: _do_login_page error: %s", exc)
            return None, None
        finally:
            if page:
                try:
                    await page.close()
                except Exception:
                    pass

    async def do_browser_login(self) -> tuple:
        """Public: perform browser login, update context cookies, return (auth_token, ct0) or None."""
        if not config.TW_USERNAME or not config.TW_PASSWORD:
            log.error("BrowserScraper: no credentials in .env for browser login")
            return None
        if not self._context:
            log.error("BrowserScraper: browser not running — cannot perform login")
            return None
        auth_token, ct0 = await self._do_login_page()
        if not auth_token:
            return None
        # Refresh cookies in browser context
        try:
            await self._context.add_cookies([
                {"name": "auth_token", "value": auth_token, "domain": ".x.com",       "path": "/"},
                {"name": "ct0",        "value": ct0,        "domain": ".x.com",       "path": "/"},
                {"name": "auth_token", "value": auth_token, "domain": ".twitter.com", "path": "/"},
                {"name": "ct0",        "value": ct0,        "domain": ".twitter.com", "path": "/"},
            ])
        except Exception as e:
            log.warning("BrowserScraper: could not refresh context cookies: %s", e)
        return auth_token, ct0

    async def close(self):
        try:
            if self._page    and not self._page.is_closed(): await self._page.close()
            if self._context: await self._context.close()
            if self._browser: await self._browser.close()
            if self._pw:      await self._pw.stop()
        except Exception:
            pass
        self._ready = False

    def _is_page_dead(self, exc: Exception) -> bool:
        msg = str(exc).lower()
        return any(k in msg for k in (
            "target page", "context or browser has been closed",
            "browser has been closed", "page has been closed",
            "connection closed", "session closed",
        ))

    async def _recover(self) -> bool:
        """Tear down the dead browser and restart fresh, preserving query rotation."""
        log.warning("BrowserScraper: page died — attempting recovery…")
        saved_queries      = self._queries      # preserve custom keywords
        saved_query_index  = self._query_index
        self._ready = False
        await self.close()
        await asyncio.sleep(3)
        ok = await self.start()
        if ok:
            self._queries     = saved_queries   # restore rotation
            self._query_index = saved_query_index
            log.info("BrowserScraper: recovery successful")
        else:
            log.error("BrowserScraper: recovery failed — browser offline until next restart")
        return ok

    # ── Search ────────────────────────────────────────────────────────────────

    async def search_tweets(self, query: str, label: str = "") -> list[Tweet]:
        """Navigate to a Twitter search page and intercept the SearchTimeline API call."""
        if not self._ready or not self._page:
            return []
        async with self._lock:
            return await self._search_tweets_locked(query, label)

    async def _search_tweets_locked(self, query: str, label: str = "") -> list[Tweet]:
        if not self._ready or not self._page:
            return []

        collected: list[dict] = []

        async def on_response(response):
            if "SearchTimeline" in response.url and response.status == 200:
                try:
                    data = await response.json()
                    collected.append(data)
                    log.debug("SearchTimeline captured (%d bytes)", len(str(data)))
                except Exception as e:
                    log.debug("SearchTimeline JSON parse error: %s", e)

        self._page.on("response", on_response)
        try:
            encoded = urllib.parse.quote(query)
            await self._page.goto(
                f"https://x.com/search?q={encoded}&src=typed_query&f=live",
                wait_until="load",
                timeout=25_000,
            )
            for _ in range(8):
                if collected:
                    break
                await asyncio.sleep(1)
        except Exception as e:
            log.warning("BrowserScraper: navigation error [%s]: %s", label, e)
            if self._is_page_dead(e):
                await self._recover()
            return []
        finally:
            try:
                self._page.remove_listener("response", on_response)
            except Exception:
                pass

        tweets = []
        for data in collected:
            tweets.extend(_parse_search_response(data))

        log.info("Browser search [%s] → %d tweets (from %d responses)",
                 label or query[:30], len(tweets), len(collected))
        return tweets

    async def search_next_batch(self) -> list[Tweet]:
        """Search the next keyword batch in rotation."""
        if not self._ready:
            return []
        query, cat = self._queries[self._query_index % len(self._queries)]
        self._query_index += 1
        full_query = f"{query} lang:en -is:retweet"
        return await self.search_tweets(full_query, label=cat)

    async def get_following(self, screen_name: str, max_count: int = 200) -> list[dict]:
        """
        Navigate to /{screen_name}/following and intercept the Following GraphQL call.
        Returns list of dicts: {id, screen_name, name, followers_count, description}
        """
        if not self._ready or not self._page:
            return []
        async with self._lock:
            return await self._get_following_locked(screen_name, max_count)

    async def _get_following_locked(self, screen_name: str, max_count: int = 200) -> list[dict]:

        collected: list[dict] = []

        async def on_response(response):
            if response.status == 200 and (
                "Following" in response.url or "following" in response.url
            ):
                log.info("get_following: captured %s", response.url[:120])
                try:
                    data = await response.json()
                    collected.append(data)
                except Exception as e:
                    log.warning("get_following: json parse failed: %s", e)

        self._page.on("response", on_response)
        try:
            await self._page.goto(
                f"https://x.com/{screen_name}/following",
                wait_until="load",
                timeout=25_000,
            )
            for _ in range(12):
                if collected:
                    break
                await asyncio.sleep(1)
        except Exception as e:
            log.warning("get_following [%s]: navigation error: %s", screen_name, e)
            if self._is_page_dead(e):
                await self._recover()
            return []
        finally:
            try:
                self._page.remove_listener("response", on_response)
            except Exception:
                pass

        users = []
        for data in collected:
            users.extend(_parse_following_response(data))
            if len(users) >= max_count:
                break

        log.info("get_following @%s → %d accounts", screen_name, len(users))
        return users[:max_count]

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def total_queries(self) -> int:
        return len(self._queries)
