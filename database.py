"""SQLite storage: seen tweets, daily log, accounts, blacklist, extra sources."""
import sqlite3
import json
import logging
from datetime import datetime, date
from pathlib import Path

DB_PATH = "xtrackerbot.db"
log = logging.getLogger(__name__)


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    conn = get_conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS seen_tweets (
            tweet_id         TEXT PRIMARY KEY,
            username         TEXT,
            display_name     TEXT,
            tweet_text       TEXT,
            score            INTEGER,
            categories       TEXT,  -- JSON list
            chains           TEXT,  -- JSON list
            risk_flags       TEXT,  -- JSON list
            followers        INTEGER,
            account_age_days INTEGER,
            likes            INTEGER,
            retweets         INTEGER,
            tweet_url        TEXT,
            alerted_at       TEXT,
            report_date      TEXT,  -- YYYY-MM-DD for daily dedup
            research_task_id INTEGER DEFAULT NULL
        );

        CREATE TABLE IF NOT EXISTS monitored_accounts (
            screen_name TEXT PRIMARY KEY,
            added_at    TEXT DEFAULT (date('now'))
        );

        CREATE TABLE IF NOT EXISTS blacklisted_keywords (
            keyword  TEXT PRIMARY KEY,
            added_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS extra_sources (
            url       TEXT PRIMARY KEY,
            label     TEXT,
            added_at  TEXT DEFAULT (date('now'))
        );

        CREATE TABLE IF NOT EXISTS follow_tracker_accounts (
            screen_name  TEXT PRIMARY KEY,
            added_at     TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS tracked_follows (
            tracker_sn   TEXT NOT NULL,   -- the account we're watching
            followed_id  TEXT NOT NULL,   -- Twitter ID of who they follow
            followed_sn  TEXT NOT NULL,
            PRIMARY KEY (tracker_sn, followed_id)
        );

        CREATE TABLE IF NOT EXISTS custom_keywords (
            keyword   TEXT PRIMARY KEY,
            added_at  TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS priority_chains (
            chain    TEXT PRIMARY KEY,
            added_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS research_tasks (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            network         TEXT NOT NULL,
            categories      TEXT NOT NULL,  -- JSON list of category keys
            duration_hours  INTEGER,        -- NULL = run until cancelled
            started_at      TEXT NOT NULL,
            last_run_at     TEXT,
            current_cat_idx INTEGER DEFAULT 0,
            status          TEXT DEFAULT 'active',  -- active / done / cancelled
            findings_count  INTEGER DEFAULT 0
        );
    """)
    # Migrate: add research_task_id column if missing (for existing DBs)
    try:
        conn.execute("ALTER TABLE seen_tweets ADD COLUMN research_task_id INTEGER DEFAULT NULL")
        conn.commit()
    except Exception:
        pass  # column already exists
    conn.commit()
    # Seed default priority chains
    _DEFAULT_CHAINS = [
        "Solana", "Base", "Ethereum", "Arbitrum", "TON",
        "Sui", "Aptos", "Blast", "Tempo", "Abstract", "TAO",
    ]
    with get_conn() as c:
        for chain in _DEFAULT_CHAINS:
            c.execute("INSERT OR IGNORE INTO priority_chains (chain) VALUES (?)", (chain,))
        c.commit()
    conn.close()
    log.info("Database initialised at %s", DB_PATH)


# ── Tweet dedup ────────────────────────────────────────────────────────────────

def is_tweet_seen(tweet_id: str) -> bool:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM seen_tweets WHERE tweet_id=?", (tweet_id,)
        ).fetchone()
        return row is not None


def save_tweet(
    tweet_id: str,
    username: str,
    display_name: str,
    tweet_text: str,
    score: int,
    categories: list,
    chains: list,
    risk_flags: list,
    followers: int,
    account_age_days: int,
    likes: int,
    retweets: int,
    tweet_url: str,
    research_task_id: int | None = None,
):
    today = date.today().isoformat()
    now   = datetime.utcnow().isoformat()
    with get_conn() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO seen_tweets
               (tweet_id, username, display_name, tweet_text, score,
                categories, chains, risk_flags, followers, account_age_days,
                likes, retweets, tweet_url, alerted_at, report_date, research_task_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                tweet_id, username, display_name, tweet_text, score,
                json.dumps(categories), json.dumps(chains), json.dumps(risk_flags),
                followers, account_age_days, likes, retweets, tweet_url, now, today,
                research_task_id,
            ),
        )
        conn.commit()


def prune_old_tweets(keep_days: int = 30) -> int:
    """Delete seen_tweets older than keep_days. Returns number of rows deleted."""
    conn = get_conn()
    cur = conn.execute(
        "DELETE FROM seen_tweets WHERE alerted_at < datetime('now', ?)",
        (f"-{keep_days} days",),
    )
    deleted = cur.rowcount
    conn.commit()
    conn.execute("VACUUM")   # must run outside a transaction
    conn.close()
    return deleted


def get_todays_alerts() -> list[dict]:
    today = date.today().isoformat()
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM seen_tweets WHERE report_date=? ORDER BY score DESC",
            (today,),
        ).fetchall()
    result = []
    for row in rows:
        d = dict(row)
        d["categories"] = json.loads(d["categories"])
        d["chains"]     = json.loads(d["chains"])
        d["risk_flags"] = json.loads(d["risk_flags"])
        result.append(d)
    return result


# ── Monitored accounts ─────────────────────────────────────────────────────────

def add_account(screen_name: str):
    screen_name = screen_name.lstrip("@").lower()
    with get_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO monitored_accounts (screen_name) VALUES (?)",
            (screen_name,),
        )
        conn.commit()


def remove_account(screen_name: str):
    screen_name = screen_name.lstrip("@").lower()
    with get_conn() as conn:
        conn.execute("DELETE FROM monitored_accounts WHERE screen_name=?", (screen_name,))
        conn.commit()


def get_accounts() -> list[str]:
    with get_conn() as conn:
        rows = conn.execute("SELECT screen_name FROM monitored_accounts").fetchall()
    return [r["screen_name"] for r in rows]


# ── Blacklist ──────────────────────────────────────────────────────────────────

def add_blacklist(keyword: str):
    with get_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO blacklisted_keywords (keyword) VALUES (?)",
            (keyword.lower(),),
        )
        conn.commit()


def remove_blacklist(keyword: str):
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM blacklisted_keywords WHERE keyword=?", (keyword.lower(),)
        )
        conn.commit()


def get_blacklist() -> list[str]:
    with get_conn() as conn:
        rows = conn.execute("SELECT keyword FROM blacklisted_keywords").fetchall()
    return [r["keyword"] for r in rows]


# ── Extra sources ──────────────────────────────────────────────────────────────

def add_source(url: str, label: str = ""):
    with get_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO extra_sources (url, label) VALUES (?,?)",
            (url, label),
        )
        conn.commit()


def get_sources() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT url, label FROM extra_sources").fetchall()
    return [dict(r) for r in rows]


# ── Research tasks ─────────────────────────────────────────────────────────────

def add_research_task(network: str, categories: list[str], duration_hours: int | None) -> int:
    now = datetime.utcnow().isoformat()
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO research_tasks (network, categories, duration_hours, started_at)
               VALUES (?,?,?,?)""",
            (network, json.dumps(categories), duration_hours, now),
        )
        conn.commit()
        return cur.lastrowid


def get_active_research_tasks() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM research_tasks WHERE status='active' ORDER BY id"
        ).fetchall()
    result = []
    for row in rows:
        d = dict(row)
        d["categories"] = json.loads(d["categories"])
        result.append(d)
    return result


def get_all_research_tasks() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM research_tasks ORDER BY id DESC LIMIT 20"
        ).fetchall()
    result = []
    for row in rows:
        d = dict(row)
        d["categories"] = json.loads(d["categories"])
        result.append(d)
    return result


def advance_research_task(task_id: int, findings_added: int = 0):
    """Advance to the next category index and update last_run_at."""
    now = datetime.utcnow().isoformat()
    with get_conn() as conn:
        conn.execute(
            """UPDATE research_tasks
               SET current_cat_idx = current_cat_idx + 1,
                   last_run_at = ?,
                   findings_count = findings_count + ?
               WHERE id=?""",
            (now, findings_added, task_id),
        )
        conn.commit()


def finish_research_task(task_id: int):
    with get_conn() as conn:
        conn.execute(
            "UPDATE research_tasks SET status='done' WHERE id=?", (task_id,)
        )
        conn.commit()


def cancel_research_task(task_id: int):
    with get_conn() as conn:
        conn.execute(
            "UPDATE research_tasks SET status='cancelled' WHERE id=?", (task_id,)
        )
        conn.commit()


# ── Custom keywords ────────────────────────────────────────────────────────────

def add_custom_keyword(keyword: str) -> bool:
    """Add a custom search keyword. Returns False if already exists."""
    keyword = keyword.lower().strip()
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT 1 FROM custom_keywords WHERE keyword=?", (keyword,)
        ).fetchone()
        if existing:
            return False
        conn.execute("INSERT INTO custom_keywords (keyword) VALUES (?)", (keyword,))
        conn.commit()
    return True


def remove_custom_keyword(keyword: str) -> bool:
    """Remove a custom keyword. Returns False if it didn't exist."""
    keyword = keyword.lower().strip()
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM custom_keywords WHERE keyword=?", (keyword,))
        conn.commit()
        return cur.rowcount > 0


def get_custom_keywords() -> list[str]:
    with get_conn() as conn:
        rows = conn.execute("SELECT keyword FROM custom_keywords ORDER BY keyword").fetchall()
    return [r["keyword"] for r in rows]


# ── Priority chains ─────────────────────────────────────────────────────────────

def get_priority_chains() -> list[str]:
    with get_conn() as conn:
        rows = conn.execute("SELECT chain FROM priority_chains ORDER BY chain").fetchall()
    return [r["chain"] for r in rows]


def add_priority_chain(chain: str) -> bool:
    """Returns False if already exists."""
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT 1 FROM priority_chains WHERE chain=?", (chain,)
        ).fetchone()
        if existing:
            return False
        conn.execute("INSERT INTO priority_chains (chain) VALUES (?)", (chain,))
        conn.commit()
    return True


def remove_priority_chain(chain: str) -> bool:
    """Returns False if not found."""
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM priority_chains WHERE chain=?", (chain,))
        conn.commit()
        return cur.rowcount > 0


# ── Follow tracker ─────────────────────────────────────────────────────────────

def add_follow_tracker(screen_name: str) -> bool:
    """Add account to follow tracker. Returns False if already at 10-account limit."""
    screen_name = screen_name.lstrip("@").lower()
    with get_conn() as conn:
        count = conn.execute("SELECT COUNT(*) FROM follow_tracker_accounts").fetchone()[0]
        if count >= 10:
            return False
        conn.execute(
            "INSERT OR IGNORE INTO follow_tracker_accounts (screen_name) VALUES (?)",
            (screen_name,),
        )
        conn.commit()
    return True


def remove_follow_tracker(screen_name: str):
    screen_name = screen_name.lstrip("@").lower()
    with get_conn() as conn:
        conn.execute("DELETE FROM follow_tracker_accounts WHERE screen_name=?", (screen_name,))
        conn.execute("DELETE FROM tracked_follows WHERE tracker_sn=?", (screen_name,))
        conn.commit()


def get_follow_trackers() -> list[str]:
    with get_conn() as conn:
        rows = conn.execute("SELECT screen_name FROM follow_tracker_accounts").fetchall()
    return [r["screen_name"] for r in rows]


def get_known_follows(tracker_sn: str) -> set[str]:
    """Return set of followed Twitter IDs for this tracker account."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT followed_id FROM tracked_follows WHERE tracker_sn=?",
            (tracker_sn.lower(),),
        ).fetchall()
    return {r["followed_id"] for r in rows}


def save_follows(tracker_sn: str, follows: list[tuple[str, str]]):
    """Bulk-save (followed_id, followed_sn) pairs for a tracker account."""
    tracker_sn = tracker_sn.lower()
    with get_conn() as conn:
        conn.executemany(
            "INSERT OR IGNORE INTO tracked_follows (tracker_sn, followed_id, followed_sn) VALUES (?,?,?)",
            [(tracker_sn, fid, fsn) for fid, fsn in follows],
        )
        conn.commit()


def get_research_findings(task_id: int, since: str) -> list[dict]:
    """Get tweets tagged with this research task since a given ISO datetime."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT * FROM seen_tweets
               WHERE research_task_id=? AND alerted_at >= ?
               ORDER BY score DESC""",
            (task_id, since),
        ).fetchall()
    result = []
    for row in rows:
        d = dict(row)
        d["categories"] = json.loads(d["categories"])
        d["chains"]     = json.loads(d["chains"])
        d["risk_flags"] = json.loads(d["risk_flags"])
        result.append(d)
    return result
