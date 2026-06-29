import os
from dotenv import load_dotenv

load_dotenv()

# ── Telegram ──────────────────────────────────────────────────────────────────
BOT_TOKEN       = os.getenv("TELEGRAM_BOT_TOKEN")
OWNER_ID        = int(os.getenv("TELEGRAM_OWNER_ID", "0"))
CHANNEL_ID      = int(os.getenv("TELEGRAM_CHANNEL_ID", "0"))

# ── Twitter ───────────────────────────────────────────────────────────────────
TW_USERNAME     = os.getenv("TWITTER_USERNAME")
TW_PASSWORD     = os.getenv("TWITTER_PASSWORD")
TW_EMAIL        = os.getenv("TWITTER_EMAIL")
TW_AUTH_TOKEN   = os.getenv("TWITTER_AUTH_TOKEN", "")
TW_CT0          = os.getenv("TWITTER_CT0", "")
COOKIES_FILE    = "twitter_cookies.json"
TW_PROXY_URL    = os.getenv("TWITTER_PROXY_URL", "")

# ── Scraper timing ────────────────────────────────────────────────────────────
KEYWORD_INTERVAL_SEC    = 1800  # keyword search every 30 minutes
ACCOUNT_INTERVAL_SEC    = 3600  # account + home timeline scrape every 1 hour
RESULTS_PER_QUERY       = 20    # tweets fetched per search call
MIN_ALPHA_SCORE         = 3     # minimum curation score (0-8 scale) to send alert
MAX_TWEET_AGE_DAYS      = 14    # skip tweets older than this

# ── Daily report ──────────────────────────────────────────────────────────────
REPORT_HOUR   = 10   # 10 AM
REPORT_MINUTE = 0
TIMEZONE      = "America/Toronto"

# ── Chains ────────────────────────────────────────────────────────────────────
CHAIN_PATTERNS = {
    "eth":       [r"\bETH\b", r"\bEthereum\b", r"\bERC-?20\b", r"\bERC-?721\b"],
    "base":      [r"\bBase\b", r"\bBasechain\b", r"\bon Base\b"],
    "abstract":  [r"\bAbstract\b", r"\bABS chain\b"],
    "tempo":     [r"\bTempo\b", r"\bTempo chain\b", r"\btempochain\b"],
    "ink":       [r"\bInk chain\b", r"\bon Ink\b", r"\bKraken L2\b"],
    "tao":       [r"\bTAO\b", r"\bBittensor\b", r"\$TAO\b"],
    "apechain":  [r"\bApeChain\b", r"\bAPE chain\b", r"\bApeCoin\b"],
    "bnb":       [r"\bBNB\b", r"\bBSC\b", r"\bBinance Smart Chain\b"],
    "solana":    [r"\bSOL\b", r"\bSolana\b", r"\bSPL token\b"],
    "arbitrum":  [r"\bARB\b", r"\bArbitrum\b", r"\bon Arb\b"],
    "sui":       [r"\bSUI\b", r"\bon Sui\b"],
    "aptos":     [r"\bAPT\b", r"\bAptos\b"],
    "sei":       [r"\bSEI\b", r"\bon Sei\b"],
    "fantom":    [r"\bFTM\b", r"\bFantom\b"],
    "blast":     [r"\bBlast\b", r"\bon Blast\b"],
    "linea":     [r"\bLinea\b", r"\bon Linea\b"],
    "berachain": [r"\bBera\b", r"\bBerachain\b", r"\bBGT\b"],
    "zora":      [r"\bZora\b", r"\bon Zora\b"],
    "hyperliquid": [r"\bHyperliquid\b", r"\$HYPE\b"],
    "monad":      [r"\bMonad\b", r"\$MON\b", r"\bon Monad\b"],
    "megaeth":    [r"\bMegaETH\b", r"\bMega ETH\b"],
}

# ── Keywords by category ──────────────────────────────────────────────────────
CATEGORY_KEYWORDS = {
    "nfts": [
        "free mint", "freemint", "mint for free", "0 eth mint",
        "nft drop", "mint live", "whitelist nft", "wl spots",
        "nft alpha", "nft reveal", "minting now", "blue chip nft",
        "floor price", "sweep floor",
        "stealth mint", "stealthmint", "stealth drop", "stealth launch nft",
        "allowlist open", "al open", "wl open",
        "whitelist application", "apply for wl", "wl applications",
        "first nft on", "first collection on",
    ],
    "presales": [
        # Web3 fundraising / sales only
        "token presale", "presale crypto", "ido launch", "ieo launch",
        "private sale crypto", "public sale crypto", "launchpad listing",
        "seed round crypto", "early access token", "presale live",
        "presale open", "whitelist presale", "presale allocation",
        "ico launch", "crypto launchpad",
    ],
    "agents": [
        # AI / autonomous agents on-chain
        "ai agent crypto", "agent token", "autonomous agent",
        "on-chain agent", "agent launchpad", "ai agent nft",
        "agent airdrop", "ai agent launch", "crypto agent",
        "virtuals protocol", "ai16z", "eliza agent",
        "based agent", "agent presale", "agent token launch",
    ],
    "launches": [
        "launching on base", "now live on base", "just launched on base",
        "launching on sol", "launching on solana", "now live on sol",
        "first memecoin on", "new memecoin launching",
        "fair launch", "stealth launch",
        "launching on monad", "launching on abstract", "launching on ethereum",
    ],
    "infrastructure": [
        "first dex on", "first launchpad on", "first inscription on",
        "new dex launch", "dex launching", "launchpad launch",
        "first protocol on", "deployed on arc", "building on arc",
        "first bridge on", "first amm on",
    ],
    "mining": [
        "cuda miner", "gpu mining crypto", "proof of work agent",
        "sha256 mining", "on-chain work", "verifiable compute",
        "pow token", "mining launch", "proof of work token",
        "on chain work", "pow agent",
    ],
}

# Combined cross-category queries (searched as-is)
COMBINED_QUERIES = [
    "free mint nft",
    "freemint tonight",
    "alpha leak crypto",
    "airdrop holders",
    "token presale live",
    "early access nft",
    "airdrop snapshot",
    "claim now airdrop",
    "whitelist open",
    "agent token launch",
    "ai agent airdrop",
    "virtuals agent mint",
    "stealth mint tonight",
    "stealth drop nft",
    "allowlist open nft",
    "first nft on",
    "launching on base",
    "launching on solana",
    "first dex on",
    "first memecoin on",
    "fair launch crypto",
    "gpu mining crypto",
    "proof of work token",
]

# ── Network → search term variants (used to broaden research queries) ─────────
NETWORK_SEARCH_TERMS: dict[str, list[str]] = {
    "solana":    ["solana", "$SOL", "on solana", "sol ecosystem"],
    "ethereum":  ["ethereum", "$ETH", "on ethereum", "evm"],
    "base":      ["base", "basechain", "on base", "base network"],
    "arbitrum":  ["arbitrum", "$ARB", "on arbitrum"],
    "bnb":       ["bnb", "bsc", "binance smart chain", "bnb chain"],
    "sui":       ["sui", "$SUI", "on sui"],
    "aptos":     ["aptos", "$APT", "on aptos"],
    "berachain": ["berachain", "bera", "$BGT", "on bera"],
    "abstract":  ["abstract", "abs chain"],
    "blast":     ["blast", "on blast"],
    "linea":     ["linea", "on linea"],
    "zora":      ["zora", "on zora"],
    "sei":       ["sei", "$SEI", "on sei"],
    "ink":       ["ink chain", "on ink", "kraken l2"],
    "tao":       ["bittensor", "$TAO", "tao network"],
    "apechain":  ["apechain", "ape chain", "$APE"],
    "tempo":     ["tempochain", "tempo chain", "tempo network", "@tempowhel"],
    "abstract":  ["abstract chain", "abs chain", "on abstract"],
    "fantom":    ["fantom", "$FTM", "on fantom"],
    "hyperliquid": ["hyperliquid", "$HYPE", "on hyperliquid"],
    "monad":      ["monad", "$MON", "on monad", "monad testnet"],
    "megaeth":    ["megaeth", "mega eth", "on megaeth"],
}

# ── Free mint detection ───────────────────────────────────────────────────────
FREE_MINT_SIGNALS = [
    "free mint", "freemint", "mint for free", "0 eth mint", "0eth mint",
    "free nft", "claim free", "free drop", "complimentary mint",
]

# ── Risk / scam detection keywords ───────────────────────────────────────────
SCAM_KEYWORDS = [
    "send eth", "send sol", "send bnb", "connect your wallet",
    "guaranteed profit", "guaranteed 100x", "100% guaranteed", "no risk",
    "double your", "send crypto", "dm me for", "click the link in bio",
    "limited time offer", "exclusive access dm", "pay to whitelist",
    "send to receive", "verify your wallet", "wallet verification",
]

RUGPULL_KEYWORDS = [
    "max buy", "dev wallet", "honeypot", "contract renounced (trust me)",
    "locked liquidity (trust me)",
]

FAKE_URGENCY_KEYWORDS = [
    "only 1 hour left", "last chance", "ending soon", "hurry up",
    "limited spots", "almost full",
]
