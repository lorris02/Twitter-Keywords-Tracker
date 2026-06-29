"""
Twitter/X scraper — direct HTTP to Twitter's internal GraphQL API.
Uses UserTweets + HomeLatestTimeline (both work without x-client-transaction-id).
SearchTimeline works with just auth cookies — no x-client-transaction-id needed.
"""
import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import httpx
import re

import config

log = logging.getLogger(__name__)

# ── Twitter bearer token (public, used by every Twitter web client) ───────────
_BEARER = (
    "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D"
    "1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
)

# ── Current GraphQL query IDs (extracted from main.48dc83ea.js 2026-04-09) ───
_QID = {
    "UserByScreenName":   "IGgvgiOx4QZndDHuD3x9TQ",
    "UserTweets":         "x3B_xLqC0yZawOB7WQhaVQ",
    "HomeLatestTimeline": "2ee46L1AFXmnTa0EvUog-Q",
    "SearchTimeline":     "099UqLkXma7fhT81Jv4n9g",
}

# ── Default curated crypto alpha accounts to monitor ─────────────────────────
DEFAULT_ALPHA_ACCOUNTS = [
    # Airdrops / general alpha
    "DeFi_Made_Here", "DefiIgnas", "spreekaway", "wublockchain", "rektdiomedes",
    "route2fi", "CryptoGodJohn", "SmolRefund", "jackbutcher", "thecryptoskanda",
    # NFTs
    "punk6529", "Zeneca_33", "NFTstatistics", "BoredElonMusk", "FlamingoDAO",
    # Memecoin / degen
    "Murad_mhmhd", "ansemist", "CryptoMichNL", "lookonchain", "dylan_leclaire",
    # DeFi
    "sassal0x", "DefiLlama", "BarryFried1", "Degen_Spartan", "0xMert_",
    # Multi-chain / infra
    "Polkastarter", "0xPrismatic", "0xWenMoon", "CryptoCapo_", "ali_charts",
    # Project launches / presale
    "DeFi_Dad", "CryptoNikyous", "Pentosh1", "RealVovochka", "zachxbt",
]

# ── Tweet & User data models ──────────────────────────────────────────────────

@dataclass
class TweetUser:
    screen_name: str
    name: str
    followers_count: int
    created_at: str
    verified: bool = False
    blue_verified: bool = False


@dataclass
class Tweet:
    id: str
    text: str
    user: TweetUser
    favorite_count: int = 0
    retweet_count: int = 0
    created_at: str = ""


# ── Response parsers ──────────────────────────────────────────────────────────

def _parse_user_legacy(legacy: dict) -> TweetUser:
    return TweetUser(
        screen_name=legacy.get("screen_name", "unknown"),
        name=legacy.get("name", ""),
        followers_count=legacy.get("followers_count", 0),
        created_at=legacy.get("created_at", ""),
        verified=legacy.get("verified", False),
        blue_verified=legacy.get("is_blue_verified", False),
    )


def _extract_tweets_from_instructions(instructions: list) -> list[Tweet]:
    tweets = []
    for instr in instructions:
        entries = instr.get("entries", [])
        for entry in entries:
            try:
                content = entry.get("content", {})
                item_content = content.get("itemContent", {})
                tweet_result = item_content.get("tweet_results", {}).get("result", {})
                if tweet_result.get("__typename") not in ("Tweet", "TweetWithVisibilityResults"):
                    continue
                # TweetWithVisibilityResults wraps in .tweet
                if tweet_result.get("__typename") == "TweetWithVisibilityResults":
                    tweet_result = tweet_result.get("tweet", tweet_result)

                legacy = tweet_result.get("legacy", {})
                if not legacy:
                    continue
                # skip retweets
                if legacy.get("retweeted_status_result"):
                    continue

                user_result = (
                    tweet_result.get("core", {})
                    .get("user_results", {})
                    .get("result", {})
                )
                user_legacy = user_result.get("legacy", {})
                user_core   = user_result.get("core", {})
                screen_name = user_legacy.get("screen_name") or user_core.get("screen_name")
                if not screen_name:
                    continue
                merged = {**user_legacy, **{k: v for k, v in user_core.items() if k not in user_legacy}}
                merged.setdefault("screen_name", screen_name)
                tweets.append(Tweet(
                    id=str(legacy.get("id_str", "")),
                    text=legacy.get("full_text") or legacy.get("text", ""),
                    user=_parse_user_legacy(merged),
                    favorite_count=legacy.get("favorite_count", 0),
                    retweet_count=legacy.get("retweet_count", 0),
                    created_at=legacy.get("created_at", ""),
                ))
            except Exception:
                continue
    return tweets


# ── GraphQL FEATURES dict (from twikit constants) ─────────────────────────────
try:
    from twikit.constants import FEATURES as _TW_FEATURES
    _FEATURES = json.dumps(_TW_FEATURES)
except Exception:
    _FEATURES = json.dumps({
        "creator_subscriptions_tweet_preview_api_enabled": True,
        "c9s_tweet_anatomy_moderator_badge_enabled": True,
        "tweetypie_unmention_optimization_enabled": True,
        "responsive_web_edit_tweet_api_enabled": True,
        "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
        "view_counts_everywhere_api_enabled": True,
        "longform_notetweets_consumption_enabled": True,
        "responsive_web_twitter_article_tweet_consumption_enabled": True,
        "tweet_awards_web_tipping_enabled": False,
        "longform_notetweets_rich_text_read_enabled": True,
        "longform_notetweets_inline_media_enabled": True,
        "rweb_video_timestamps_enabled": True,
        "responsive_web_graphql_exclude_directive_enabled": True,
        "verified_phone_label_enabled": False,
        "freedom_of_speech_not_reach_fetch_enabled": True,
        "standardized_nudges_misinfo": True,
        "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
        "responsive_web_media_download_video_enabled": False,
        "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
        "responsive_web_graphql_timeline_navigation_enabled": True,
        "responsive_web_enhance_cards_enabled": False,
    })


# ── Scraper ───────────────────────────────────────────────────────────────────

class TwitterScraper:
    def __init__(self):
        self._auth_token = ""
        self._ct0        = ""
        self._ready      = False
        self._client: httpx.AsyncClient | None = None

        # Account monitoring state: screen_name → user_id
        self._user_id_cache: dict[str, str] = {}
        # Which default accounts have been loaded
        self._default_accounts_loaded = False
        # Round-robin index for default account monitoring
        self._account_index = 0
        # All accounts to monitor (defaults + user-added)
        self._all_accounts: list[str] = list(DEFAULT_ALPHA_ACCOUNTS)
        # Optional async callback injected by bot.py: async () -> (auth_token, ct0) | None
        self._reauth_callback = None
        # Keyword search query rotation
        self._search_queries: list[tuple[str, str]] = []   # (query, category_label)
        self._search_index: int = 0


    def set_reauth_callback(self, fn):
        """Inject an async callback (e.g. browser_scraper.do_browser_login) for fallback reauth."""
        self._reauth_callback = fn

    def _save_fresh_cookies(self, auth_token: str, ct0: str) -> None:
        self._auth_token = auth_token
        self._ct0 = ct0
        # Force client recreation so new cookies take effect immediately
        self._client = None
        try:
            Path(config.COOKIES_FILE).write_text(json.dumps({"auth_token": auth_token, "ct0": ct0}))
        except Exception as e:
            log.warning("Could not save cookies: %s", e)
        try:
            env_path = Path(".env")
            if env_path.exists():
                text = env_path.read_text()
                text = re.sub(r"^TWITTER_AUTH_TOKEN=.*$", f"TWITTER_AUTH_TOKEN={auth_token}", text, flags=re.MULTILINE)
                text = re.sub(r"^TWITTER_CT0=.*$", f"TWITTER_CT0={ct0}", text, flags=re.MULTILINE)
                env_path.write_text(text)
                log.info("Twitter: .env updated with fresh cookies")
        except Exception as e:
            log.warning("Could not update .env: %s", e)

    async def _reauth_with_twikit(self) -> bool:
        if not config.TW_USERNAME or not config.TW_PASSWORD:
            log.error("Twitter: no credentials in .env for auto-reauth")
            return False
        try:
            from twikit import Client as TwikitClient
            log.info("Twitter: auto-reauth via twikit...")
            tw = TwikitClient("en-US", proxy=config.TW_PROXY_URL or None)
            await tw.login(
                auth_info_1=config.TW_USERNAME,
                auth_info_2=config.TW_EMAIL or config.TW_USERNAME,
                password=config.TW_PASSWORD,
            )
            tmp = Path("/tmp/_tw_reauth.json")
            tw.save_cookies(str(tmp))
            data = json.loads(tmp.read_text())
            cmap = {c["name"]: c["value"] for c in data} if isinstance(data, list) else data
            auth_token = cmap.get("auth_token", "")
            ct0 = cmap.get("ct0", "")
            if not auth_token or not ct0:
                log.error("Twitter: twikit reauth missing cookies")
                return False
            self._save_fresh_cookies(auth_token, ct0)
            self._ready = True
            log.info("Twitter: auto-reauth OK")
            return True
        except Exception as e:
            log.error("Twitter: auto-reauth failed: %s", e)
        # twikit failed — try browser login callback if available
        if self._reauth_callback:
            try:
                log.info("Twitter: trying browser login callback...")
                result = await self._reauth_callback()
                if result:
                    auth_token, ct0 = result
                    if auth_token and ct0:
                        self._save_fresh_cookies(auth_token, ct0)
                        self._ready = True
                        log.info("Twitter: reauth via browser login OK")
                        return True
            except Exception as cb_err:
                log.error("Twitter: browser login callback failed: %s", cb_err)
        return False

    # ── Session / auth ────────────────────────────────────────────────────────

    def _headers(self) -> dict:
        return {
            "authorization":              f"Bearer {_BEARER}",
            "X-Twitter-Auth-Type":        "OAuth2Session",
            "X-Twitter-Active-User":      "yes",
            "X-Twitter-Client-Language":  "en",
            "X-Csrf-Token":               self._ct0,
            "Referer":                    "https://x.com/",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0.0.0 Safari/537.36"
            ),
        }

    async def _ensure_client(self):
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                cookies={"auth_token": self._auth_token, "ct0": self._ct0},
                headers=self._headers(),
                follow_redirects=True,
                timeout=20,
                proxy=config.TW_PROXY_URL or None,
            )

    async def close(self):
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    async def authenticate(self) -> bool:
        # 1. Try auth_token + ct0 from .env
        if config.TW_AUTH_TOKEN and config.TW_CT0:
            self._auth_token = config.TW_AUTH_TOKEN
            self._ct0        = config.TW_CT0
            self._ready      = True
            log.info("Twitter: using browser cookies from .env")
            return True

        # 2. Try saved cookie file
        if Path(config.COOKIES_FILE).exists():
            try:
                data = json.loads(Path(config.COOKIES_FILE).read_text())
                cmap = {c["name"]: c["value"] for c in data} if isinstance(data, list) else data
                if "auth_token" in cmap and "ct0" in cmap:
                    self._auth_token = cmap["auth_token"]
                    self._ct0        = cmap["ct0"]
                    self._ready      = True
                    log.info("Twitter: loaded cookies from %s", config.COOKIES_FILE)
                    return True
            except Exception as e:
                log.warning("Cookie file failed: %s", e)

        log.error("Twitter not configured — add TWITTER_AUTH_TOKEN + TWITTER_CT0 to .env")
        return False

    # ── Low-level GET ─────────────────────────────────────────────────────────

    async def _get(self, url: str, params: dict) -> dict | None:
        await self._ensure_client()
        try:
            r = await self._client.get(url, params=params)
            if r.status_code == 200:
                return r.json()
            if r.status_code == 401:
                log.warning("Twitter: 401 — attempting auto-reauth via twikit...")
                self._ready = False
                if await self._reauth_with_twikit():
                    if self._client and not self._client.is_closed:
                        await self._client.aclose()
                    self._client = None
                    await self._ensure_client()
                    try:
                        r2 = await self._client.get(url, params=params)
                        if r2.status_code == 200:
                            return r2.json()
                    except Exception as e2:
                        log.error("Twitter: retry after reauth failed: %s", e2)
                log.error("Twitter: 401 Unauthorized — cookies expired and reauth failed. Update .env")
            elif r.status_code == 429:
                log.warning("Twitter: rate limited, backing off 90s")
                await asyncio.sleep(90)
            else:
                log.debug("Twitter: HTTP %d for %s", r.status_code, url.split("/")[-1])
            return None
        except httpx.TimeoutException:
            log.warning("Twitter: request timeout")
            return None
        except Exception as e:
            log.error("Twitter: request error: %s", e)
            return None

    # ── User ID lookup ────────────────────────────────────────────────────────

    async def get_user_id(self, screen_name: str) -> str | None:
        sn = screen_name.lower().lstrip("@")
        if sn in self._user_id_cache:
            return self._user_id_cache[sn]

        url  = f"https://x.com/i/api/graphql/{_QID['UserByScreenName']}/UserByScreenName"
        data = await self._get(url, {
            "variables": json.dumps({"screen_name": sn, "withSafetyModeUserFields": True}),
            "features":  _FEATURES,
        })
        if not data:
            return None
        try:
            uid = data["data"]["user"]["result"]["rest_id"]
            self._user_id_cache[sn] = uid
            log.debug("Resolved @%s → %s", sn, uid)
            return uid
        except (KeyError, TypeError):
            log.warning("Could not resolve user ID for @%s", sn)
            return None

    # ── UserTweets ────────────────────────────────────────────────────────────

    async def get_user_tweets(self, screen_name: str, count: int = 15) -> list[Tweet]:
        if not self._ready:
            return []
        uid = await self.get_user_id(screen_name)
        if not uid:
            return []

        url  = f"https://x.com/i/api/graphql/{_QID['UserTweets']}/UserTweets"
        data = await self._get(url, {
            "variables": json.dumps({
                "userId":                          uid,
                "count":                           count,
                "includePromotedContent":          True,
                "withQuickPromoteEligibilityTweetFields": True,
                "withVoice":                       True,
                "withV2Timeline":                  True,
            }),
            "features": _FEATURES,
        })
        if not data:
            return []
        try:
            instructions = (
                data["data"]["user"]["result"]["timeline"]["timeline"]["instructions"]
            )
            return _extract_tweets_from_instructions(instructions)
        except (KeyError, TypeError):
            return []

    # ── HomeLatestTimeline ────────────────────────────────────────────────────

    async def get_home_timeline(self, count: int = 40) -> list[Tweet]:
        if not self._ready:
            return []
        url  = f"https://x.com/i/api/graphql/{_QID['HomeLatestTimeline']}/HomeLatestTimeline"
        data = await self._get(url, {
            "variables": json.dumps({
                "count":                    count,
                "includePromotedContent":   True,
                "latestControlAvailable":   True,
                "requestContext":           "launch",
                "withCommunity":            True,
                "seenTweetIds":             [],
            }),
            "features": _FEATURES,
        })
        if not data:
            return []
        try:
            instructions = (
                data["data"]["home"]["home_timeline_urt"]["instructions"]
            )
            return _extract_tweets_from_instructions(instructions)
        except (KeyError, TypeError):
            return []

    # ── Batch scrape (called by job scheduler) ────────────────────────────────


    # ── SearchTimeline (keyword search) ─────────────────────────────────────────

    async def _browser_search_tweets(self, query: str, count: int = 20) -> list[Tweet]:
        """Use a brief Playwright browser session to search (handles x-client-transaction-id)."""
        import asyncio as _asyncio
        from urllib.parse import urlparse as _urlp, quote_plus as _qp
        captured = []
        try:
            from playwright.async_api import async_playwright
            from dotenv import load_dotenv as _lde
            _lde()
        except ImportError:
            log.warning("Playwright not available for browser_search")
            return []

        # Browser search always goes direct (no proxy) — acts as true fallback
        # even when the proxy is down/expired
        proxy_cfg = None

        try:
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(
                    headless=True, proxy=proxy_cfg,
                    args=["--no-sandbox","--disable-dev-shm-usage","--single-process","--disable-gpu","--mute-audio"],
                )
                context = await browser.new_context(
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
                )
                await context.add_cookies([
                    {"name": "auth_token", "value": self._auth_token, "domain": ".x.com", "path": "/"},
                    {"name": "ct0",        "value": self._ct0,        "domain": ".x.com", "path": "/"},
                ])
                page = await context.new_page()
                await page.route("**/*.{png,jpg,jpeg,gif,webp,svg,woff,woff2,ttf,mp4}", lambda r: r.abort())

                result_future = _asyncio.get_event_loop().create_future()

                async def handle_response(response):
                    if "SearchTimeline" in response.url and not result_future.done():
                        try:
                            body = await response.json()
                            result_future.set_result(body)
                        except Exception:
                            pass
                context.on("response", handle_response)

                search_url = f"https://x.com/search?q={_qp(query)}&src=typed_query&f=live"
                await page.goto(search_url, wait_until="domcontentloaded", timeout=30_000)
                try:
                    data = await _asyncio.wait_for(result_future, timeout=15)
                    instructions = (
                        data["data"]["search_by_raw_query"]
                            ["search_timeline"]["timeline"]["instructions"]
                    )
                    captured = _extract_tweets_from_instructions(instructions)
                except Exception as e:
                    log.debug("browser_search parse error: %s", e)
                finally:
                    await browser.close()
        except Exception as e:
            log.warning("browser_search error: %s", e)
        return captured

    async def search_tweets(self, query: str, count: int = 20) -> list[Tweet]:
        """Search Twitter for tweets matching a keyword query."""
        if not self._ready:
            return []
        # Try direct HTTP first; SearchTimeline now requires x-client-transaction-id
        # so falls back to brief Playwright browser session if 404
        url  = f"https://x.com/i/api/graphql/{_QID['SearchTimeline']}/SearchTimeline"
        data = await self._get(url, {
            "variables": json.dumps({
                "rawQuery":    query,
                "count":       count,
                "querySource": "typed_query",
                "product":     "Latest",
            }),
            "features": _FEATURES,
        })
        if data:
            try:
                instructions = (
                    data["data"]["search_by_raw_query"]
                        ["search_timeline"]["timeline"]["instructions"]
                )
                return _extract_tweets_from_instructions(instructions)
            except (KeyError, TypeError):
                pass
        # Fallback: use browser (handles transaction ID automatically)
        log.debug("SearchTimeline HTTP failed, using browser fallback for: %s", query)
        return await self._browser_search_tweets(query, count)

    def update_search_queries(self, queries: list[tuple[str, str]]):
        """Set the keyword search query rotation. Each item is (query, category_label)."""
        self._search_queries = queries
        self._search_index = 0
        log.info("Scraper: %d keyword queries loaded", len(queries))

    async def search_next_batch(self) -> list[Tweet]:
        """Run the next keyword query in rotation and return tweets."""
        if not self._ready or not self._search_queries:
            return []
        query, label = self._search_queries[self._search_index % len(self._search_queries)]
        self._search_index += 1
        tweets = await self.search_tweets(query, count=20)
        log.info("Keyword search [%s] '%s' → %d tweets", label, query[:30], len(tweets))
        return tweets

    @property
    def search_label(self) -> str:
        """Label of the last search batch query."""
        if not self._search_queries:
            return ""
        idx = (self._search_index - 1) % len(self._search_queries)
        return self._search_queries[idx][1]

    def update_accounts(self, extra_accounts: list[str]):
        """Merge user-added accounts with defaults."""
        combined = list(DEFAULT_ALPHA_ACCOUNTS) + [
            a.lower().lstrip("@") for a in extra_accounts
            if a.lower().lstrip("@") not in DEFAULT_ALPHA_ACCOUNTS
        ]
        self._all_accounts = combined

    async def scrape_next_account(self) -> list[Tweet]:
        """Get tweets from the next account in rotation."""
        if not self._ready or not self._all_accounts:
            return []
        account = self._all_accounts[self._account_index % len(self._all_accounts)]
        self._account_index += 1
        tweets = await self.get_user_tweets(account, count=10)
        if tweets:
            log.debug("@%s → %d tweets", account, len(tweets))
        return tweets

    async def scrape_home_timeline(self) -> list[Tweet]:
        """Get home timeline tweets."""
        return await self.get_home_timeline(count=40)

    @property
    def ready(self):
        return self._ready

    @property
    def total_accounts(self):
        return len(self._all_accounts)
