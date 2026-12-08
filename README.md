# The Tower

One shared Tower of Hanoi with 64 disks — the one from the legend of Brahma. Everyone on
the internet moves the same tower. Finishing it takes 2^64 − 1 moves (~585 billion years at
one move per second). Live at <https://hanoi.keepanchored.com>. The contract is
[SPEC.md](SPEC.md).

## Run locally

```sh
make serve          # http://127.0.0.1:3004  (Python 3.10+, standard library only)
make test           # unit + integration tests
make check          # tests, then a real server process driven by curl
```

Environment: `PORT` (3004), `BIND` (127.0.0.1), `HANOI_DB` (`./hanoi.db`),
`HANOI_MAX_VIEWERS` (1000), `HANOI_ONLINE_WINDOW` (300 seconds: how long an API or MCP
client counts as online after its last request), `HANOI_GEOIP_CSV` (path to the
DB-IP country CSV, `.gz` or plain; unset or unreadable means every country is `null` and
`/healthz` says `"geoip": false`), `HANOI_POLL_SECONDS` (4: how often a page polls
`/api/state` when every live slot is taken; published in `state.live`).

Before pointing the service at a new country file: `python3 geoip.py verify <path>` exits
non-zero unless the file loads and resolves 8.8.8.8.

Country data for local runs (not committed; `make serve` picks up the newest file in `data/`):

```sh
mkdir -p data && curl -o data/dbip-country-lite-2026-12.csv.gz \
  https://download.db-ip.com/free/dbip-country-lite-2026-12.csv.gz
```

## API

```sh
curl https://hanoi.keepanchored.com/api/state                 # the state object
curl -X POST https://hanoi.keepanchored.com/api/move          # make the legend's next move
curl -X POST https://hanoi.keepanchored.com/api/move \
     -d '{"from":"A","to":"B","expect":1}'                     # name the move yourself
curl -N https://hanoi.keepanchored.com/api/events             # live: state, move, viewers
curl https://hanoi.keepanchored.com/api                       # self-description
curl https://hanoi.keepanchored.com/api/moves/1               # who made move 1
curl 'https://hanoi.keepanchored.com/api/moves?limit=50'      # the move log, newest first
curl https://hanoi.keepanchored.com/api/stats                 # top countries and clients
```

Refusals are JSON `{"error", "message", "state"}`: `bad_request` 400, `illegal` 422 (breaks
the rules), `not_next` 409 (legal, but not the legend's next move), `stale` 409 (`expect`
is not the next move number), `finished` 409.

## MCP

```sh
claude mcp add --transport http hanoi https://hanoi.keepanchored.com/mcp
```

Streamable HTTP in JSON-response mode. Tools: `get_tower` (no arguments), `make_move`
(`{from?, to?, expect?}`, same rules as `POST /api/move`; refusals come back as tool
results with `isError: true`), `who_moved {move}`, `recent_moves {before?, limit?}`
and `move_stats`.

Listed in the [official MCP Registry](https://registry.modelcontextprotocol.io) as
`io.github.olegtropinin/the-tower`; the entry is [server.json](server.json). To publish a
new version, bump `version` there, then `mcp-publisher login github && mcp-publisher publish`.

## Privacy

Every move is logged publicly with its time, door, country and client — nothing that
identifies a person, and no per-visitor history. **IP addresses are never stored**: not in
the database, not in the application log. The address of a request is used for a country
lookup and the 5-minute "online" count, then dropped. Addresses are not kept as plain text:
the online count holds an HMAC of each address, and the HMAC key lives only in process
memory and dies with it. The client name comes from a fixed list of known products (MCP
`clientInfo.name`, or a product token in `User-Agent`) plus its digits-only `major.minor`
version, e.g. `curl/8.7` or `claude-code/2.0`; anything else is published as `other`. It is
self-declared, so it may be inaccurate, but it can never carry text someone typed. There
are no free-text names. nginx access logs are outside this application.

IP geolocation by [DB-IP](https://db-ip.com) (IP to Country Lite, CC BY 4.0).

## Design decisions

- **State is one integer.** Every disk position is a closed-form function of the move count
  `n` (`tower.py`), checked against a recursive simulation for 1–10 disks. Nothing else needs
  storing, and the tower can never be in an invalid position.
- **Only the legend's next move is accepted.** Free legal moves would let one person undo
  everyone's progress and make "move N of 2^64 − 1" meaningless.
- **One lock, compare-and-swap via `expect`.** Every move goes through one `threading.Lock`
  in one process; the SQLite commit happens before the move is broadcast or returned, so
  nobody ever sees a move that a crash could take back. `expect` makes agent retries safe.
- **Numbers as text in SQLite.** `n` passes 2^63 (SQLite's integer limit) at the halfway
  move, so `move` — and, for the same reason, the per-door counters — are stored as decimal
  TEXT and handled as Python ints.
- **SSE, not WebSockets.** Server → browser is all the push the product needs; SSE plus
  `POST` works through any proxy and with no dependency.
- **Viewers cost movers nothing.** A move appends one dict for the broadcaster and returns.
  About 5 times a second the broadcaster serialises one frame (the new move events, or one
  state snapshot if more than 20 arrived) and a single fan-out thread writes it to every
  viewer with non-blocking `send()`; a viewer that missed a frame gets that frame's
  snapshot. An earlier design woke one thread per viewer per move inside the move lock:
  16 movers fell from ~4,600 to ~150 moves/s with 300 viewers. Now they make ~3,900
  moves/s with 900–1,000 viewers (p50 4 ms, ~85 MB RSS). Live updates therefore arrive
  up to 200 ms late, which nobody watching a tower can see.
- **A full house degrades to polling, not to an error.** Live streams are capped
  (`HANOI_MAX_VIEWERS`); `state.live` = `{used, cap, poll_seconds}` tells a page whether a slot
  is free, and a stream refused with `503 too_many_viewers` carries `Retry-After: 60`. Pages
  then poll `/api/state`, which for `X-Door: web` is `Cache-Control: public, max-age=1` and
  is the same for every page, so nginx can answer them all from one response per second.
  Machines get `no-store`.
- **Descriptors are watched with poll/kqueue/epoll, never `select()`**, which cannot see
  descriptors above 1023. Each open stream holds one descriptor, so the service needs a
  `LimitNOFILE` well above `HANOI_MAX_VIEWERS`; running out is logged as an error.
- **Shutdown loses nothing.** SIGTERM stops the accept loop at a clean boundary, refuses new
  moves with 503, waits for in-flight responses, then closes the database under the move
  lock: every committed move was acknowledged to its caller.
- **Standard library only.** `http.server`, `sqlite3`, `threading`: nothing to install,
  nothing to update; five Python files to deploy next to `public/`.
- **Who is online is memory, not data.** `online.api` / `online.mcp` count distinct clients
  seen in the last 5 minutes (by nginx's `X-Real-IP`, trusted only from a loopback peer),
  keyed by an HMAC of the address (IPv6: of its /64) under a per-process random key. Counting
  is O(1); the broadcaster prunes expired clients every 10 s; at most 200,000 clients per
  door are tracked. Never written to disk or logged; a restart resets the counts to zero.
- **The log row commits with the counter.** One transaction updates the counter and inserts
  the move's row, so there is never a move without its log entry or the other way round.
  The key is the move number as 20-digit zero-padded TEXT: it passes 2^63 like the counter,
  and padding makes text order numeric order. Paging walks the primary key. The same
  transaction bumps a per-country and a per-client total, so `/api/stats` reads two small
  tables whatever the log's size (it took 77 ms over 1M rows when it aggregated the log);
  a log from before the totals is backfilled once at start. Stats are also cached for 5 s.
- **GeoIP without dependencies.** The DB-IP CSV loads into sorted arrays (IPv4 in
  `array('I')`, IPv6 as Python ints), one `bisect` per lookup: ~1 s to load the 711k-range
  file, ~80 MB server RSS, ~2.5 µs per lookup.
- **MCP sessions carry the client name.** `initialize` returns an `Mcp-Session-Id` whose
  second half is the canonical client name, so the server keeps no session table and a
  restart forgets nothing. The name is checked against the list again when the id comes
  back, so a forged id gains nothing a forged `clientInfo` would not.
- **MCP Origin check.** A request with an `Origin` other than the public site or localhost
  gets 403 (the MCP spec's DNS-rebinding guidance).

Not built (v1): other tower sizes, free moves, accounts, a CLI (curl is the CLI),
WebSockets, MCP sessions or server-initiated streams.
