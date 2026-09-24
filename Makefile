.PHONY: lint test check

lint:
	ruff check --select F app/

test:
	pytest -m "not integration"

check: lint test
