#!/usr/bin/env bash
# Black-box check: start the real server on a free port with a throwaway DB and drive
# it with curl the way a stranger would. Prints PASS/FAIL per assertion; exits 1 on any FAIL.
set -u
cd "$(dirname "$0")"

TMP=$(mktemp -d)
PORT=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')
BASE="http://127.0.0.1:$PORT"
FAILS=0
PASSES=0

# a tiny GeoIP file so country lookups are deterministic (the real DB-IP file is not required)
printf '0.0.0.0,0.255.255.255,ZZ\n81.2.69.0,81.2.69.255,GB\n' >"$TMP/geo.csv"
PORT=$PORT BIND=127.0.0.1 HANOI_DB="$TMP/hanoi.db" HANOI_GEOIP_CSV="$TMP/geo.csv" \
  python3 server.py >"$TMP/server.log" 2>&1 &
SERVER=$!
cleanup() { kill "$SERVER" 2>/dev/null; wait "$SERVER" 2>/dev/null; rm -rf "$TMP"; }
trap cleanup EXIT

pass() { PASSES=$((PASSES + 1)); echo "PASS  $1"; }
fail() { FAILS=$((FAILS + 1)); echo "FAIL  $1"; [ -n "${2:-}" ] && echo "      got: $2"; }
# expect NAME ACTUAL WANTED
expect() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (wanted: $3)" "$2"; fi; }
# json FILE PY_EXPR  -> evaluates expr with `j` bound to the parsed JSON
json() { python3 -c 'import json,sys; j=json.load(open(sys.argv[1])); print(eval(sys.argv[2]))' "$1" "$2" 2>/dev/null; }
# req METHOD PATH [curl args...] -> body in $TMP/body, prints status
req() { local m=$1 p=$2; shift 2; curl -s -o "$TMP/body" -w '%{http_code}' -X "$m" "$@" "$BASE$p"; }
mcp() { req POST /mcp -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' -d "$1" "${@:2}"; }

for _ in $(seq 50); do curl -s "$BASE/healthz" >/dev/null && break; sleep 0.1; done

echo "== health and state"
expect "healthz is 200"                 "$(req GET /healthz)" 200
expect "healthz says ok at move 0"      "$(json $TMP/body 'j["ok"], j["move"]')" "(True, 0)"
expect "state is 200"                   "$(req GET /api/state)" 200
expect "state: 64 disks, move 0"        "$(json $TMP/body 'j["disks"], j["move"]')" "(64, 0)"
expect "total_moves is a string"        "$(json $TMP/body 'repr(j["total_moves"])')" "'18446744073709551615'"
expect "first next move is disk 1 A->B" "$(json $TMP/body 'j["next"]')" "{'move': 1, 'disk': 1, 'from': 'A', 'to': 'B'}"

echo "== moves"
expect "empty POST makes the next move" "$(req POST /api/move)" 200
expect "  ... and it was move 1"        "$(json $TMP/body 'j["moved"]["move"]')" 1
req GET /api/state >/dev/null
NEXT=$(json $TMP/body '"%s %s %d" % (j["next"]["from"], j["next"]["to"], j["next"]["move"])')
read -r FROM TO NUM <<<"$NEXT"
BODY=$(printf '{"from":"%s","to":"%s","expect":%s}' "$FROM" "$TO" "$NUM")
expect "explicit right move is 200"     "$(req POST /api/move -H 'X-Door: web' -d "$BODY")" 200
expect "  ... and it was move $NUM $FROM->$TO" "$(json $TMP/body '"%d %s->%s" % (j["moved"]["move"], j["moved"]["from"], j["moved"]["to"])')" "$NUM $FROM->$TO"

req GET /api/state >/dev/null
# a legal move that is not next, and an illegal one, computed from the live pegs
cat >"$TMP/pick.py" <<'PY'
import json, sys
j = json.load(open(sys.argv[1])); pegs = j["pegs"]; nxt = (j["next"]["from"], j["next"]["to"])
top = lambda p: pegs[p][-1] if pegs[p] else 99
pairs = [(a, b) for a in "ABC" for b in "ABC" if a != b and pegs[a]]
legal = [p for p in pairs if top(p[0]) < top(p[1]) and p != nxt]
illegal = [p for p in pairs if top(p[0]) > top(p[1])]
print(*legal[0], *illegal[0])
PY
read -r NN_FROM NN_TO IL_FROM IL_TO <<<"$(python3 "$TMP/pick.py" "$TMP/body")"
NOT_NEXT=$(printf '{"from":"%s","to":"%s"}' "$NN_FROM" "$NN_TO")
ILLEGAL=$(printf '{"from":"%s","to":"%s"}' "$IL_FROM" "$IL_TO")
expect "legal-but-not-next is 409"      "$(req POST /api/move -d "$NOT_NEXT")" 409
expect "  ... with error not_next"      "$(json $TMP/body 'j["error"]')" not_next
expect "  ... and fresh state"          "$(json $TMP/body 'j["state"]["move"]')" 2
expect "larger onto smaller is 422"     "$(req POST /api/move -d "$ILLEGAL")" 422
expect "  ... with error illegal"       "$(json $TMP/body 'j["error"]')" illegal
expect "wrong expect is 409"            "$(req POST /api/move -d '{"expect":1}')" 409
expect "  ... with error stale"         "$(json $TMP/body 'j["error"]')" stale
expect "non-JSON body is 400"           "$(req POST /api/move -d 'hello')" 400
expect "  ... with error bad_request"   "$(json $TMP/body 'j["error"]')" bad_request
expect "only 'from' is 400"             "$(req POST /api/move -d '{"from":"A"}')" 400
expect "unknown peg is 400"             "$(req POST /api/move -d '{"from":"A","to":"Z"}')" 400
python3 -c 'print("x" * 5000)' >"$TMP/big"
expect "body over 4 KiB is 400"         "$(req POST /api/move --data-binary @"$TMP/big")" 400
expect "nothing moved on refusals"      "$(req GET /api/state >/dev/null; json $TMP/body 'j["move"]')" 2

echo "== live events (SSE)"
curl -sN --max-time 3 "$BASE/api/events" >"$TMP/sse" &
CURL=$!
for _ in $(seq 30); do grep -q '^event: state' "$TMP/sse" 2>/dev/null && break; sleep 0.1; done
expect "SSE opens with a state event"   "$(grep -c '^event: state' "$TMP/sse")" 1
expect "viewers counts the stream"      "$(req GET /api/state >/dev/null; json $TMP/body 'j["viewers"]')" 1
req POST /api/move >/dev/null
wait "$CURL"
expect "SSE delivered the move event"   "$(grep -A1 '^event: move' "$TMP/sse" | grep -c '"move":3,')" 1
expect "  ... naming its door"          "$(grep -A1 '^event: move' "$TMP/sse" | grep -c '"door":"api"')" 1
HDRS=$(curl -s --max-time 1 -D - -o /dev/null "$BASE/api/events" | tr -d '\r')
expect "SSE content type"               "$(grep -ci '^content-type: text/event-stream' <<<"$HDRS")" 1

echo "== MCP"
expect "initialize is 200" \
  "$(mcp '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"check","version":"0"}}}')" 200
expect "  ... negotiates 2025-06-18"    "$(json $TMP/body 'j["result"]["protocolVersion"]')" 2025-06-18
expect "initialized notification 202"   "$(mcp '{"jsonrpc":"2.0","method":"notifications/initialized"}')" 202
expect "tools/list is 200"              "$(mcp '{"jsonrpc":"2.0","id":2,"method":"tools/list"}')" 200
expect "  ... lists all five tools"         "$(json $TMP/body '[t["name"] for t in j["result"]["tools"]]')" "['get_tower', 'make_move', 'who_moved', 'recent_moves', 'move_stats']"
mcp '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"get_tower","arguments":{}}}' >/dev/null
expect "get_tower returns the state"    "$(json $TMP/body 'j["result"]["isError"], j["result"]["structuredContent"]["move"]')" "(False, 3)"
mcp '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"make_move","arguments":{}}}' >/dev/null
expect "make_move makes move 4"         "$(json $TMP/body 'j["result"]["isError"], j["result"]["structuredContent"]["moved"]["move"]')" "(False, 4)"
mcp '{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"make_move","arguments":{"expect":1}}}' >/dev/null
expect "make_move refusal is isError"   "$(json $TMP/body 'j["result"]["isError"], j["result"]["structuredContent"]["error"]')" "(True, 'stale')"
expect "unknown method is -32601"       "$(mcp '{"jsonrpc":"2.0","id":6,"method":"nope"}' >/dev/null; json $TMP/body 'j["error"]["code"]')" -32601
expect "foreign Origin is 403"          "$(mcp '{"jsonrpc":"2.0","id":7,"method":"ping"}' -H 'Origin: https://evil.example')" 403
expect "GET /mcp is 405"                "$(req GET /mcp)" 405

echo "== web and plumbing"
if [ -f public/index.html ]; then
  expect "/ serves index.html"          "$(curl -s -o /dev/null -w '%{http_code} %{content_type}' "$BASE/")" "200 text/html; charset=utf-8"
else
  echo "SKIP  / serves index.html (public/index.html not present yet)"
fi
expect "path traversal is refused"      "$(req GET /../server.py --path-as-is)" 404
expect "encoded traversal is refused"   "$(req GET /%2e%2e/server.py --path-as-is)" 404
expect "GET /api describes itself"      "$(req GET /api >/dev/null; json $TMP/body 'j["mcp"]["url"]')" https://hanoi.keepanchored.com/mcp
expect "doors counted"                  "$(req GET /api/state >/dev/null; json $TMP/body 'j["by_door"]')" "{'web': 1, 'api': 2, 'mcp': 1}"
expect "online.api counts this curl"    "$(req GET /api/state >/dev/null; json $TMP/body 'j["online"]["api"]')" 1
expect "online.mcp counts this client"  "$(req GET /api/state -H 'X-Door: web' >/dev/null; json $TMP/body 'j["online"]["mcp"]')" 1
expect "healthz reads move 4 from DB"   "$(req GET /healthz >/dev/null; json $TMP/body 'j["move"]')" 4
expect "no traceback in any response"   "$(grep -c Traceback "$TMP/body")" 0

echo "== move log"
GB=81.2.69.160
expect "healthz says geoip loaded"      "$(req GET /healthz >/dev/null; json $TMP/body 'j["geoip"]')" True
curl -sN --max-time 2 "$BASE/api/events" >"$TMP/sse2" &
CURL=$!
sleep 0.5
expect "move via nginx-style X-Real-IP" "$(req POST /api/move -H "X-Real-IP: $GB" -A 'curl/8.7.1')" 200
wait "$CURL"
expect "who made move 5"                "$(req GET /api/moves/5 >/dev/null; json $TMP/body 'j["door"], j["country"], j["client"]')" "('api', 'GB', 'curl/8.7')"
expect "  ... and nothing else"         "$(json $TMP/body 'sorted(j)')" "['at', 'client', 'country', 'disk', 'door', 'from', 'move', 'to']"
expect "SSE move carries country"       "$(grep -A1 '^event: move' "$TMP/sse2" | grep -c '"country":"GB"')" 1
expect "move 6 not made yet is 404"     "$(req GET /api/moves/6)" 404
expect "newest-first page of 2"         "$(req GET '/api/moves?limit=2' >/dev/null; json $TMP/body '[m["move"] for m in j["moves"]], j["next_before"]')" "([5, 4], 4)"
expect "limit over 200 is 400"          "$(req GET '/api/moves?limit=201')" 400
expect "stats count logged moves"       "$(req GET /api/stats >/dev/null; json $TMP/body 'j["logged_moves"], j["countries"]')" "(5, [{'country': 'GB', 'moves': 1}])"
INIT='{"jsonrpc":"2.0","id":9,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"claude-code","version":"2.0.14"}}}'
SESSION=$(curl -s -D - -o /dev/null -H 'Content-Type: application/json' -d "$INIT" "$BASE/mcp" | tr -d '\r' | awk -F': ' 'tolower($1)=="mcp-session-id"{print $2}')
expect "initialize issues a session id" "$([ -n "$SESSION" ] && echo yes)" yes
mcp '{"jsonrpc":"2.0","id":10,"method":"tools/call","params":{"name":"make_move"}}' -H "Mcp-Session-Id: $SESSION" >/dev/null
mcp '{"jsonrpc":"2.0","id":11,"method":"tools/call","params":{"name":"who_moved","arguments":{"move":6}}}' >/dev/null
expect "who_moved names the MCP client" "$(json $TMP/body 'j["result"]["structuredContent"]["client"]')" claude-code/2.0
expect "control: grep sees DB contents" "$(cat "$TMP"/hanoi.db* | grep -c 'curl/8.7' | tr -d ' ' | sed 's/^[1-9][0-9]*$/found/')" found
expect "IP address not in the DB files" "$(cat "$TMP"/hanoi.db* | grep -c "$GB")" 0
expect "IP address not in the app log"  "$(grep -c "$GB" "$TMP/server.log")" 0
expect "server log has no traceback"    "$(grep -c Traceback "$TMP/server.log")" 0

echo
echo "$PASSES passed, $FAILS failed"
[ "$FAILS" -eq 0 ]
