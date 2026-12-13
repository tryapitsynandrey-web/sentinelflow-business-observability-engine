.PHONY: install dev-install run demo-source test coverage type-check lint format check clean

PY_PATHS = src observability runtime resilience tests

install:
	pip install .

dev-install:
	pip install ".[dev]"

run:
	python -m src.main

demo-source:
	python -m http.server 8000 --bind 127.0.0.1 --directory infra/demo

test:
	python -m pytest tests/ -v

coverage:
	python -m pytest tests/ --cov=src --cov=observability --cov=runtime --cov=resilience --cov-report=term-missing

type-check:
	mypy --strict src observability runtime resilience

lint:
	ruff check $(PY_PATHS)
	ruff format --check $(PY_PATHS)

format:
	ruff check --fix $(PY_PATHS)
	ruff format $(PY_PATHS)

check: lint type-check test

clean:
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .pytest_cache -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .mypy_cache -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .ruff_cache -exec rm -rf {} + 2>/dev/null || true
	rm -rf build/ dist/ *.egg-info .coverage htmlcov/
