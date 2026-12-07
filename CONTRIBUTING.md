# Contributing to The Tower

Thanks for wanting to move the tower forward — in code, not just in disks.

## Run it

```sh
make serve          # http://127.0.0.1:3004, state in ./hanoi.db
make check          # the gate: unit tests, then check.sh drives a real server
```

Python 3.10+ and nothing else. Country lookup is optional locally: put the free
[DB-IP Lite country CSV](https://db-ip.com/db/download/ip-to-country-lite) in `data/`
and set `HANOI_GEOIP_CSV`; without it every country is `null` and `/healthz` says so.

## The rules a change has to keep

- **Standard library only.** No pip packages, no build step, no frontend framework. A
  dependency is the most expensive thing you can add here; argue for it in an issue first.
- **One tower, one implementation, three doors.** The page, the HTTP API and MCP render the
  same code path. A feature that only one door gets is half a feature.
- **The tower only follows the legend.** State is one integer; free (non-optimal) moves are
  out of scope by design — see `SPEC.md`, "Product decisions".
- **No personal data.** IP addresses are never stored or logged. A change that needs them
  will not be merged.
- **`SPEC.md` is the contract.** If behaviour changes, the spec changes in the same PR.
- **Tests read as specifications** and name the failure they prevent. A bug fix comes with
  the test that would have caught it.

## Pull requests

Keep them small and say *why*, not what — the diff shows what. CI runs `make check` on
Python 3.10 and 3.13; it must be green. Deploys are done by the maintainer, never from CI.

## Good first issues

Look for the `good first issue` label, or check "Not verified" notes in the README.
