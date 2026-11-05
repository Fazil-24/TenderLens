.PHONY: setup data demo test lint typecheck eval ui api

setup:
	uv sync

data:
	uv run python -m evals.generate

demo:
	uv run tenderlens demo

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
	uv run uvicorn tenderlens.api.app:create_app --factory --reload

# If Windows blocks the generated launchers (Application Control), use the module form:
#   uv run python -m tenderlens demo
#   uv run python -m streamlit run src/tenderlens/ui/app.py
#   uv run python -m uvicorn tenderlens.api.app:create_app --factory
