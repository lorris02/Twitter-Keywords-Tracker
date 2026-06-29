"""Format and send Telegram messages — High-Signal Curation Mode."""
import logging
import re
from datetime import date
from collections import defaultdict

import config
from analyzer import extract_nft_links

log = logging.getLogger(__name__)

# ── Category display map (order matters for report) ───────────────────────────

CATEGORY_DISPLAY = [
    ("memecoins",   "🐸", "Meme Coins"),
    ("gaming",      "🎮", "GameFi"),
    ("nfts",        "🎨", "NFTs"),
    ("airdrops",    "🎁", "Airdrops"),
    ("new_projects","🚀", "New Projects / Presales"),
    ("presales",    "🚀", "New Projects / Presales"),
    ("general",     "📌", "General"),
]

_CAT_EMOJI = {cat: emoji for cat, emoji, _ in CATEGORY_DISPLAY}
_CAT_LABEL = {cat: label for cat, _, label in CATEGORY_DISPLAY}

_MD_SPECIAL = re.compile(r'[_*`\[\]]')

def _safe(text: str) -> str:
    """Strip Markdown special chars from user-generated text so Telegram doesn't choke."""
    return _MD_SPECIAL.sub('', text)


def _primary_category(categories: list[str]) -> tuple[str, str, str]:
    """Return (key, emoji, label) for the highest-priority category."""
    order = [c for c, _, _ in CATEGORY_DISPLAY]
    for cat in order:
        if cat in categories:
            return cat, _CAT_EMOJI[cat], _CAT_LABEL[cat]
    return "general", "📌", "General"


def _fmt_followers(n: int) -> str:
    if n >= 1_000_000:
        return f"{n/1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n/1_000:.1f}K"
    return str(n)


def _append_nft_links(lines: list[str], tweet_text: str):
    links = extract_nft_links(tweet_text)
    if not any(links.values()):
        return

    if links["mint"]:
        lines.append(f"🖼 *Mint Link:* {links['mint'][0]}")
        for extra in links["mint"][1:]:
            lines.append(f"🖼 *Mint Link:* {extra}")

    if links["opensea"]:
        lines.append(f"🌊 *OpenSea:* {links['opensea'][0]}")
        for extra in links["opensea"][1:]:
            lines.append(f"🌊 *OpenSea:* {extra}")

    if links["twitter"]:
        lines.append(f"🐦 *Twitter/X:* {links['twitter'][0]}")
        for extra in links["twitter"][1:]:
            lines.append(f"🐦 *Twitter/X:* {extra}")


# ── Instant alert (DM only) ───────────────────────────────────────────────────

def format_instant_alert(
    tweet_text: str,
    username: str,
    display_name: str,
    score: int,
    categories: list[str],
    chains: list[str],
    risk_flags: list[str],
    followers: int,
    account_age_days: int,
    likes: int,
    retweets: int,
    tweet_url: str,
    matched_keywords: list[str],
    sentiment: tuple[str, str] | None = None,   # (label, emoji)
    source: str = "twitter",                     # "twitter" or "farcaster"
    good_reasons: str = "",
    bad_reasons: str = "",
) -> str:
    _, cat_emoji, cat_label = _primary_category(categories)
    chains_str = " · ".join(c.upper() for c in chains) if chains else "Unknown chain"
    followers_str = _fmt_followers(followers)

    source_tag = "🟣 Farcaster" if source == "farcaster" else "🐦 Twitter"

    # Score indicator
    if score >= 7:
        score_icon = "🔥"
    elif score >= 5:
        score_icon = "⭐"
    elif score >= 3:
        score_icon = "✅"
    else:
        score_icon = "👀"

    lines = [
        f"{score_icon} *NEW ALPHA* — {cat_emoji} {cat_label}",
        f"━━━━━━━━━━━━━━━━━━━━",
        f"{source_tag} · @{username} · {followers_str} followers · {chains_str}",
        f"",
        f"_{_safe(tweet_text[:350].strip())}_",
        f"",
    ]

    # Sentiment line
    if sentiment:
        sent_label, sent_emoji = sentiment
        lines.append(f"{sent_emoji} {sent_label} · ❤️ {likes:,} · 🔁 {retweets:,} · Score: {score}/8")
    else:
        lines.append(f"❤️ {likes:,} · 🔁 {retweets:,} · Score: {score}/8")

    # NFT links: include any mint/OpenSea/X links present in the tweet text.
    if "nfts" in categories:
        _append_nft_links(lines, tweet_text)

    # Verdict — why good / why bad
    if good_reasons:
        lines.append(f"✅ *Why good:* {good_reasons}")
    if bad_reasons:
        lines.append(f"🚩 *Red flags:* {bad_reasons}")
    elif risk_flags:
        lines.append(f"⚠️ {' · '.join(risk_flags)}")

    lines.append(f"🔗 [View on X]({tweet_url})")

    return "\n".join(lines)


# ── Daily curated report (channel) ────────────────────────────────────────────

def format_daily_report(alerts: list[dict]) -> str:
    if not alerts:
        return (
            "📊 *Daily Alpha Report*\n\n"
            "No high-signal projects found today.\n"
            "_Standards held. Nothing passed curation._"
        )

    today = date.today().strftime("%B %d, %Y")

    # Group by display category (merge presales into new_projects)
    grouped: dict[str, list[dict]] = defaultdict(list)
    seen_ids = set()
    for a in sorted(alerts, key=lambda x: -x["score"]):
        if a["tweet_id"] in seen_ids:
            continue
        seen_ids.add(a["tweet_id"])
        cats = a.get("categories", ["general"])
        # Map presales → new_projects for grouping
        primary = next(
            (c for c, _, _ in CATEGORY_DISPLAY if c in cats and c != "presales"),
            "general"
        )
        if "presales" in cats and primary == "general":
            primary = "new_projects"
        grouped[primary].append(a)

    total = len(seen_ids)
    high = sum(1 for a in alerts if a["score"] >= 6)

    lines = [
        f"📊 *DAILY ALPHA REPORT — {today}*",
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
        f"",
        f"*{total} high-signal projects found today.*",
        f"🔥 Top-tier (6+/8): {high}",
        f"",
    ]

    # Output categories in defined order, skip empty/weak ones
    emitted_labels = set()
    for cat_key, cat_emoji, cat_label in CATEGORY_DISPLAY:
        if cat_label in emitted_labels:
            continue
        items = grouped.get(cat_key, [])
        if not items:
            continue
        emitted_labels.add(cat_label)

        # Limit 3-5 per category, best first
        items = items[:5]

        lines.append(f"{cat_emoji} *{cat_label}*")
        lines.append("──────────────────")

        for a in items:
            followers_str = _fmt_followers(a.get("followers", 0))
            username = a.get("username", "unknown")
            tweet_text = a.get("tweet_text", "")
            tweet_url = a.get("tweet_url", "")
            risk_flags = a.get("risk_flags", [])
            chains = a.get("chains", [])
            chain_str = f" · {', '.join(c.upper() for c in chains[:2])}" if chains else ""

            # 2-line entry
            summary = _safe(tweet_text[:160].strip())
            if len(tweet_text) > 160:
                summary += "…"

            entry = f"• *@{username}* · {followers_str} followers{chain_str}\n  _{summary}_"

            # NFT free mint link
            if cat_key == "nfts":
                links = extract_nft_links(tweet_text)
                if links["mint"]:
                    entry += f"\n  🖼 [Mint here]({links['mint'][0]})"
                if links["opensea"]:
                    entry += f"\n  🌊 [OpenSea]({links['opensea'][0]})"
                if links["twitter"]:
                    entry += f"\n  🐦 [Twitter/X]({links['twitter'][0]})"

            # Risk warning
            if risk_flags:
                short_risks = " · ".join(risk_flags[:2])
                entry += f"\n  ⚠️ {short_risks}"

            # X link — always include
            if tweet_url:
                entry += f"\n  🔗 [View on X]({tweet_url})"

            lines.append(entry)
            lines.append("")

        lines.append("")

    if len(lines) <= 8:
        return (
            "📊 *Daily Alpha Report*\n\n"
            "No high-signal projects passed curation today.\n"
            "_Quality over quantity — nothing met the bar._"
        )

    lines.append("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
    lines.append("_XTrackerBot · Quality over quantity_")
    return "\n".join(lines)


# ── Send helpers ───────────────────────────────────────────────────────────────

async def send_message(bot, chat_id: int, text: str, disable_preview: bool = True):
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode="Markdown",
            disable_web_page_preview=disable_preview,
        )
    except Exception as e:
        log.error("Failed to send to %s: %s", chat_id, e)


async def send_alert(bot, text: str):
    """Instant alert → owner DM only."""
    await send_message(bot, config.OWNER_ID, text)


def format_follow_alert(
    tracker_sn: str,
    followed_sn: str,
    followed_name: str,
    followed_followers: int,
    followed_bio: str,
    matched_categories: list[str],
) -> str:
    cat_str = ""
    if matched_categories:
        parts = []
        for cat in matched_categories:
            emoji = _CAT_EMOJI.get(cat, "📌")
            label = _CAT_LABEL.get(cat, cat)
            parts.append(f"{emoji} {label}")
        cat_str = " · ".join(parts)

    followers_str = _fmt_followers(followed_followers)
    bio_preview   = _safe(followed_bio[:120].strip()) + ("…" if len(followed_bio) > 120 else "")

    lines = [
        f"👀 *Follow Alert*",
        f"━━━━━━━━━━━━━━━━━━━━",
        f"*@{tracker_sn}* just followed *@{followed_sn}*",
        f"",
        f"👤 {followed_name} · {followers_str} followers",
    ]
    if bio_preview:
        lines.append(f"_{bio_preview}_")
    if cat_str:
        lines.append(f"")
        lines.append(f"Category match: {cat_str}")
    lines.append(f"")
    lines.append(f"🔗 [View @{followed_sn}](https://twitter.com/{followed_sn})")
    return "\n".join(lines)


async def send_research_alert(bot, text: str):
    """Research finding → channel only."""
    await send_message(bot, config.CHANNEL_ID, text)


async def send_report(bot, text: str):
    """Daily report → owner DM + channel."""
    if len(text) <= 4000:
        await send_message(bot, config.OWNER_ID, text)
        await send_message(bot, config.CHANNEL_ID, text)
    else:
        for part in _split_message(text, 4000):
            await send_message(bot, config.OWNER_ID, part)
            await send_message(bot, config.CHANNEL_ID, part)


def format_research_summary(
    network: str,
    findings: list[dict],
    categories: list[str],
    elapsed_hours: float,
) -> str:
    """24-hour research summary report for a specific network."""
    today = date.today().strftime("%B %d, %Y")
    cat_labels = []
    for cat in categories:
        label = _CAT_LABEL.get(cat, cat.title())
        emoji = _CAT_EMOJI.get(cat, "📌")
        cat_labels.append(f"{emoji} {label}")

    lines = [
        f"🔬 *RESEARCH REPORT — {network.upper()}*",
        f"📅 {today} · {elapsed_hours:.0f}h scan",
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
        f"*Categories:* {' · '.join(cat_labels)}",
        f"",
    ]

    if not findings:
        lines.append("_No high-signal findings for this network in this period._")
        lines.append("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
        lines.append("_XTrackerBot Research_")
        return "\n".join(lines)

    lines.append(f"*{len(findings)} findings — top results below:*")
    lines.append("")

    # Group by primary category
    from collections import defaultdict
    grouped: dict[str, list[dict]] = defaultdict(list)
    seen_ids = set()
    for a in sorted(findings, key=lambda x: -x["score"]):
        if a["tweet_id"] in seen_ids:
            continue
        seen_ids.add(a["tweet_id"])
        cats = a.get("categories", ["general"])
        primary = next(
            (c for c, _, _ in CATEGORY_DISPLAY if c in cats and c != "presales"),
            "general"
        )
        if "presales" in cats and primary == "general":
            primary = "new_projects"
        grouped[primary].append(a)

    emitted_labels = set()
    for cat_key, cat_emoji, cat_label in CATEGORY_DISPLAY:
        if cat_label in emitted_labels:
            continue
        items = grouped.get(cat_key, [])
        if not items:
            continue
        emitted_labels.add(cat_label)
        items = items[:4]
        lines.append(f"{cat_emoji} *{cat_label}*")
        lines.append("──────────────────")
        for a in items:
            username  = a.get("username", "unknown")
            tweet_url = a.get("tweet_url", "")
            summary   = _safe(a.get("tweet_text", "")[:140].strip())
            if len(a.get("tweet_text", "")) > 140:
                summary += "…"
            chains = a.get("chains", [])
            chain_str = f" · {', '.join(c.upper() for c in chains[:2])}" if chains else ""
            lines.append(f"• *@{username}*{chain_str} · [Tweet]({tweet_url})")
            lines.append(f"  _{summary}_")
            lines.append("")
        lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"_XTrackerBot Research · {network}_")
    return "\n".join(lines)


def _split_message(text: str, limit: int) -> list[str]:
    parts = []
    while len(text) > limit:
        split_at = text.rfind("\n\n", 0, limit)
        if split_at == -1:
            split_at = limit
        parts.append(text[:split_at])
        text = text[split_at:].lstrip()
    if text:
        parts.append(text)
    return parts
