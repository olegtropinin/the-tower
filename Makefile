PYTHON ?= python3

.PHONY: test check serve

test:  ## unit + integration tests (real sockets, temp DBs)
	$(PYTHON) -m unittest -v test_tower test_server

check: test  ## black-box: real server process driven by curl
	./check.sh

serve:  ## run locally on http://127.0.0.1:3004
	$(PYTHON) server.py
