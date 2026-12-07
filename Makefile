PYTHON ?= python3
# newest DB-IP Lite file under data/, if one was downloaded (see README)
GEOIP_CSV ?= $(lastword $(sort $(wildcard data/dbip-country-lite-*.csv*)))

.PHONY: test check serve

test:  ## unit + integration tests (real sockets, temp DBs)
	$(PYTHON) -m unittest -v test_tower test_movelog test_server test_robustness

check: test  ## black-box: real server process driven by curl
	./check.sh

serve:  ## run locally on http://127.0.0.1:3004
	HANOI_GEOIP_CSV=$(GEOIP_CSV) $(PYTHON) server.py
