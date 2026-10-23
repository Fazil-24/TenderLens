.PHONY: setup test lint typecheck eval ui api

setup:
	uv sync

test:
	uv run pytest --cov

lint:
	uv run ruff check .

typecheck:
	uv run mypy

eval:
	uv run tenderlens eval

ui:
	uv run streamlit run src/tenderlens/ui/app.py

api:
	uv run uvicorn tenderlens.api.app:app --reload
