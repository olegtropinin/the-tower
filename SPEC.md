# The Tower — spec (v1)

One shared Tower of Hanoi with 64 disks, the one from the legend of Brahma: when the
last disk lands, the world ends. Everyone on the internet sees and moves **the same
tower**. Moving it takes 2^64 − 1 = 18,446,744,073,709,551,615 moves; at one move per
second that is ~585 billion years. That impossibility is the product.

Public at `https://hanoi.keepanchored.com`. Three doors onto one implementation:
web page, HTTP JSON API, MCP (Streamable HTTP).

## Product decisions (v1)

1. **One tower, 64 disks, no other sizes.** One shared state is the whole point;
   per-user or arbitrary-size towers split the audience and add lifecycle/cleanup work
   for nothing the product needs.
2. **The tower only ever follows the optimal (legend) sequence.** State is a single
   integer `n` = moves made so far. Every disk position is a pure function of `n`.
   - "Make the next move" (no from/to) always succeeds: it makes move `n+1`.
   - An explicit move `{from, to}` is accepted only if it is exactly move `n+1`.
     A move that breaks the rules (empty peg, larger on smaller) is `422 illegal`.
     A legal move that is not the legend's next move is `409 not_next`.
   - Why not free legal moves: one person could undo everyone's progress, the progress
     counter would go backwards, and "move N of 2^64−1" would stop meaning anything.
3. **Collisions resolve by serialisation + compare-and-swap.** All moves go through one
   lock in one process. A caller may send `expect` = the move number it believes is next
   (`n+1`); if `n+1 != expect` → `409 stale` with the current state, nothing moved. This
   makes agent retries idempotent. Two people racing for the same explicit move: the
   first wins. A loser that sent `expect` gets `409 stale`; a loser without it gets
   whatever its move now is against the new tower — usually `422 illegal`, because the
   same from/to rarely stays legal. The server cannot tell "you were slower" from "you
   broke the rules" without `expect`, so every client that cares (the page does) sends it.
4. **Every page sees every move live** via Server-Sent Events.

## Pegs and disks

Pegs `A`, `B`, `C` (indexes 0, 1, 2). Disks `1..64`, 1 is the smallest. Start: all on
`A`. Goal: all on `C`.

Closed form (verified by brute force against recursive simulation for N=1..10; the
implementation must keep such a test):

- Move `k` (1-based) moves disk `d = ctz(k) + 1` (number of trailing zero bits + 1).
- Disk `d` has moved `t(d, k) = (k + 2^(d-1)) >> d` times after `k` moves.
- Disk `d` cycles with step `s = 2 if (N - d) is even else 1` (mod 3):
  its peg after `k` moves is `(s * t(d, k)) % 3`.
- So move `k` goes from peg `(s * (t-1)) % 3` to `(s * t) % 3` where `t = t(d, k)`.

`n` can exceed 2^63 in theory: store it in SQLite as TEXT (decimal), handle it as a
Python int. In JSON it is a plain integer (JS loses precision only past 2^53, which is
centuries away at any plausible rate); `total_moves` is a **string** because it is
already past 2^53.

## State object (used everywhere)

```json
{
  "disks": 64,
  "move": 12345,
  "total_moves": "18446744073709551615",
  "finished": false,
  "pegs": {"A": [64, 63, "...", 7], "B": [6, 3], "C": [5, 4, 2, 1]},
  "next": {"move": 12346, "disk": 1, "from": "C", "to": "A"},
  "viewers": 3,
  "by_door": {"web": 12000, "api": 300, "mcp": 45},
  "first_move_at": "2026-12-07T19:45:26.369Z",
  "last_move_at": "2026-12-08T03:20:11.042Z"
}
```

`first_move_at` / `last_move_at` are the ISO-8601 UTC times of the earliest and the latest
logged moves (`null` before the first). They are shared facts from the server, so every
viewer sees the same "last move … ago" and the same pace — the page's world-ends estimate
is `move / (now − first_move_at)`, not something a tab measured and loses on reload.

`pegs` lists disks bottom → top. `next` is `null` when finished. `viewers` = open SSE
connections right now. `by_door` counts moves made through each door (persisted).

`online` = `{"web": k, "api": k, "mcp": k}` — who is here right now, per door:
- `web` = open SSE connections (same number as `viewers`).
- `api` = distinct clients that made any `/api/state` or `/api/move` request without
  `X-Door: web` in the last 5 minutes.
- `mcp` = distinct clients that made any `POST /mcp` request in the last 5 minutes.
- A client is the remote address — `X-Real-IP` when the TCP peer is 127.0.0.1 (nginx),
  else the peer address. Kept **in memory only**, never written to disk or logs as a
  list; expired entries are dropped. Restart resets it to zero, which is honest.

## HTTP API

| Method + path | Body | Result |
|---|---|---|
| `GET /api/state` | — | `200` state |
| `POST /api/move` | optional JSON `{"from":"A","to":"C","expect":12346}`; all fields optional, `from`/`to` must come together | `200 {"moved": {"move","disk","from","to"}, "state": …}` |
| `GET /api/events` | — | SSE stream (below) |
| `GET /api` | — | `200` JSON self-description of the endpoints and the MCP URL |
| `GET /healthz` | — | `200 {"ok":true,"move":n}` after a real DB read; `503` if the DB is unreadable |

Errors are JSON `{"error": code, "message": human sentence, "state": state}`:

| Code | HTTP | When |
|---|---|---|
| `bad_request` | 400 | body not JSON object, unknown peg, only one of from/to, `expect` not a positive int, body > 4 KiB (no `state` needed) |
| `illegal` | 422 | explicit move breaks the rules (from empty peg, larger onto smaller, from == to) |
| `not_next` | 409 | legal, but not move `n+1` of the legend; message names the actual next move |
| `stale` | 409 | `expect` given and `expect != n+1` |
| `finished` | 409 | all 2^64−1 moves done |

Door attribution: header `X-Door: web` → counted as `web`; any other request to
`/api/move` → `api`; MCP calls → `mcp`. It is a statistic, not security.

## SSE: `GET /api/events`

- `Content-Type: text/event-stream`, `Cache-Control: no-cache`, `X-Accel-Buffering: no`.
- On connect: `event: state` with the full state object.
- On each move: `event: move` with `{"move","disk","from","to","door","at","country","client","viewers"}`
  (`door` is `web`, `api` or `mcp`, so pages can update `by_door` live).
- Coalescing: if a client is more than 20 moves behind (burst), send it one
  `event: state` snapshot instead of the backlog. The client never assumes it saw
  every move: if `move != last_seen + 1`, it re-renders from the snapshot / refetches.
- When any online count changes: `event: viewers` `{"viewers": k, "online": {...}}`.
  The api/mcp windows expire with time, so the server re-checks them every ~10 s and
  broadcasts when a number changed.
- Comment heartbeat `: ping` every 15 s. Cap concurrent SSE clients (default 1000,
  env `HANOI_MAX_VIEWERS`); beyond → `503`.

## MCP: `POST /mcp`

MCP Streamable HTTP, JSON-response mode (no server-initiated streams). Protocol version
`2025-06-18` (accept the client's requested version if it is one of
`2025-06-18`, `2025-03-26`, `2024-11-05`, else answer with `2025-06-18`).
Methods: `initialize`, `notifications/initialized` (→ `202`, no body), `ping`,
`tools/list`, `tools/call`. `GET /mcp` → `405`. Unknown method → JSON-RPC `-32601`.
Batches are not supported (`-32600`).

Tools:
- `get_tower` — no args. Returns the state (as `structuredContent` and as text JSON).
- `make_move` — args `{from?, to?, expect?}` exactly as `POST /api/move`. Errors come
  back as a tool result with `isError: true` and the same error object, not as a
  JSON-RPC error.

Tool descriptions must tell an agent the rules plainly: one shared tower, only the
legend's next move is accepted, call `make_move` with no args to make it.

## Move log: who moved, from where

Every successful move is logged, and the log is public. "Who" without accounts means:

| Field | Value | Why |
|---|---|---|
| `move` | move number | the key; disk/from/to are derived from it, never stored |
| `at` | UTC ISO-8601 time | |
| `door` | `web` / `api` / `mcp` | |
| `country` | ISO 3166-1 alpha-2 (`KZ`), or `null` when unknown | from the client address via DB-IP Lite |
| `client` | a known product as `name/major.minor` (`curl/8.7`, `Chrome/131`, `claude-code/2.0`) from an allowlist kept as data in `movelog.py`; anything else is `other`. Source: MCP `clientInfo` (carried in `Mcp-Session-Id`), else `User-Agent`. Self-declared, forgeable, shown as such | tells humans from agents and which agent, without serving free text (spam, prompt injection into other agents) |

- **The IP address is never stored** (not in the DB, not in app logs). nginx access logs are
  out of scope.
- Cut on product grounds: per-visitor tags and per-visitor history (nobody needs "this
  visitor's moves" yet, and it is the most privacy-sensitive part), free-text nicknames (a
  public feed with free text needs moderation first). What stays serves two mechanics: the
  country leaderboard (countries competing is what drives a shared clicker) and a live feed
  that makes the tower feel inhabited.
- The move row is inserted **in the same transaction** as the counter update.
- Country lookup: stdlib only. Load the DB-IP "IP to Country Lite" CSV (`HANOI_GEOIP_CSV`,
  gz or plain; ranges `start,end,cc` for IPv4 and IPv6) into sorted int arrays at start,
  merge adjacent same-country ranges, look up with `bisect`. Missing/unreadable file →
  country `null` for all and `/healthz` reports `"geoip": false` (it does not fail; it is loud).
  Private/loopback addresses → `null`. Attribution "IP geolocation by DB-IP" (CC BY 4.0)
  with a link to https://db-ip.com on the page and in the README.

API:
- `GET /api/moves/{n}` → `200 {"move","disk","from","to","at","door","country","client"}`;
  `404 not_found` if move `n` was not made yet or predates the log (moves made before logging
  existed have no row: say so in the message).
- `GET /api/moves?before=n&limit=50` → newest first, `limit` 1..200, `{"moves":[...],"next_before":n|null}`.
- `GET /api/stats` → `{"countries":[{"country","moves"}...] (top 50), "clients":[...top 20],
  "logged_moves": n}`. Aggregates come from SQL, indexed.
- SSE `move` event gains `country` and `client`.

MCP tools: `who_moved {move}`, `recent_moves {before?, limit?}`, `move_stats {}`.

Web: a live "recent moves" feed (flag emoji from the country code, door, client, time ago), a "who made move #…" lookup box, top countries list, and one line of plain
privacy copy: what is logged and that IP addresses are not stored.

## Persistence and concurrency

- SQLite (stdlib), WAL, one row: `move TEXT`, `by_web`, `by_api`, `by_mcp`. Path from
  env `HANOI_DB` (default `./hanoi.db`).
- One process, `ThreadingHTTPServer`, one `threading.Lock` around read-check-write.
  The DB commit happens **before** the move is broadcast or returned.
- Broadcast: each SSE client has a bounded queue; the mover never blocks on a slow
  client (drop → that client gets a snapshot later).

## Web page (`public/index.html`, single file, no build, no dependencies)

- The tower drawn in SVG: 64 disks, 3 pegs, readable on a phone.
- Animated moves (lift, slide, drop ~300 ms); if moves arrive faster than animations,
  skip to the latest state.
- Big primary button "Make the next move" (and Space key) → `POST /api/move` with
  `X-Door: web` and `expect`.
- Manual play: click a peg to pick its top disk, click another peg to drop it → explicit
  move. Feedback for `illegal` / `not_next` / `stale` in plain words.
- Counter: "move 12,345 of 18,446,744,073,709,551,615", percent done, viewers online,
  moves by door, and an ETA line from the observed pace ("at this pace the world ends
  in … years").
- A short "For machines" section: curl examples and
  `claude mcp add --transport http hanoi https://hanoi.keepanchored.com/mcp`.
- Reconnects automatically (EventSource) and shows a "reconnecting" state.

## Deploy

ct112 next to keepanchored.com: systemd `hanoi-web.service` on `127.0.0.1:3004`,
nginx `hanoi.conf` (SSE location with `proxy_buffering off`, long read timeout;
`limit_req` on `/api/move` and `/mcp`), certbot cert for `hanoi.keepanchored.com`.

## Not building (v1)

- Towers of other sizes or private towers.
- Free (non-legend) moves.
- Accounts, leaderboards, per-user attribution.
- A CLI: `curl` against the API is the CLI.
- WebSockets: SSE + POST covers it with no dependency.
