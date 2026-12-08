"""The public move log: who made each move, without ever storing an IP address.

"Who" is two facts: the country (from the address, via geoip.py) and the client. The
address is used for the country lookup and then dropped.

The client is never free text. Self-declared names (User-Agent, MCP clientInfo) are mapped
through an allowlist of known products to a canonical token, everything else is "other":
the names are shown on a public leaderboard and handed to other LLM agents over MCP, so an
open text field would be a spam and prompt-injection channel.
"""

import base64
import re
import secrets
from typing import Optional

import tower

SCHEMA = (
    # move is the zero-padded decimal move number: TEXT like the counter (it passes 2^63),
    # and padding to 20 digits makes text order equal numeric order up to 2^64 - 1.
    "CREATE TABLE IF NOT EXISTS moves (move TEXT PRIMARY KEY, at TEXT NOT NULL, door TEXT NOT NULL,"
    " country TEXT, client TEXT) WITHOUT ROWID",
    # Per-country and per-client totals, updated in the move's transaction, so /api/stats reads
    # two small tables instead of scanning the log. '' stands for unknown.
    "CREATE TABLE IF NOT EXISTS country_counts (country TEXT PRIMARY KEY, moves INTEGER NOT NULL) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS client_counts (client TEXT PRIMARY KEY, moves INTEGER NOT NULL) WITHOUT ROWID",
    # The stats no longer aggregate over moves, so these only cost a write per move.
    "DROP INDEX IF EXISTS moves_by_country",
    "DROP INDEX IF EXISTS moves_by_client",
)
COLUMNS = "move, at, door, country, client"
MAX_LIMIT = 200
OTHER = "other"


def key(n: int) -> str:
    return f"{n:020d}"


# ---------------------------------------------------------------- client allowlist

# Browser families, by the marker in a Mozilla/5.0 User-Agent, checked in this order
# (Edge, Opera and Samsung also claim Chrome and Safari; Chrome on iOS claims Mobile Safari).
UA_BROWSERS = (
    ("SamsungBrowser/", "Samsung Internet"),
    ("Edg/", "Edge"), ("EdgA/", "Edge"), ("EdgiOS/", "Edge"),
    ("OPR/", "Opera"),
    ("CriOS/", "Chrome"), ("FxiOS/", "Firefox"),
    ("Firefox/", "Firefox"),
    ("Chrome/", "Chrome"),
)
# Tools, by a product token anywhere in the User-Agent (lowercased name) ->
# (canonical name, append major.minor?). Go's version is the HTTP version, not useful.
UA_TOOLS = {
    "curl": ("curl", True),
    "wget": ("Wget", True),
    "httpie": ("HTTPie", True),
    "python-requests": ("python-requests", True),
    "python-httpx": ("python-httpx", True),
    "aiohttp": ("aiohttp", True),
    "node": ("node", False),
    "undici": ("node", False),
    "node-fetch": ("node", False),
    "go-http-client": ("Go-http-client", False),
    "okhttp": ("okhttp", True),
    "java": ("Java", True),
}
# MCP clientInfo.name (lowercased) -> canonical name; major.minor of the version is appended.
MCP_CLIENTS = {
    "claude-code": "claude-code",
    "claude-ai": "claude-ai",
    "claude desktop": "Claude Desktop",
    "cursor": "cursor",
    "cursor-vscode": "cursor",
    "vscode": "vscode",
    "visual studio code": "vscode",
    "windsurf": "windsurf",
    "zed": "zed",
    "cline": "cline",
    "continue": "continue",
    "goose": "goose",
    "mcp": "mcp",
    "mcp-inspector": "mcp-inspector",
    "openai-mcp": "ChatGPT",
    "chatgpt": "ChatGPT",
}
CANONICAL_NAMES = ({name for _, name in UA_BROWSERS} | {"Safari", "Mobile Safari"}
                   | {name for name, _ in UA_TOOLS.values()} | set(MCP_CLIENTS.values()) | {OTHER})
_VERSION = re.compile(r"\d{1,4}(?:\.\d{1,4})?")  # major.minor, digits only: nothing else gets through


def _version(version) -> Optional[str]:
    match = _VERSION.match(version) if isinstance(version, str) else None
    return match.group() if match else None


def _with_version(name, version):
    short = _version(version)
    return f"{name}/{short}" if short else name


def client_from_user_agent(user_agent) -> Optional[str]:
    """Canonical client for a User-Agent; None when there is none, "other" when unknown."""
    if not isinstance(user_agent, str) or not user_agent.strip():
        return None
    user_agent = user_agent[:1000]
    if user_agent.startswith("Mozilla/"):
        browser = next((name for marker, name in UA_BROWSERS if marker in user_agent), None)
        if browser:
            return browser
        if "Safari/" in user_agent:
            return "Mobile Safari" if "Mobile/" in user_agent else "Safari"
        return OTHER
    for token in user_agent.split()[:10]:
        name, _, version = token.partition("/")
        known = UA_TOOLS.get(name.lower())
        if known:
            canonical, versioned = known
            return _with_version(canonical, version) if versioned else canonical
    return OTHER


def client_from_client_info(info) -> Optional[str]:
    """Canonical client for an MCP clientInfo; None when absent, "other" when unknown."""
    if not isinstance(info, dict) or not isinstance(info.get("name"), str):
        return None
    canonical = MCP_CLIENTS.get(info["name"].strip().lower()[:100])
    return _with_version(canonical, info.get("version")) if canonical else OTHER


def is_canonical(token) -> bool:
    if not isinstance(token, str):
        return False
    name, slash, major = token.partition("/")
    return name in CANONICAL_NAMES and (not slash or bool(_VERSION.fullmatch(major)))


def new_session_id(client: Optional[str]) -> str:
    """Mcp-Session-Id that carries its canonical client, so nothing is kept per session.

    Random part for uniqueness. The client part is re-checked against the allowlist when it
    comes back, so a forged id can only claim a client that a forged clientInfo could too.
    """
    encoded = base64.urlsafe_b64encode((client or "").encode()).decode().rstrip("=")
    return f"{secrets.token_hex(16)}.{encoded}"


def client_from_session_id(session_id) -> Optional[str]:
    if not isinstance(session_id, str) or "." not in session_id:
        return None
    encoded = session_id.split(".", 1)[1][:200]
    try:
        token = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("ascii")
    except (ValueError, UnicodeDecodeError):
        return None
    return token if is_canonical(token) else None


# ---------------------------------------------------------------- queries

def insert(conn, n, at, door, who):
    """The log row and both totals; the caller's transaction makes them land together."""
    conn.execute(f"INSERT INTO moves ({COLUMNS}) VALUES (?, ?, ?, ?, ?)",
                 (key(n), at, door, who["country"], who["client"]))
    conn.execute("INSERT INTO country_counts VALUES (?, 1) ON CONFLICT(country) DO UPDATE SET moves = moves + 1",
                 (who["country"] or "",))
    conn.execute("INSERT INTO client_counts VALUES (?, 1) ON CONFLICT(client) DO UPDATE SET moves = moves + 1",
                 (who["client"] or "",))


def first_and_last_at(conn):
    """When the earliest and the latest logged moves were made (ISO-8601 UTC), or (None, None)."""
    first = conn.execute("SELECT at FROM moves ORDER BY move ASC LIMIT 1").fetchone()
    last = conn.execute("SELECT at FROM moves ORDER BY move DESC LIMIT 1").fetchone()
    return (first[0] if first else None), (last[0] if last else None)


def backfill_counts(conn) -> bool:
    """Additive migration: fill empty totals from an existing log. Returns whether it did."""
    if conn.execute("SELECT 1 FROM country_counts LIMIT 1").fetchone() or \
            not conn.execute("SELECT 1 FROM moves LIMIT 1").fetchone():
        return False
    conn.execute("INSERT INTO country_counts SELECT COALESCE(country, ''), COUNT(*) FROM moves GROUP BY 1")
    # Rows logged before the allowlist may hold free text: fold anything non-canonical
    # into "other" so the totals never re-publish it.
    totals = {}
    for client, n in conn.execute("SELECT COALESCE(client, ''), COUNT(*) FROM moves GROUP BY 1"):
        name = client if client in ("", "other") or is_canonical(client) else "other"
        totals[name] = totals.get(name, 0) + n
    conn.executemany("INSERT INTO client_counts VALUES (?, ?)", totals.items())
    return True


def _entry(row) -> dict:
    move = tower.move_at(int(row[0]))
    return dict(move.as_dict(), at=row[1], door=row[2], country=row[3], client=row[4])


def get(conn, n) -> Optional[dict]:
    row = conn.execute(f"SELECT {COLUMNS} FROM moves WHERE move = ?", (key(n),)).fetchone()
    return _entry(row) if row else None


def page(conn, before=None, limit=50) -> dict:
    """Newest first. `next_before` is the cursor for the following page, or None at the end."""
    sql, args = f"SELECT {COLUMNS} FROM moves", []
    if before is not None:
        sql, args = sql + " WHERE move < ?", [key(before)]
    rows = conn.execute(sql + " ORDER BY move DESC LIMIT ?", (*args, limit + 1)).fetchall()
    moves = [_entry(r) for r in rows[:limit]]
    return {"moves": moves, "next_before": moves[-1]["move"] if len(rows) > limit else None}


def stats(conn) -> dict:
    """Reads only the two totals tables: cost does not grow with the log."""
    def top(column, limit):
        return [{column: value, "moves": count} for value, count in conn.execute(
            f"SELECT {column}, moves FROM {column}_counts WHERE {column} != ''"
            f" ORDER BY moves DESC, {column} LIMIT ?", (limit,))]
    return {
        "countries": top("country", 50),
        "clients": top("client", 20),
        "logged_moves": conn.execute("SELECT COALESCE(SUM(moves), 0) FROM country_counts").fetchone()[0],
    }


def parse_page_args(before=None, limit=None):
    """Validate paging arguments from a query string (str) or MCP (int). Raises ValueError."""
    def positive(value, name):
        if isinstance(value, bool) or not (isinstance(value, int) or (isinstance(value, str) and value.isascii() and value.isdigit())):
            raise ValueError(f"\"{name}\" must be a positive integer.")
        number = int(value)
        if number < 1:
            raise ValueError(f"\"{name}\" must be a positive integer.")
        return number
    before = None if before is None else positive(before, "before")
    limit = 50 if limit is None else positive(limit, "limit")
    if limit > MAX_LIMIT:
        raise ValueError(f"\"limit\" must be between 1 and {MAX_LIMIT}.")
    return before, limit
