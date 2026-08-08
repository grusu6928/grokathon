.PHONY: setup run-go run-node run-python fmt

setup:
	cd starters/node && npm install
	cd starters/python && python3 -m venv .venv && ./.venv/bin/pip install -r requirements.txt

run-go:
	cd starters/go && go run .

run-node:
	cd starters/node && npm start

run-python:
	cd starters/python && ./.venv/bin/python main.py

fmt:
	cd starters/go && gofmt -w .

smoke:
	./starters/python/.venv/bin/python scripts/smoke.py

smoke-video:
	./starters/python/.venv/bin/python scripts/smoke.py --video
