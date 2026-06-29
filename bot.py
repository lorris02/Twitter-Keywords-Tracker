"""
XTrackerBot — main application.
Scrapes Twitter for crypto alpha, scores it, sends Telegram alerts.
"""
import asyncio
import logging
import pytz
from datetime import datetime, timezone, time as dtime

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand, BotCommandScopeDefault
from telegram.ext import (
    Application,
    CommandHandler,
    ConversationHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    JobQueue,
    filters,
    TypeHandler,
)

import config
import database as db
import analyzer
import notifier
from scraper import TwitterScraper
import subprocess, os as _os

import logging.handlers

_log_handler = logging.handlers.RotatingFileHandler(
    "bot.log",
    maxBytes=5 * 1024 * 1024,   # 5 MB per file
    backupCount=3,               # keep bot.log + 3 rotated files = 20 MB max
    encoding="utf-8",
)
logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
    handlers=[_log_handler],
)
log = logging.getLogger(__name__)

def _build_search_queries() -> list:
    """Build (query, label) pairs from config + DB custom keywords."""
    qs = []
    for cat, keywords in config.CATEGORY_KEYWORDS.items():
        for kw in keywords:
            qs.append((kw, cat))
    for q in config.COMBINED_QUERIES:
        qs.append((q, "combined"))
    for kw in db.get_custom_keywords():
        if (kw, "custom") not in qs:
            qs.append((kw, "custom"))
    return qs

async def cookie_check_job(context: ContextTypes.DEFAULT_TYPE):
    """Validate cookies every 30 min; spawn refresh_cookies.py if expired."""
    global _cookies_refreshing
    if _cookies_refreshing:
        return
    if scraper.ready:
        return
    _cookies_refreshing = True
    log.warning("Cookies expired — launching refresh_cookies.py...")
    try:
        proc = await asyncio.create_subprocess_exec(
            "python3", "refresh_cookies.py",
            cwd="/home/lorris/xtrackerbot",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=150)
        except asyncio.TimeoutError:
            proc.kill()
            log.error("Cookie refresh timed out")
            return
        if proc.returncode == 0:
            log.info("Cookie refresh done, reloading credentials...")
            import re as _re; from pathlib import Path as _Path
            env_text = _Path(".env").read_text()
            m_auth = _re.search(r"^TWITTER_AUTH_TOKEN=(.+)$", env_text, _re.MULTILINE)
            m_ct0  = _re.search(r"^TWITTER_CT0=(.+)$",  env_text, _re.MULTILINE)
            if m_auth and m_ct0:
                scraper._save_fresh_cookies(m_auth.group(1).strip(), m_ct0.group(1).strip())
                scraper._ready = True
                log.info("Scraper re-authenticated with fresh cookies")
                try:
                    await context.bot.send_message(config.OWNER_ID,
                        "🔑 *Twitter cookies auto-refreshed!* Bot is back online.",
                        parse_mode="Markdown")
                except Exception:
                    pass
        elif proc.returncode == 2:
            log.warning("Cookie refresh needs verification code - notifying owner...")
            try:
                await context.bot.send_message(config.OWNER_ID,
                    "Twitter login needs verification.\n\n"
                    "Twitter sent a code to your email/SMS.\n"
                    "Reply with: /verify <code>",
                    parse_mode=None)
            except Exception:
                pass
        else:
            log.error("Cookie refresh failed (exit %d): %s",
                      proc.returncode, stdout.decode()[-300:] if stdout else "")
    except Exception as e:
        log.error("cookie_check_job error: %s", e)
    finally:
        _cookies_refreshing = False


scraper = TwitterScraper()
_cookies_refreshing = False  # guard against parallel refresh runs

# Session-level dedup: follow IDs already alerted this run (resets on restart)
_alerted_follow_ids: set[str] = set()

# Mint search state
_mint_active        = False
_mint_task: asyncio.Task | None = None

_SCRAPE_JOB_NAMES = frozenset(
    ("scrape_keywords", "scrape_accounts", "scrape_home", "follow_tracker", "research_rotation")
)

_SKIP_URL_DOMAINS = frozenset((
    "twitter.com", "x.com", "t.co", "instagram.com", "youtube.com",
    "discord.com", "discord.gg", "t.me", "telegram.me", "linktr.ee",
))

# ── Research conversation states ──────────────────────────────────────────────
RSTATE_NETWORK    = 0
RSTATE_CATEGORIES = 1
RSTATE_DURATION   = 2

# Map from category key → display info for /research menu
_RESEARCH_CATS = [
    ("memecoins",    "🐸", "Meme Coins"),
    ("gaming",       "🎮", "GameFi"),
    ("nfts",         "🎨", "NFTs"),
    ("airdrops",     "🎁", "Airdrops"),
    ("new_projects", "🚀", "New Projects / Presales"),
]


# ─────────────────────────────────────────────────────────────────────────────
# Scraping jobs
# ─────────────────────────────────────────────────────────────────────────────

def _tweet_too_old(tweet) -> bool:
    """Return True if tweet is older than MAX_TWEET_AGE_DAYS."""
    raw = getattr(tweet, "created_at", None)
    if not raw:
        return False
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(str(raw))
        age = datetime.now(timezone.utc) - dt.astimezone(timezone.utc)
        return age.days > config.MAX_TWEET_AGE_DAYS
    except Exception:
        return False


async def _process_tweets(tweets: list, bot, blacklist: list, source_label: str = "",
                          require_keywords: bool = True, custom_keywords: list = None,
                          priority_chains: list = None):
    """Curate, filter, dedup, alert for a list of Tweet objects."""
    is_farcaster = source_label == "farcaster"
    passed = skipped_seen = skipped_bl = skipped_kw = skipped_score = skipped_old = 0
    for tweet in tweets:
        try:
            if _tweet_too_old(tweet):
                skipped_old += 1
                continue

            tweet_id = str(tweet.id)
            if db.is_tweet_seen(tweet_id):
                skipped_seen += 1
                continue

            text = tweet.text or ""
            if analyzer.is_blacklisted(text, blacklist):
                skipped_bl += 1
                continue

            matched_kws = analyzer.find_matched_keywords(text, custom_keywords)
            if require_keywords and not matched_kws:
                skipped_kw += 1
                continue

            # ── Curation gate ─────────────────────────────────────────────────
            curation_score, reject_reason = analyzer.curate_score(tweet, text, priority_chains)
            if reject_reason:
                log.debug("Rejected [%s]: %s", reject_reason, text[:60])
                skipped_score += 1
                continue
            if curation_score < config.MIN_ALPHA_SCORE:
                log.debug("Low curation score (%d): %s", curation_score, text[:60])
                skipped_score += 1
                continue

            risk_flags = analyzer.detect_risks(tweet)
            categories = analyzer.detect_categories(text, matched_kws)
            chains     = analyzer.detect_chains(text)
            age_days   = analyzer.account_age_days(tweet)
            sentiment  = analyzer.sentiment_score(text)
            good_why, bad_why = analyzer.generate_verdict(text, categories, risk_flags, curation_score, chains)

            username     = getattr(tweet.user, "screen_name", None) or "unknown"
            display_name = getattr(tweet.user, "name", None) or username
            followers    = getattr(tweet.user, "followers_count", 0) or 0
            likes        = getattr(tweet, "favorite_count", 0) or 0
            retweets     = getattr(tweet, "retweet_count", 0) or 0

            if is_farcaster:
                tweet_url = f"https://warpcast.com/{username}/{tweet_id[:10]}"
            else:
                tweet_url = f"https://twitter.com/{username}/status/{tweet_id}"

            db.save_tweet(
                tweet_id, username, display_name, text, curation_score,
                categories, chains, risk_flags, followers, age_days,
                likes, retweets, tweet_url,
            )

            alert_text = notifier.format_instant_alert(
                tweet_text=text,
                username=username,
                display_name=display_name,
                score=curation_score,
                categories=categories,
                chains=chains,
                risk_flags=risk_flags,
                followers=followers,
                account_age_days=age_days,
                likes=likes,
                retweets=retweets,
                tweet_url=tweet_url,
                matched_keywords=matched_kws,
                sentiment=sentiment,
                source="farcaster" if is_farcaster else "twitter",
                good_reasons=good_why,
                bad_reasons=bad_why,
            )
            await notifier.send_alert(bot, alert_text)
            passed += 1

        except Exception as e:
            log.error("Error processing tweet %s: %s", getattr(tweet, "id", "?"), e)

    if tweets:
        log.info("[%s] %d tweets → %d alerted | seen=%d old=%d kw=%d score=%d bl=%d",
                 source_label or "main", len(tweets), passed,
                 skipped_seen, skipped_old, skipped_kw, skipped_score, skipped_bl)


async def scrape_keywords_job(context: ContextTypes.DEFAULT_TYPE):
    """Use headless browser to run next keyword batch search on Twitter."""
    if not scraper.ready:
        return
    blacklist       = db.get_blacklist()
    custom_keywords = db.get_custom_keywords()
    priority_chains = db.get_priority_chains()
    tweets          = await scraper.search_next_batch()
    await _process_tweets(tweets, context.bot, blacklist, source_label="Keyword Search",
                          custom_keywords=custom_keywords, priority_chains=priority_chains)



async def scrape_account_job(context: ContextTypes.DEFAULT_TYPE):
    """Scrape next account in rotation (accounts + default alpha list)."""
    if not scraper.ready:
        return
    blacklist       = db.get_blacklist()
    priority_chains = db.get_priority_chains()
    scraper.update_accounts(db.get_accounts())
    tweets = await scraper.scrape_next_account()
    await _process_tweets(tweets, context.bot, blacklist, source_label="Account",
                          require_keywords=False, priority_chains=priority_chains)


async def scrape_home_job(context: ContextTypes.DEFAULT_TYPE):
    """Scan home timeline for keyword matches."""
    if not scraper.ready:
        return
    blacklist       = db.get_blacklist()
    priority_chains = db.get_priority_chains()
    tweets          = await scraper.scrape_home_timeline()
    await _process_tweets(tweets, context.bot, blacklist, source_label="Home Timeline",
                          priority_chains=priority_chains)


# ─────────────────────────────────────────────────────────────────────────────
# Research mode helpers
# ─────────────────────────────────────────────────────────────────────────────

async def _process_tweets_research(
    tweets: list,
    bot,
    blacklist: list,
    task_id: int,
    priority_chains: list = None,
) -> int:
    """Like _process_tweets but tags tweets with task_id and sends to channel."""
    count = 0
    for tweet in tweets:
        try:
            if _tweet_too_old(tweet):
                continue

            tweet_id = str(tweet.id)
            if db.is_tweet_seen(tweet_id):
                continue

            text = tweet.text or ""
            if analyzer.is_blacklisted(text, blacklist):
                continue

            # Research query already ensures relevance; just curate for quality
            matched_kws = analyzer.find_matched_keywords(text)

            curation_score, reject_reason = analyzer.curate_score(tweet, text, priority_chains)
            if reject_reason:
                log.info("Research rejected [%s]: %s", reject_reason, text[:60])
                continue
            if curation_score < config.MIN_ALPHA_SCORE:
                continue

            risk_flags = analyzer.detect_risks(tweet)
            categories = analyzer.detect_categories(text, matched_kws)
            chains     = analyzer.detect_chains(text)
            age_days   = analyzer.account_age_days(tweet)
            sentiment  = analyzer.sentiment_score(text)
            good_why, bad_why = analyzer.generate_verdict(text, categories, risk_flags, curation_score, chains)

            username     = tweet.user.screen_name or "unknown"
            display_name = tweet.user.name or username
            followers    = getattr(tweet.user, "followers_count", 0) or 0
            likes        = getattr(tweet, "favorite_count", 0) or 0
            retweets     = getattr(tweet, "retweet_count", 0) or 0
            tweet_url    = f"https://twitter.com/{username}/status/{tweet_id}"

            db.save_tweet(
                tweet_id, username, display_name, text, curation_score,
                categories, chains, risk_flags, followers, age_days,
                likes, retweets, tweet_url, research_task_id=task_id,
            )

            alert_text = notifier.format_instant_alert(
                tweet_text=text,
                username=username,
                display_name=display_name,
                score=curation_score,
                categories=categories,
                chains=chains,
                risk_flags=risk_flags,
                followers=followers,
                account_age_days=age_days,
                likes=likes,
                retweets=retweets,
                tweet_url=tweet_url,
                matched_keywords=matched_kws,
                sentiment=sentiment,
                good_reasons=good_why,
                bad_reasons=bad_why,
            )
            await notifier.send_research_alert(bot, alert_text)
            count += 1

        except Exception as e:
            log.error("Error processing research tweet %s: %s", getattr(tweet, "id", "?"), e)
    return count


async def follow_tracker_job(context: ContextTypes.DEFAULT_TYPE):
    """Every 30 min: check follows of tracked accounts, alert on new ones."""
    # Follow tracking requires browser (disabled - bot now runs browserless)
    return

    trackers = db.get_follow_trackers()
    if not trackers:
        return

    for tracker_sn in trackers:
        try:
            following = await browser_scraper.get_following(tracker_sn)
            if not following:
                continue

            known_ids    = db.get_known_follows(tracker_sn)
            new_follows  = [u for u in following if u["id"] and u["id"] not in known_ids]

            # First run — just seed the DB silently
            if not known_ids:
                db.save_follows(tracker_sn, [(u["id"], u["screen_name"]) for u in following])
                log.info("Follow tracker seeded @%s: %d accounts", tracker_sn, len(following))
                continue

            # Save new follows
            if new_follows:
                db.save_follows(tracker_sn, [(u["id"], u["screen_name"]) for u in new_follows])

            # Alert for each new follow — dedupe across trackers this session
            for u in new_follows:
                fid = u["id"]
                if fid in _alerted_follow_ids:
                    log.debug("Follow dedup: @%s already alerted this session", u["screen_name"])
                    continue
                _alerted_follow_ids.add(fid)

                bio = u.get("description", "")
                alert = notifier.format_follow_alert(
                    tracker_sn=tracker_sn,
                    followed_sn=u["screen_name"],
                    followed_name=u.get("name", u["screen_name"]),
                    followed_followers=u.get("followers_count", 0),
                    followed_bio=bio,
                    matched_categories=[],
                )
                await notifier.send_alert(context.bot, alert)
                log.info("Follow alert: @%s followed @%s", tracker_sn, u["screen_name"])

        except Exception as e:
            log.error("follow_tracker_job error for @%s: %s", tracker_sn, e)


async def research_rotation_job(context: ContextTypes.DEFAULT_TYPE):
    """Runs every hour: cycles through each active research task's next category."""
    if not scraper.ready:
        return

    tasks = db.get_active_research_tasks()
    if not tasks:
        return

    blacklist       = db.get_blacklist()
    priority_chains = db.get_priority_chains()
    now_utc         = datetime.now(timezone.utc)

    for task in tasks:
        task_id        = task["id"]
        network        = task["network"]
        cats           = task["categories"]
        duration_hours = task["duration_hours"]
        started_at     = task["started_at"]
        # Skip categories removed from config (e.g. memecoins)
        valid_cats = [c for c in cats if c in config.CATEGORY_KEYWORDS]
        if not valid_cats:
            db.advance_research_task(task_id, findings_added=0)
            continue
        cat_idx     = task["current_cat_idx"] % len(valid_cats)
        current_cat = valid_cats[cat_idx]
        # Sync the stored index to valid_cats length to avoid drift
        task = dict(task)
        task["current_cat_idx"] = cat_idx

        # Also include presales keywords when new_projects is selected
        search_cats = [current_cat]
        if current_cat == "new_projects":
            search_cats.append("presales")

        # Build keyword query — mix full phrases and short single-word terms
        kws = []
        for sc in search_cats:
            kws.extend(config.CATEGORY_KEYWORDS.get(sc, [])[:6])
        phrase_terms = [f'"{kw}"' for kw in kws[:6]]
        # Add first word of each keyword as a looser fallback
        short_terms  = list(dict.fromkeys(
            kw.split()[0] for kw in kws if len(kw.split()[0]) > 4
        ))[:4]
        kw_query = " OR ".join(phrase_terms + short_terms)

        # Network search — use known ticker/name variants if available
        net_variants = config.NETWORK_SEARCH_TERMS.get(
            network.lower(),
            [network]
        )[:3]
        net_query = " OR ".join(f'"{v}"' for v in net_variants)

        full_query = f'({kw_query}) ({net_query}) lang:en -is:retweet'

        label = f"research/{network}/{current_cat}"
        log.info("Research task %d: searching [%s] query=%s", task_id, label, full_query[:120])
        tweets = await scraper.search_tweets(full_query)
        log.info("Research task %d [%s]: %d tweets fetched", task_id, label, len(tweets))
        found  = await _process_tweets_research(tweets, context.bot, blacklist, task_id, priority_chains)
        db.advance_research_task(task_id, findings_added=found)

        # Notify owner of hourly progress
        emoji = next((e for k, e, _ in _RESEARCH_CATS if k == current_cat), "🔍")
        cat_label = next((l for k, _, l in _RESEARCH_CATS if k == current_cat), current_cat)
        await context.bot.send_message(
            config.OWNER_ID,
            f"🔬 *Research [{network}]* — {emoji} {cat_label}\n"
            f"Found *{found}* new signals this hour.",
            parse_mode="Markdown",
        )

        # Check if 24h duration has elapsed
        if duration_hours is not None:
            try:
                started = datetime.fromisoformat(started_at).replace(tzinfo=timezone.utc)
            except Exception:
                started = now_utc
            elapsed = (now_utc - started).total_seconds() / 3600

            if elapsed >= duration_hours:
                # Send summary report
                findings = db.get_research_findings(task_id, started_at)
                report   = notifier.format_research_summary(network, findings, cats, elapsed)
                for part in notifier._split_message(report, 4000):
                    await notifier.send_message(context.bot, config.CHANNEL_ID, part)
                    await notifier.send_message(context.bot, config.OWNER_ID, part)
                db.finish_research_task(task_id)
                log.info("Research task %d complete after %.1fh", task_id, elapsed)


# ─────────────────────────────────────────────────────────────────────────────
# Daily report job
# ─────────────────────────────────────────────────────────────────────────────

async def daily_report_job(context: ContextTypes.DEFAULT_TYPE):
    alerts = db.get_todays_alerts()
    report = notifier.format_daily_report(alerts)
    await notifier.send_report(context.bot, report)
    log.info("Daily report sent. %d alerts included.", len(alerts))


async def daily_cleanup_job(context: ContextTypes.DEFAULT_TYPE):
    """Prune old tweets and vacuum DB to keep storage lean."""
    deleted = db.prune_old_tweets(keep_days=14)
    log.info("Daily cleanup: removed %d old tweet rows, VACUUM done.", deleted)


# ─────────────────────────────────────────────────────────────────────────────
# Telegram command handlers
# ─────────────────────────────────────────────────────────────────────────────

def _owner_only(func):
    """Decorator: only respond to the owner."""
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != config.OWNER_ID:
            await update.message.reply_text("⛔ Unauthorized.")
            return
        return await func(update, context)
    wrapper.__name__ = func.__name__
    return wrapper


@_owner_only
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🤖 *XTrackerBot is running!*\n\n"
        f"Tracking *{sum(len(v) for v in config.CATEGORY_KEYWORDS.values())}* keywords "
        f"across *{len(config.CHAIN_PATTERNS)}* chains.\n\n"
        "Commands:\n"
        "/status — Bot status\n"
        "/report — Trigger daily report now\n"
        "/add\\_account @handle — Monitor a Twitter account\n"
        "/remove\\_account @handle — Stop monitoring\n"
        "/accounts — List monitored accounts\n"
        "/blacklist word — Add blacklisted keyword\n"
        "/unblacklist word — Remove blacklisted keyword\n"
        "/blacklisted — Show blacklist\n"
        "/add\\_source URL — Add extra source\n"
        "/sources — List extra sources\n"
        "/research — Research a specific network by category\n"
        "/research\\_tasks — List all research tasks\n"
        "/stop\\_research id — Cancel a research task\n"
        "/track\\_follows @handle — Track an account's new follows\n"
        "/untrack\\_follows @handle — Stop tracking follows\n"
        "/tracked\\_follows — List follow trackers\n"
        "/add\\_keyword term — Add a custom search keyword\n"
        "/remove\\_keyword term — Remove a custom keyword\n"
        "/keywords — List custom keywords\n"
        "/find\\_mint name — Find mint link for a collection\n"
        "/cancel\\_mint — Stop mint search, resume scraping\n"
        "/help — Show this message",
        parse_mode="Markdown",
    )


@_owner_only
async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    accounts  = db.get_accounts()
    blacklist = db.get_blacklist()
    sources   = db.get_sources()
    today_ct  = len(db.get_todays_alerts())
    http_status    = "✅ Connected" if scraper.ready else "❌ Not connected"
    browser_status = "✅ Ready (httpx)" if scraper.ready else "❌ Auth error"
    active_research = len(db.get_active_research_tasks())

    await update.message.reply_text(
        f"📊 *XTrackerBot Status*\n\n"
        f"HTTP scraper: {http_status}\n"
        f"Browser search: {browser_status}\n"
        f"Keywords tracked: {sum(len(v) for v in config.CATEGORY_KEYWORDS.values())}\n"
        f"Keyword queries: {len(scraper._search_queries)}\n"
        f"Alpha accounts: {scraper.total_accounts}\n"
        f"Keywords: every {config.KEYWORD_INTERVAL_SEC//60}min · Accounts: every {config.ACCOUNT_INTERVAL_SEC//60}min\n"
        f"Daily report: {config.REPORT_HOUR:02d}:{config.REPORT_MINUTE:02d} Toronto\n\n"
        f"User-added accounts: {len(accounts)}\n"
        f"Blacklisted keywords: {len(blacklist)}\n"
        f"Active research tasks: {active_research}\n"
        f"Follow trackers: {len(db.get_follow_trackers())}/10\n"
        f"Alerts today: {today_ct}",
        parse_mode="Markdown",
    )


@_owner_only
async def cmd_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("📤 Generating report…")
    alerts = db.get_todays_alerts()
    report = notifier.format_daily_report(alerts)
    await notifier.send_report(context.bot, report)


@_owner_only
async def cmd_add_account(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /add_account @handle")
        return
    handle = context.args[0].lstrip("@").lower()
    db.add_account(handle)
    await update.message.reply_text(f"✅ Now monitoring @{handle}")


@_owner_only
async def cmd_remove_account(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /remove_account @handle")
        return
    handle = context.args[0].lstrip("@").lower()
    db.remove_account(handle)
    await update.message.reply_text(f"🗑 Stopped monitoring @{handle}")


@_owner_only
async def cmd_accounts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    accounts = db.get_accounts()
    if not accounts:
        await update.message.reply_text("No accounts monitored yet. Use /add_account @handle")
        return
    text = "👀 *Monitored Accounts:*\n" + "\n".join(f"• @{a}" for a in accounts)
    await update.message.reply_text(text, parse_mode="Markdown")


@_owner_only
async def cmd_blacklist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /blacklist keyword")
        return
    kw = " ".join(context.args).lower()
    db.add_blacklist(kw)
    await update.message.reply_text(f"🚫 Blacklisted: `{kw}`", parse_mode="Markdown")


@_owner_only
async def cmd_unblacklist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /unblacklist keyword")
        return
    kw = " ".join(context.args).lower()
    db.remove_blacklist(kw)
    await update.message.reply_text(f"✅ Removed from blacklist: `{kw}`", parse_mode="Markdown")


@_owner_only
async def cmd_blacklisted(update: Update, context: ContextTypes.DEFAULT_TYPE):
    blacklist = db.get_blacklist()
    if not blacklist:
        await update.message.reply_text("Blacklist is empty.")
        return
    text = "🚫 *Blacklisted Keywords:*\n" + "\n".join(f"• `{k}`" for k in blacklist)
    await update.message.reply_text(text, parse_mode="Markdown")


@_owner_only
async def cmd_add_source(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /add_source https://example.com")
        return
    url = context.args[0]
    label = " ".join(context.args[1:]) if len(context.args) > 1 else ""
    db.add_source(url, label)
    await update.message.reply_text(f"✅ Source added: {url}")


@_owner_only
async def cmd_sources(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sources = db.get_sources()
    if not sources:
        await update.message.reply_text("No extra sources yet. Use /add_source URL")
        return
    lines = ["🌐 *Extra Sources:*"]
    for s in sources:
        label = f" ({s['label']})" if s["label"] else ""
        lines.append(f"• {s['url']}{label}")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


# ─────────────────────────────────────────────────────────────────────────────
# Custom keyword commands
# ─────────────────────────────────────────────────────────────────────────────

@_owner_only
async def cmd_add_keyword(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /add_keyword <term>\nExample: /add_keyword pepe inu")
        return
    term = " ".join(context.args).lower().strip()
    added = db.add_custom_keyword(term)
    if not added:
        await update.message.reply_text(f'⚠️ "{term}" is already in your custom keywords.')
        return
    scraper.update_search_queries(_build_search_queries())
    await update.message.reply_text(
        f'✅ Added *"{term}"* to keyword search\n_Will appear in next scrape cycle._',
        parse_mode="Markdown",
    )


@_owner_only
async def cmd_remove_keyword(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /remove_keyword <term>")
        return
    term = " ".join(context.args).lower().strip()
    removed = db.remove_custom_keyword(term)
    if not removed:
        await update.message.reply_text(f'⚠️ "{term}" not found in custom keywords.')
        return
    scraper.update_search_queries(_build_search_queries())
    await update.message.reply_text(f'🗑 Removed *"{term}"* from keyword search.', parse_mode="Markdown")


@_owner_only
async def cmd_keywords(update: Update, context: ContextTypes.DEFAULT_TYPE):
    custom = db.get_custom_keywords()
    if not custom:
        await update.message.reply_text(
            "No custom keywords yet.\nUse /add_keyword <term> to add one."
        )
        return
    lines = [f"🔍 *Custom Keywords ({len(custom)}):*\n"]
    for kw in custom:
        lines.append(f"• {kw}")
    lines.append("\n_Use /remove_keyword <term> to delete._")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


# ─────────────────────────────────────────────────────────────────────────────
# Priority chain commands
# ─────────────────────────────────────────────────────────────────────────────

@_owner_only
async def cmd_add_chain(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /add_chain <name>\nExample: /add_chain Monad")
        return
    chain = " ".join(context.args).strip()
    added = db.add_priority_chain(chain)
    if not added:
        await update.message.reply_text(f'⚠️ *{chain}* is already a priority chain.', parse_mode="Markdown")
        return
    await update.message.reply_text(
        f'✅ *{chain}* added to priority chains — tweets on this chain now score higher.',
        parse_mode="Markdown",
    )


@_owner_only
async def cmd_remove_chain(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /remove_chain <name>")
        return
    chain = " ".join(context.args).strip()
    removed = db.remove_priority_chain(chain)
    if not removed:
        await update.message.reply_text(f'⚠️ *{chain}* not found in priority chains.', parse_mode="Markdown")
        return
    await update.message.reply_text(f'🗑 *{chain}* removed from priority chains.', parse_mode="Markdown")


@_owner_only
async def cmd_chains(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chains = db.get_priority_chains()
    if not chains:
        await update.message.reply_text("No priority chains set.")
        return
    lines = [f"⛓ *Priority Chains ({len(chains)}):*\n"]
    for c in chains:
        lines.append(f"• {c}")
    lines.append("\n_Tweets on these chains score +2. Use /add\\_chain or /remove\\_chain to edit._")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


# ─────────────────────────────────────────────────────────────────────────────
# Follow tracker commands
# ─────────────────────────────────────────────────────────────────────────────

@_owner_only
async def cmd_track_follows(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /track_follows @handle")
        return
    handle = context.args[0].lstrip("@").lower()
    ok = db.add_follow_tracker(handle)
    if not ok:
        await update.message.reply_text("⛔ You can track up to 10 accounts. Remove one first.")
        return
    await update.message.reply_text(
        f"✅ Now tracking follows of *@{handle}*\n"
        f"_First check in ~30 min. New follows will alert you here._",
        parse_mode="Markdown",
    )


@_owner_only
async def cmd_untrack_follows(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /untrack_follows @handle")
        return
    handle = context.args[0].lstrip("@").lower()
    db.remove_follow_tracker(handle)
    await update.message.reply_text(f"🗑 Stopped tracking follows of *@{handle}*", parse_mode="Markdown")


@_owner_only
async def cmd_tracked_follows(update: Update, context: ContextTypes.DEFAULT_TYPE):
    trackers = db.get_follow_trackers()
    if not trackers:
        await update.message.reply_text("No follow trackers set. Use /track_follows @handle")
        return
    lines = ["👀 *Tracked Follow Accounts:*\n"]
    for sn in trackers:
        known = len(db.get_known_follows(sn))
        lines.append(f"• @{sn} — {known} known follows")
    lines.append(f"\n_{len(trackers)}/10 slots used_")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


# ─────────────────────────────────────────────────────────────────────────────
# Mint link finder
# ─────────────────────────────────────────────────────────────────────────────

def _extract_mint_urls(tweet) -> list[str]:
    """Pull non-social URLs from a tweet's expanded entities."""
    found = []
    # Try twikit's urls list (expanded_url)
    try:
        for u in (tweet.urls or []):
            url = u.get("expanded_url") or u.get("url", "")
            if url and not any(d in url for d in _SKIP_URL_DOMAINS):
                found.append(url)
    except Exception:
        pass
    # Fallback: raw t.co links in text (still useful to show)
    if not found:
        for url in re.findall(r'https?://\S+', tweet.text or ""):
            url = url.rstrip(")")
            if not any(d in url for d in _SKIP_URL_DOMAINS):
                found.append(url)
    return found


async def _mint_search_loop(bot, collection: str, jq):
    global _mint_active
    found_urls: set[str] = set()
    queries = [
        f'"{collection}" mint link',
        f'"{collection}" mint',
        f'"{collection}" minting now',
        f'"{collection}" mint live',
    ]
    q_idx = 0
    rounds = 0
    max_rounds = 24  # 12 minutes at 30s intervals

    try:
        while _mint_active and rounds < max_rounds:
            query = queries[q_idx % len(queries)]
            q_idx += 1
            rounds += 1

            tweets = await scraper.search_tweets(query)
            new_this_round = 0
            for tweet in tweets:
                for url in _extract_mint_urls(tweet):
                    if url not in found_urls:
                        found_urls.add(url)
                        new_this_round += 1
                        await bot.send_message(
                            config.OWNER_ID,
                            f"🎯 *{collection}* mint link:\n{url}\n\n"
                            f"_via @{getattr(getattr(tweet, 'user', None), 'screen_name', '?')}_",
                            parse_mode="Markdown",
                        )

            log.info("Mint search round %d [%s]: %d new URLs", rounds, query[:50], new_this_round)

            if not _mint_active:
                break
            await asyncio.sleep(30)

        if _mint_active and rounds >= max_rounds:
            await bot.send_message(
                config.OWNER_ID,
                f"⏱ Mint search for *{collection}* timed out (12 min). "
                f"Found {len(found_urls)} link(s). Use /find_mint again to restart.",
                parse_mode="Markdown",
            )
    except asyncio.CancelledError:
        pass
    except Exception as e:
        log.error("Mint search error: %s", e)
    finally:
        _mint_active = False
        for job in jq.jobs():
            if job.name in _SCRAPE_JOB_NAMES:
                job.enabled = True
        log.info("Mint search ended. Scraping resumed.")


@_owner_only
async def cmd_find_mint(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _mint_active, _mint_task
    if not context.args:
        await update.message.reply_text("Usage: /find_mint <collection name>")
        return
    collection = " ".join(context.args)
    if _mint_active:
        await update.message.reply_text("⚠️ Mint search already running. /cancel_mint to stop it first.")
        return
    if not browser_scraper.ready:
        await update.message.reply_text("❌ Browser scraper not ready.")
        return

    # Pause all scraping jobs
    for job in context.application.job_queue.jobs():
        if job.name in _SCRAPE_JOB_NAMES:
            job.enabled = False

    _mint_active = True
    _mint_task   = asyncio.create_task(
        _mint_search_loop(context.bot, collection, context.application.job_queue)
    )
    await update.message.reply_text(
        f"🔍 Searching for *{collection}* mint link…\n"
        f"All scraping paused. I'll send links as I find them.\n"
        f"_/cancel\\_mint to stop._",
        parse_mode="Markdown",
    )


@_owner_only
async def cmd_cancel_mint(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _mint_active, _mint_task
    if not _mint_active:
        await update.message.reply_text("No mint search running.")
        return
    _mint_active = False
    if _mint_task and not _mint_task.done():
        _mint_task.cancel()
    # Resume jobs immediately
    for job in context.application.job_queue.jobs():
        if job.name in _SCRAPE_JOB_NAMES:
            job.enabled = True
    await update.message.reply_text("🛑 Mint search cancelled. Scraping resumed.")


# ─────────────────────────────────────────────────────────────────────────────
# /research — multi-step conversation
# ─────────────────────────────────────────────────────────────────────────────

def _research_category_keyboard(selected: set[str]) -> InlineKeyboardMarkup:
    buttons = []
    row = []
    for key, emoji, label in _RESEARCH_CATS:
        tick = "✅" if key in selected else "◻️"
        row.append(InlineKeyboardButton(f"{tick} {emoji} {label}", callback_data=f"rcat_{key}"))
        if len(row) == 1:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton("✅ All Categories", callback_data="rcat_all")])
    buttons.append([
        InlineKeyboardButton("Done ✓", callback_data="rcat_done"),
        InlineKeyboardButton("❌ Cancel", callback_data="rcat_cancel"),
    ])
    return InlineKeyboardMarkup(buttons)


@_owner_only
async def cmd_research(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["research"] = {"selected": set()}
    await update.message.reply_text(
        "🔬 *Network Research Mode*\n\n"
        "Which blockchain network do you want to research?\n"
        "_e.g. Solana, Base, Ethereum, BNB, Arbitrum_",
        parse_mode="Markdown",
    )
    return RSTATE_NETWORK


async def research_network_received(update: Update, context: ContextTypes.DEFAULT_TYPE):
    network = update.message.text.strip()
    if not network:
        await update.message.reply_text("Please enter a valid network name.")
        return RSTATE_NETWORK

    context.user_data["research"]["network"] = network
    selected = context.user_data["research"]["selected"]
    kb = _research_category_keyboard(selected)
    await update.message.reply_text(
        f"📡 Network: *{network}*\n\n"
        "Select the categories to research:\n_(tap to toggle, then press Done)_",
        parse_mode="Markdown",
        reply_markup=kb,
    )
    return RSTATE_CATEGORIES


async def research_toggle_category(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data  # e.g. rcat_memecoins or rcat_all or rcat_done or rcat_cancel

    selected: set[str] = context.user_data["research"]["selected"]
    network = context.user_data["research"].get("network", "?")

    if data == "rcat_cancel":
        await query.edit_message_text("❌ Research cancelled.")
        context.user_data.pop("research", None)
        return ConversationHandler.END

    if data == "rcat_all":
        selected.clear()
        selected.update(key for key, _, _ in _RESEARCH_CATS)
    elif data == "rcat_done":
        if not selected:
            await query.answer("Please select at least one category.", show_alert=True)
            return RSTATE_CATEGORIES
        # Move to duration selection
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("⏱ 24 Hours", callback_data="rdur_24h")],
            [InlineKeyboardButton("♾ Until I Cancel", callback_data="rdur_forever")],
            [InlineKeyboardButton("❌ Cancel", callback_data="rdur_cancel")],
        ])
        cat_labels = " · ".join(
            f"{e} {l}" for k, e, l in _RESEARCH_CATS if k in selected
        )
        await query.edit_message_text(
            f"📡 *{network}* — {cat_labels}\n\n"
            "How long should I research?",
            parse_mode="Markdown",
            reply_markup=kb,
        )
        return RSTATE_DURATION
    else:
        cat_key = data.replace("rcat_", "")
        if cat_key in selected:
            selected.discard(cat_key)
        else:
            selected.add(cat_key)

    kb = _research_category_keyboard(selected)
    await query.edit_message_reply_markup(reply_markup=kb)
    return RSTATE_CATEGORIES


async def research_duration_selected(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data

    if data == "rdur_cancel":
        await query.edit_message_text("❌ Research cancelled.")
        context.user_data.pop("research", None)
        return ConversationHandler.END

    research  = context.user_data.get("research", {})
    network   = research.get("network", "Unknown")
    selected  = list(research.get("selected", set()))
    # Also include presales when new_projects is selected
    if "new_projects" in selected and "presales" not in selected:
        selected.append("presales")

    duration_hours = 24 if data == "rdur_24h" else None
    dur_label      = "24 hours" if duration_hours else "until cancelled"

    task_id = db.add_research_task(network, selected, duration_hours)

    cat_labels = " · ".join(
        f"{e} {l}" for k, e, l in _RESEARCH_CATS if k in selected
    )
    await query.edit_message_text(
        f"✅ *Research task #{task_id} started!*\n\n"
        f"📡 Network: *{network}*\n"
        f"Categories: {cat_labels}\n"
        f"Duration: {dur_label}\n\n"
        f"_Runs every hour, cycling through categories. Findings go to the channel._\n"
        f"Use /stop\\_research {task_id} to cancel early.",
        parse_mode="Markdown",
    )

    context.user_data.pop("research", None)
    log.info("Research task %d created: %s / %s / %s", task_id, network, selected, dur_label)
    return ConversationHandler.END


async def research_cancel_conv(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("research", None)
    await update.message.reply_text("❌ Research setup cancelled.")
    return ConversationHandler.END


@_owner_only
async def cmd_research_tasks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tasks = db.get_all_research_tasks()
    if not tasks:
        await update.message.reply_text("No research tasks found.")
        return

    lines = ["🔬 *Research Tasks:*\n"]
    for t in tasks:
        status_icon = {"active": "🟢", "done": "✅", "cancelled": "❌"}.get(t["status"], "❓")
        dur = f"{t['duration_hours']}h" if t["duration_hours"] else "∞"
        cats = " · ".join(
            f"{e}" for k, e, _ in _RESEARCH_CATS if k in t["categories"]
        )
        lines.append(
            f"{status_icon} *#{t['id']}* — {t['network']} {cats}\n"
            f"  Duration: {dur} · Findings: {t['findings_count']}"
        )
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


@_owner_only
async def cmd_stop_research(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /stop_research <task_id>")
        return
    try:
        task_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("Invalid task ID.")
        return
    db.cancel_research_task(task_id)
    await update.message.reply_text(f"✅ Research task #{task_id} cancelled.")


# ─────────────────────────────────────────────────────────────────────────────
# Startup
# ─────────────────────────────────────────────────────────────────────────────

async def post_init(application: Application):
    """Runs after bot connects — authenticate Twitter and schedule jobs."""
    log.info("Bot started. Authenticating…")

    # HTTP scraper — handles accounts, home timeline, AND keyword search (no browser needed)
    http_ok = await scraper.authenticate()
    if http_ok:
        scraper.update_accounts(db.get_accounts())
        scraper.update_search_queries(_build_search_queries())
        log.info("Scraper ready: %d accounts, %d keyword queries",
                 scraper.total_accounts, len(scraper._search_queries))
    else:
        log.warning("Cookies may be expired — cookie_check_job will auto-refresh")

    status_lines = []
    status_lines.append(f"Scraper (httpx, no browser): {'✅' if http_ok else '⚠️ refreshing cookies…'}")
    if http_ok:
        status_lines.append(f"Monitoring {scraper.total_accounts} alpha accounts")
        status_lines.append(f"{len(scraper._search_queries)} keyword queries in rotation")
    status_lines.append(f"Cookie auto-refresh: ✅ enabled (runs refresh_cookies.py when needed)")
    status_lines.append(f"Daily report at {config.REPORT_HOUR:02d}:{config.REPORT_MINUTE:02d} Toronto")

    try:
        await application.bot.send_message(
            config.OWNER_ID,
            "🤖 *XTrackerBot started!*\n\n" + "\n".join(status_lines),
            parse_mode="Markdown",
        )
    except Exception as _e:
        log.warning("Could not send startup message: %s", _e)

    jq: JobQueue = application.job_queue
    toronto_tz = pytz.timezone(config.TIMEZONE)

    # Keyword search — pure httpx, no browser (every 30 min, starts after 30s)
    jq.run_repeating(
        scrape_keywords_job,
        interval=config.KEYWORD_INTERVAL_SEC,
        first=30,
        name="scrape_keywords",
    )

    # Cookie validator — checks every 30 min, spawns refresh_cookies.py if expired
    jq.run_repeating(
        cookie_check_job,
        interval=1800,
        first=60,
        name="cookie_check",
    )

    # Account scraping via HTTP (every 1 hour, starts after 15s)
    if http_ok:
        jq.run_repeating(
            scrape_account_job,
            interval=config.ACCOUNT_INTERVAL_SEC,
            first=15,
            name="scrape_accounts",
        )

        # Home timeline scan every 1 hour
        jq.run_repeating(
            scrape_home_job,
            interval=config.ACCOUNT_INTERVAL_SEC,
            first=90,
            name="scrape_home",
        )

    # Daily report
    jq.run_daily(
        daily_report_job,
        time=dtime(
            hour=config.REPORT_HOUR,
            minute=config.REPORT_MINUTE,
            tzinfo=toronto_tz,
        ),
        name="daily_report",
    )

    # Daily DB cleanup — runs 1 hour after daily report
    cleanup_hour = (config.REPORT_HOUR + 1) % 24
    jq.run_daily(
        daily_cleanup_job,
        time=dtime(hour=cleanup_hour, minute=0, tzinfo=toronto_tz),
        name="daily_cleanup",
    )

    # Research rotation (every hour — checks active tasks, does nothing if none)
    jq.run_repeating(
        research_rotation_job,
        interval=3600,
        first=120,
        name="research_rotation",
    )

    # Follow tracker disabled (requires browser — now running browserless)
    # jq.run_repeating(follow_tracker_job, interval=1800, first=60, name="follow_tracker")

    # Set Telegram command menu (visible in the / button)
    await application.bot.set_my_commands([
        BotCommand("status",         "Live bot health + stats"),
        BotCommand("report",         "Trigger daily report now"),
        BotCommand("research",       "Start a deep-dive research task"),
        BotCommand("find_mint",      "Find mint link for a collection"),
        BotCommand("track_follows",  "Track an account's new follows"),
        BotCommand("add_keyword",    "Add custom search term"),
        BotCommand("add_chain",      "Add a priority chain"),
        BotCommand("remove_chain",   "Remove a priority chain"),
        BotCommand("chains",         "List priority chains"),
        BotCommand("accounts",       "List monitored accounts"),
        BotCommand("keywords",       "List custom keywords"),
        BotCommand("help",           "Show all commands"),
    ], scope=BotCommandScopeDefault())

    log.info("All jobs scheduled. Bot is live.")


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.error("Unhandled Telegram error: %s", context.error, exc_info=context.error)


async def cmd_verify(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /verify <code> -- complete Twitter 2FA login."""
    if update.effective_user.id != config.OWNER_ID:
        return
    code = " ".join(context.args).strip() if context.args else ""
    if not code:
        await update.message.reply_text("Usage: /verify <6-digit code>")
        return
    await update.message.reply_text("Completing Twitter login with code...")
    import asyncio as _aio
    proc = await _aio.create_subprocess_exec(
        "python3", "refresh_cookies.py", "--code", code,
        cwd="/home/lorris/xtrackerbot",
        stdout=_aio.subprocess.PIPE,
        stderr=_aio.subprocess.STDOUT,
    )
    try:
        stdout, _ = await _aio.wait_for(proc.communicate(), timeout=150)
    except _aio.TimeoutError:
        proc.kill()
        await update.message.reply_text("Cookie refresh timed out.")
        return
    if proc.returncode == 0:
        import re as _re
        from pathlib import Path as _Path
        env_text = _Path("/home/lorris/xtrackerbot/.env").read_text()
        m_auth = _re.search(r"^TWITTER_AUTH_TOKEN=(.+)$", env_text, _re.MULTILINE)
        m_ct0  = _re.search(r"^TWITTER_CT0=(.+)$",  env_text, _re.MULTILINE)
        if m_auth and m_ct0:
            scraper._save_fresh_cookies(m_auth.group(1).strip(), m_ct0.group(1).strip())
            scraper._ready = True
        await update.message.reply_text("Cookies refreshed! Bot is back online.")
    elif proc.returncode == 2:
        await update.message.reply_text("Still needs a code. Check your email/SMS and try /verify again.")
    else:
        out = stdout.decode()[-300:] if stdout else "(no output)"
        await update.message.reply_text("Login failed: " + out)



async def cmd_setcookies(update, context):
    """Handle /setcookies <auth_token> <ct0> -- manually update Twitter cookies."""
    if update.effective_user.id != config.OWNER_ID:
        return
    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text(
            "Usage: /setcookies <auth_token> <ct0>\n\n"
            "To get these from Chrome:\n"
            "1. Open x.com, press F12\n"
            "2. Application tab > Cookies > https://x.com\n"
            "3. Copy auth_token value\n"
            "4. Copy ct0 value\n"
            "5. Send: /setcookies <auth_token> <ct0>"
        )
        return
    auth_token = args[0].strip()
    ct0 = args[1].strip()
    import re as _re
    from pathlib import Path as _Path
    env_path = _Path("/home/lorris/xtrackerbot/.env")
    text_env = env_path.read_text()
    text_env = _re.sub(r"^TWITTER_AUTH_TOKEN=.*$", f"TWITTER_AUTH_TOKEN={auth_token}", text_env, flags=_re.MULTILINE)
    text_env = _re.sub(r"^TWITTER_CT0=.*$", f"TWITTER_CT0={ct0}", text_env, flags=_re.MULTILINE)
    env_path.write_text(text_env)
    scraper._save_fresh_cookies(auth_token, ct0)
    scraper._ready = True
    await update.message.reply_text("Cookies updated! Bot is now scraping.")


def main():
    db.init_db()

    app = (
        Application.builder()
        .token(config.BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    # Research conversation handler (must be registered before plain command handlers)
    research_conv = ConversationHandler(
        entry_points=[CommandHandler("research", cmd_research)],
        states={
            RSTATE_NETWORK: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, research_network_received),
            ],
            RSTATE_CATEGORIES: [
                CallbackQueryHandler(research_toggle_category, pattern=r"^rcat_"),
            ],
            RSTATE_DURATION: [
                CallbackQueryHandler(research_duration_selected, pattern=r"^rdur_"),
            ],
        },
        fallbacks=[CommandHandler("cancel", research_cancel_conv)],
        per_user=True,
        per_chat=True,
    )
    app.add_handler(research_conv)

    app.add_handler(CommandHandler("start",            cmd_start))
    app.add_handler(CommandHandler("help",             cmd_start))
    app.add_handler(CommandHandler("status",           cmd_status))
    app.add_handler(CommandHandler("report",           cmd_report))
    app.add_handler(CommandHandler("add_account",      cmd_add_account))
    app.add_handler(CommandHandler("remove_account",   cmd_remove_account))
    app.add_handler(CommandHandler("accounts",         cmd_accounts))
    app.add_handler(CommandHandler("blacklist",        cmd_blacklist))
    app.add_handler(CommandHandler("unblacklist",      cmd_unblacklist))
    app.add_handler(CommandHandler("blacklisted",      cmd_blacklisted))
    app.add_handler(CommandHandler("add_source",       cmd_add_source))
    app.add_handler(CommandHandler("sources",          cmd_sources))
    app.add_handler(CommandHandler("research_tasks",   cmd_research_tasks))
    app.add_handler(CommandHandler("stop_research",    cmd_stop_research))
    app.add_handler(CommandHandler("track_follows",    cmd_track_follows))
    app.add_handler(CommandHandler("untrack_follows",  cmd_untrack_follows))
    app.add_handler(CommandHandler("tracked_follows",  cmd_tracked_follows))
    app.add_handler(CommandHandler("add_keyword",      cmd_add_keyword))
    app.add_handler(CommandHandler("remove_keyword",   cmd_remove_keyword))
    app.add_handler(CommandHandler("keywords",         cmd_keywords))
    app.add_handler(CommandHandler("add_chain",        cmd_add_chain))
    app.add_handler(CommandHandler("remove_chain",     cmd_remove_chain))
    app.add_handler(CommandHandler("chains",           cmd_chains))
    app.add_handler(CommandHandler("find_mint",        cmd_find_mint))
    app.add_handler(CommandHandler("cancel_mint",      cmd_cancel_mint))
    app.add_handler(CommandHandler("verify",           cmd_verify))
    app.add_handler(CommandHandler("setcookies",       cmd_setcookies))

    app.add_error_handler(error_handler)

    log.info("Starting XTrackerBot…")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
