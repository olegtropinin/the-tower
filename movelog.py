"""The public move log: who made each move, without ever storing an IP address.

"Who" is two facts: the country (from the address, via geoip.py) and the client (MCP
clientInfo or a User-Agent product token). The address is used for the country lookup
and then dropped.
"""

import base64
import secrets
from typing import Optional

import tower

SCHEMA = (
    # move is the zero-padded decimal move number: TEXT like the counter (it passes 2^63),
    # and padding to 20 digits makes text order equal numeric order up to 2^64 - 1.
    "CREATE TABLE IF NOT EXISTS moves (move TEXT PRIMARY KEY, at TEXT NOT NULL, door TEXT NOT NULL,"
    " country TEXT, client TEXT) WITHOUT ROWID",
    "CREATE INDEX IF NOT EXISTS moves_by_country ON moves (country)",
    "CREATE INDEX IF NOT EXISTS moves_by_client ON moves (client)",
)
COLUMNS = "move, at, door, country, client"
MAX_LIMIT = 200
CLIENT_MAX = 40
_UNSAFE = set('<>&"\'`')


def key(n: int) -> str:
    return f"{n:020d}"


# ---------------------------------------------------------------- identity

def sanitize(text) -> Optional[str]:
    """Printable ASCII only, no markup characters, whitespace collapsed, at most 40 chars."""
    if not isinstance(text, str):
        return None
    kept = "".join(ch for ch in text[:1000] if " " <= ch <= "~" and ch not in _UNSAFE)
    return " ".join(kept.split())[:CLIENT_MAX].strip() or None


_BROWSERS = (("Edg/", "Edge"), ("OPR/", "Opera"), ("CriOS/", "Chrome"), ("FxiOS/", "Firefox"),
             ("Firefox/", "Firefox"), ("Chrome/", "Chrome"), ("Safari/", "Safari"))


def client_from_user_agent(user_agent) -> Optional[str]:
    """A short product token: a browser family, or the tool's name/major.minor."""
    if not isinstance(user_agent, str) or not user_agent.strip():
        return None
    user_agent = user_agent[:1000]
    if user_agent.startswith("Mozilla/"):
        return next((name for marker, name in _BROWSERS if marker in user_agent), "Browser")
    name, _, version = user_agent.split()[0].partition("/")
    version = ".".join(version.split(".")[:2])
    return sanitize(f"{name}/{version}" if version else name)


def client_from_client_info(info) -> Optional[str]:
    if not isinstance(info, dict) or not isinstance(info.get("name"), str):
        return None
    version = info.get("version")
    return sanitize(f"{info['name']}/{version}" if isinstance(version, str) and version else info["name"])


def new_session_id(client: Optional[str]) -> str:
    """Mcp-Session-Id that carries its client name, so nothing is kept per session on the server.

    Random part for uniqueness; the client part is only what the client itself declared,
    so a forged id gains nothing a forged clientInfo would not. Visible ASCII only.
    """
    encoded = base64.urlsafe_b64encode((client or "").encode()).decode().rstrip("=")
    return f"{secrets.token_hex(16)}.{encoded}"


def client_from_session_id(session_id) -> Optional[str]:
    if not isinstance(session_id, str) or "." not in session_id:
        return None
    encoded = session_id.split(".", 1)[1][:200]
    try:
        return sanitize(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("ascii"))
    except (ValueError, UnicodeDecodeError):
        return None


# ---------------------------------------------------------------- queries

def insert(conn, n, at, door, who):
    conn.execute(f"INSERT INTO moves ({COLUMNS}) VALUES (?, ?, ?, ?, ?)",
                 (key(n), at, door, who["country"], who["client"]))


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
    def top(column, limit):
        return [{column: value, "moves": count} for value, count in conn.execute(
            f"SELECT {column}, COUNT(*) AS c FROM moves WHERE {column} IS NOT NULL"
            f" GROUP BY {column} ORDER BY c DESC, {column} LIMIT ?", (limit,))]
    return {
        "countries": top("country", 50),
        "clients": top("client", 20),
        "logged_moves": conn.execute("SELECT COUNT(*) FROM moves").fetchone()[0],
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
