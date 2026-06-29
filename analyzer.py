"""High-signal crypto alpha curation engine."""
import logging
import re
from datetime import datetime, timezone
from urllib.parse import urlparse

import config

log = logging.getLogger(__name__)

# ── Sentiment word lists ───────────────────────────────────────────────────────

_BULLISH_WORDS = [
    "bullish", "ape in", "aped", "accumulate", "loading", "loading bags",
    "gem", "alpha", "early", "undervalued", "breakout", "breaking out",
    "support held", "buy the dip", "dca", "diamond hands", "hodl",
    "moon", "moonshot", "launching", "going parabolic", "massive potential",
    "strong buy", "just bought", "added to bag", "great entry",
    "oversold", "reversal", "uptrend", "higher high", "higher low",
]

_BEARISH_WORDS = [
    "bearish", "dump", "dumping", "rug", "rugpull", "exit", "selling",
    "sell signal", "short", "overvalued", "dead", "dead project", "scam",
    "avoid", "red flag", "warning", "stay away", "rekt", "exit liquidity",
    "paper hands", "crashed", "collapse", "bear market", "bleeding",
    "downtrend", "lower low", "lower high", "distribution",
]

# ── Signal word lists ──────────────────────────────────────────────────────────

_HYPE_WORDS = [
    "100x", "1000x", "to the moon", "going to moon", "easy money",
    "guaranteed profit", "get rich", "next pepe", "next doge",
    "massive pump", "buy now or regret", "don't miss out", "send it",
    "wen lambo", "ngmi", "this will 100x",
]

_SCAM_SIGNALS = [
    "send eth", "send sol", "send bnb", "connect your wallet",
    "verify your wallet", "wallet verification", "dm me for whitelist",
    "click the link in bio", "pay to whitelist", "double your eth",
    "guaranteed 100x", "100% guaranteed", "limited time offer",
    "exclusive access dm", "send to receive",
]

_COPY_PASTE_SIGNALS = [
    "no team wallet", "liquidity burned", "contract renounced",
    "anti-whale", "safe contract", "stealth launch",
    "community token with no utility",
]

_UTILITY_SIGNALS = [
    "protocol", "infrastructure", "testnet", "mainnet", "smart contract",
    "liquidity", "staking", "bridge", "dex", "deployed", "building",
    "audit", "github", "whitepaper", "roadmap", "onchain", "on-chain",
    "zk", "rollup", "layer 2", "l2", "open source",
    "launching", "launched", "minting", "presale", "whitelist",
    "airdrop", "free mint", "fair launch", "nft drop", "mint live",
    "token launch", "new protocol", "new dex", "gamefi", "p2e",
]

# A tweet must have at least one of these — proves there's a real project event
_PROJECT_SPECIFIC_SIGNALS = [
    # Contract / deployment
    "0x", "contract", "deployed", "smart contract", "ca:", "contract address",
    # Mints
    "mint", "minting", "free mint", "freemint", "mint live", "mint link",
    "minting now", "mint open", "nft drop", "collection launch",
    # Airdrops
    "airdrop", "airdrop claim", "snapshot", "retroactive",
    # Presales / fundraising
    "presale", "ido", "ico", "launchpad", "seed round", "whitelist",
    "public sale", "private sale",
    # Game launches
    "beta launch", "game launch", "p2e launch", "gamefi launch", "beta access",
    # Launch language
    "just launched", "now live", "live now", "going live",
    "mainnet live", "mainnet launch", "testnet launch", "testnet live",
    "stealth launch", "fair launch",
    # Has a URL — most reliable signal
    "http",
]

_CREDIBILITY_SIGNALS = [
    "backed by", "funded by", "raised", "team from", "ex-",
    "founded by", "incubated by", "grant from", "partnered with",
    "seed round", "angel round", "vc backed",
]

_URL_RE = re.compile(r'https?://\S+')
_URL_TRAILING_PUNCT = ".,;:!?)]}>\"'"
_X_DOMAINS = {"twitter.com", "www.twitter.com", "x.com", "www.x.com"}
_OPENSEA_DOMAINS = {"opensea.io", "www.opensea.io"}
_MINT_HINTS = (
    "mint", "drop", "launchpad", "claim", "collect", "allowlist", "premint",
    "manifold", "magiceden", "highlight", "zora", "fair.xyz", "nfts2.me",
    "scatter.art", "foundation.app", "opensea.io",
)


# ── Curation scoring ───────────────────────────────────────────────────────────


# Minimum crypto relevance — at least one term must appear
_CRYPTO_TERMS = [
    "nft", "token", "crypto", "blockchain", "mint", "eth", "sol", "btc",
    "defi", "web3", "wallet", "airdrop", "presale", "launchpad", "contract",
    "on-chain", "onchain", "layer", "chain", "dao", "dex", "amm", "0x",
    "whitelist", "wl", "allowlist", "floor", "opensea", "magic eden",
    "deployed", "mainnet", "testnet", "staking", "liquidity", "protocol",
    "zk", "rollup", "l2", "p2e", "gamefi", "pow", "mining", "gpu",
    "$eth", "$sol", "$btc", "$bnb", "$ape", "$mon",
]

def curate_score(
    tweet, text: str, priority_chains: list[str] = None
) -> tuple[int, str | None]:
    """
    Returns (score, reject_reason).
    reject_reason not None → hard-rejected.
    score >= config.MIN_ALPHA_SCORE → send alert.

    Scoring philosophy:
    - Small new accounts posting about real projects = best signal
    - 100–5K followers = sweet spot
    - New account (<90 days) = green flag for new project
    - Best combo: <60 days old + <3K followers + contract/mint link = max score
    - Priority chains score higher; unknown new chains are also valid
    - Influencers (>50K) and low-engagement large accounts hard-rejected
    """
    text_lower = text.lower()
    followers  = getattr(tweet.user, "followers_count", 0) or 0
    likes      = getattr(tweet, "favorite_count", 0) or 0
    retweets   = getattr(tweet, "retweet_count", 0) or 0
    age_days   = account_age_days(tweet)

    # ── Hard rejects ──────────────────────────────────────────────────────────
    if len(text.strip()) < 30:
        return 0, "too short"
    # Hard reject: no crypto relevance at all
    if not any(t in text_lower for t in _CRYPTO_TERMS):
        return 0, "no crypto relevance"


    if followers > 50_000:
        return 0, "account too large (>50K followers)"

    # Large account with low engagement = KOL/aggregator noise
    if followers > 10_000:
        engagement = (likes + retweets) / max(followers, 1)
        if engagement < 0.005:
            return 0, "large account, low engagement (<0.5%)"

    scam_hits = sum(1 for s in _SCAM_SIGNALS if s in text_lower)
    if scam_hits >= 2:
        return 0, "scam signals"

    hype_hits = sum(1 for h in _HYPE_WORDS if h in text_lower)
    if hype_hits >= 3 and len(text) < 120:
        return 0, "hype-only, no substance"

    # Must reference a real project event
    if not any(s in text_lower for s in _PROJECT_SPECIFIC_SIGNALS):
        return 0, "no specific project/contract/mint/drop mentioned"

    # ── Positive scoring ──────────────────────────────────────────────────────
    score = 0

    # Account size — 100–5K is the discovery sweet spot
    if 100 <= followers <= 5_000:
        score += 3
    elif followers < 100 and age_days < 90:
        score += 2   # tiny + fresh = possible brand new project account
    elif followers <= 10_000:
        score += 1
    # 10K–50K: no bonus (known accounts, not early alpha)

    # Account age — new accounts are a green flag for new projects
    if 0 < age_days < 60:
        score += 2
    elif age_days < 90:
        score += 1

    # Project substance
    util_hits = sum(1 for s in _UTILITY_SIGNALS if s in text_lower)
    if util_hits >= 3:
        score += 2
    elif util_hits >= 1:
        score += 1

    # Has URL = real project link
    if "http" in text_lower:
        score += 1

    # Credibility (VC-backed, raised, audited, etc.)
    if any(s in text_lower for s in _CREDIBILITY_SIGNALS):
        score += 1

    # Tweet length as proxy for substance
    if len(text) > 220:
        score += 1

    # Chain bonus
    detected_chains = detect_chains(text)
    if detected_chains:
        pc_lower = [c.lower() for c in (priority_chains or [])]
        if pc_lower and any(c in pc_lower for c in detected_chains):
            score += 2   # priority chain
        else:
            score += 1   # unknown/new chain — new L2 is itself alpha

    # ── Best signal combo ─────────────────────────────────────────────────────
    has_contract_or_link = (
        "0x" in text or
        "http" in text_lower or
        any(s in text_lower for s in ["ca:", "contract address", "mint link", "mint here"])
    )
    if age_days > 0 and age_days < 60 and followers < 3_000 and has_contract_or_link:
        score += 3

    # ── Negatives ─────────────────────────────────────────────────────────────
    score -= min(hype_hits, 2)
    score -= scam_hits * 2
    copy_hits = sum(1 for c in _COPY_PASTE_SIGNALS if c in text_lower)
    if copy_hits >= 2:
        score -= 1

    return max(score, 0), None


# ── NFT free mint helpers ──────────────────────────────────────────────────────

def has_free_mint(text: str) -> bool:
    text_lower = text.lower()
    return any(s in text_lower for s in config.FREE_MINT_SIGNALS)


def extract_urls(text: str) -> list[str]:
    urls: list[str] = []
    seen = set()
    for match in _URL_RE.findall(text):
        url = match.rstrip(_URL_TRAILING_PUNCT)
        if url and url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


def extract_nft_links(text: str) -> dict[str, list[str]]:
    links = {"mint": [], "opensea": [], "twitter": []}

    for url in extract_urls(text):
        parsed = urlparse(url)
        domain = parsed.netloc.lower()
        url_lower = url.lower()

        if domain in _X_DOMAINS:
            links["twitter"].append(url)
            continue

        if domain in _OPENSEA_DOMAINS:
            links["opensea"].append(url)
            if "assets/" in url_lower or "collection/" in url_lower:
                links["mint"].append(url)
            continue

        if any(hint in url_lower for hint in _MINT_HINTS):
            links["mint"].append(url)

    return links


# ── Account age ────────────────────────────────────────────────────────────────

def account_age_days(tweet) -> int:
    try:
        created = tweet.user.created_at
        if isinstance(created, str):
            created = datetime.strptime(created, "%a %b %d %H:%M:%S %z %Y")
        return (datetime.now(timezone.utc) - created).days
    except Exception:
        return 0


# ── Risk flags ─────────────────────────────────────────────────────────────────

def detect_risks(tweet) -> list[str]:
    flags = []
    text_lower = (tweet.text or "").lower()
    followers  = getattr(tweet.user, "followers_count", 0) or 0
    age        = account_age_days(tweet)

    if age < 7:
        flags.append("🆕 Brand new account — could be new project")
    elif age < 30:
        flags.append("🆕 New account (<30 days)")

    if followers < 50:
        flags.append("⚠️ Very low followers")

    for kw in config.SCAM_KEYWORDS:
        if kw.lower() in text_lower:
            flags.append(f"🚨 Scam pattern detected")
            break

    for kw in config.RUGPULL_KEYWORDS:
        if kw.lower() in text_lower:
            flags.append(f"⚠️ Rug-pull signal")
            break

    for kw in config.FAKE_URGENCY_KEYWORDS:
        if kw.lower() in text_lower:
            flags.append("⚠️ Fake urgency language")
            break

    if re.search(r"guaranteed\s+(return|profit|gains?|100x)", text_lower):
        flags.append("🚨 Guaranteed returns claim")

    return flags


# ── Category & chain detection ─────────────────────────────────────────────────

def detect_categories(text: str, matched_keywords: list[str]) -> list[str]:
    found = set()
    text_lower = text.lower()
    kw_lower = [k.lower() for k in matched_keywords]
    for cat, kws in config.CATEGORY_KEYWORDS.items():
        for kw in kws:
            if kw.lower() in text_lower or kw.lower() in kw_lower:
                found.add(cat)
                break
    return sorted(found) if found else ["general"]


def detect_chains(text: str) -> list[str]:
    found = set()
    for chain, patterns in config.CHAIN_PATTERNS.items():
        for pat in patterns:
            if re.search(pat, text, re.IGNORECASE):
                found.add(chain)
                break
    return sorted(found)


# ── Blacklist & keyword matching ───────────────────────────────────────────────

def is_blacklisted(text: str, blacklist: list[str]) -> bool:
    text_lower = text.lower()
    return any(kw in text_lower for kw in blacklist)


def find_matched_keywords(text: str, custom_keywords: list[str] = None) -> list[str]:
    text_lower = text.lower()
    matched = []
    for cat_kws in config.CATEGORY_KEYWORDS.values():
        for kw in cat_kws:
            if kw.lower() in text_lower and kw not in matched:
                matched.append(kw)
    for q in config.COMBINED_QUERIES:
        if q.lower() in text_lower and q not in matched:
            matched.append(q)
    for kw in (custom_keywords or []):
        if kw.lower() in text_lower and kw not in matched:
            matched.append(kw)
    return matched


# ── Sentiment scoring ─────────────────────────────────────────────────────────

def sentiment_score(text: str) -> tuple[str, str]:
    """
    Returns (label, emoji) for the text's sentiment.
    Score: bullish_hits - bearish_hits, clamped to [-3, +3].
    """
    text_lower = text.lower()
    bull = sum(1 for w in _BULLISH_WORDS if w in text_lower)
    bear = sum(1 for w in _BEARISH_WORDS if w in text_lower)
    net  = min(bull, 3) - min(bear, 3)

    if net >= 2:
        return "Strong Bullish", "🐂🐂"
    elif net == 1:
        return "Bullish", "🐂"
    elif net == 0:
        return "Neutral", "😐"
    elif net == -1:
        return "Bearish", "🐻"
    else:
        return "Strong Bearish", "🐻🐻"


# ── Verdict / reasoning ───────────────────────────────────────────────────────

_GOOD_SIGNALS_VERDICT = [
    ("mainnet",         "live on mainnet"),
    ("testnet",         "testnet live"),
    ("deployed",        "contract deployed"),
    ("audit",           "audited"),
    ("backed by",       "VC/team backed"),
    ("funded",          "funded project"),
    ("raised",          "funding secured"),
    ("seed round",      "seed round"),
    ("github",          "open source / GitHub"),
    ("whitepaper",      "whitepaper published"),
    ("roadmap",         "roadmap shared"),
    ("airdrop",         "airdrop opportunity"),
    ("free mint",       "free mint live"),
    ("presale",         "presale active"),
    ("whitelist",       "whitelist open"),
    ("mint live",       "mint is live"),
    ("beta access",     "early beta access"),
    ("points system",   "points/rewards system"),
    ("staking",         "staking available"),
    ("liquidity",       "liquidity present"),
    ("bridge",          "cross-chain bridge"),
]

_BAD_SIGNALS_VERDICT = [
    ("send eth",            "asking users to send ETH (scam pattern)"),
    ("send sol",            "asking users to send SOL (scam pattern)"),
    ("connect your wallet", "wallet connect prompt (phishing risk)"),
    ("verify your wallet",  "wallet verify prompt (phishing risk)"),
    ("guaranteed profit",   "guaranteed profit claim"),
    ("guaranteed 100x",     "guaranteed 100x claim"),
    ("dm me for",           "DM-only promotion"),
    ("pay to whitelist",    "paid whitelist (red flag)"),
    ("contract renounced",  "renounced contract (may be abandoned)"),
    ("no team wallet",      "no team wallet claim (copy-paste launch)"),
    ("liquidity burned",    "burned liquidity (often fake)"),
]


def generate_verdict(
    text: str,
    categories: list[str],
    risk_flags: list[str],
    score: int,
    chains: list[str],
) -> tuple[str, str]:
    """
    Returns (good_reasons_str, bad_reasons_str).
    Both may be empty strings if nothing notable found.
    """
    text_lower = text.lower()

    good = []
    for signal, label in _GOOD_SIGNALS_VERDICT:
        if signal in text_lower:
            good.append(label)

    if chains:
        good.append(f"chain identified: {'/'.join(c.upper() for c in chains[:2])}")

    # Category as a positive signal
    cat_labels = {
        "gaming": "GameFi project", "nfts": "NFT project",
        "airdrops": "airdrop", "new_projects": "new web3 project",
        "presales": "presale/IDO", "alpha": "alpha signal",
    }
    for cat in categories:
        if cat in cat_labels and cat != "general":
            good.append(cat_labels[cat])
            break

    bad = []
    for signal, label in _BAD_SIGNALS_VERDICT:
        if signal in text_lower:
            bad.append(label)
    # Add risk flags (stripped of emoji)
    for flag in risk_flags:
        stripped = re.sub(r'^[⚠️🚨 ]+', '', flag).strip()
        if stripped and stripped not in bad:
            bad.append(stripped)

    good_str = ", ".join(dict.fromkeys(good))    # dedup, preserve order
    bad_str  = ", ".join(dict.fromkeys(bad))
    return good_str, bad_str


# ── Legacy score (kept for DB compatibility) ───────────────────────────────────

def score_tweet(tweet, matched_keywords: list[str]) -> int:
    """Thin wrapper — returns curation score (0-8) for DB storage."""
    score, _ = curate_score(tweet, tweet.text or "")
    return score
