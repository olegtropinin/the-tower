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
client counts as online after its last request).

## API

```sh
curl https://hanoi.keepanchored.com/api/state                 # the state object
curl -X POST https://hanoi.keepanchored.com/api/move          # make the legend's next move
curl -X POST https://hanoi.keepanchored.com/api/move \
     -d '{"from":"A","to":"B","expect":1}'                     # name the move yourself
curl -N https://hanoi.keepanchored.com/api/events             # live: state, move, viewers
curl https://hanoi.keepanchored.com/api                       # self-description
```

Refusals are JSON `{"error", "message", "state"}`: `bad_request` 400, `illegal` 422 (breaks
the rules), `not_next` 409 (legal, but not the legend's next move), `stale` 409 (`expect`
is not the next move number), `finished` 409.

## MCP

```sh
claude mcp add --transport http hanoi https://hanoi.keepanchored.com/mcp
```

Streamable HTTP in JSON-response mode. Tools: `get_tower` (no arguments) and `make_move`
(`{from?, to?, expect?}`, same rules as `POST /api/move`; refusals come back as tool
results with `isError: true`).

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
- **A slow viewer can never slow a mover.** Each viewer has a queue of at most 20 events;
  the mover only appends. A viewer that falls further behind gets one state snapshot
  instead of the backlog. Viewer sockets use a small kernel send buffer so a stalled
  viewer's backlog lands in that bounded queue rather than piling up in the kernel.
- **Standard library only.** `http.server`, `sqlite3`, `threading`: nothing to install,
  nothing to update, one file to deploy next to `public/index.html`.
- **Who is online is memory, not data.** `online.api` / `online.mcp` count distinct client
  addresses seen in the last 5 minutes (nginx's `X-Real-IP`, trusted only from a loopback
  peer). The addresses live in a dict that is pruned on every read and never written to
  disk or logged as a list; a restart resets the counts to zero.
- **MCP Origin check.** A request with an `Origin` other than the public site or localhost
  gets 403 (the MCP spec's DNS-rebinding guidance).

Not built (v1): other tower sizes, free moves, accounts, a CLI (curl is the CLI),
WebSockets, MCP sessions or server-initiated streams.
