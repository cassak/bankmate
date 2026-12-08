.PHONY: env up up-docker-llm down reset data ingest load-bank eval-genbi eval-tools replay-dlq test lint logs

env:
	@test -f .env || cp .env.example .env
	@# Токен MCP-сервера генерируется локально и в git не попадает (.env в .gitignore)
	@grep -q '^MCP_BANK_TOKEN=.' .env || echo "MCP_BANK_TOKEN=$$(openssl rand -hex 24)" >> .env
	@grep -q '^JWT_SECRET=.' .env || echo "JWT_SECRET=$$(openssl rand -hex 32)" >> .env
	@grep -q '^DEMO_PASSWORD=.' .env || echo "DEMO_PASSWORD=$$(openssl rand -base64 12 | tr -d '/+=')" >> .env

up: env            ## API + Postgres; LLM — Ollama на хосте (см. .env)
	docker compose up -d --build

up-docker-llm: env ## То же, но Ollama в Docker (CPU)
	LLM_BASE_URL=http://ollama:11434/v1 docker compose --profile ollama up -d --build

down:
	docker compose --profile ollama down

reset:             ## Удалить базу знаний
	docker compose --profile ollama down -v

data:              ## Скачать публичные документы
	python3 scripts/download_data.py

ingest:            ## Загрузить публичные документы и примеры в базу знаний
	docker compose exec api python -m bankmate.cli ingest data/public/docs data/samples

load-bank:         ## Загрузить банковский датасет Berka (≈1 млн транзакций) для GenBI
	docker compose exec api python -m bankmate.cli load-berka data/public/berka

replay-dlq:        ## Вернуть упавшие загрузки из DLQ в очередь (после устранения причины)
	docker compose exec api python -m bankmate.cli replay-dlq

eval-genbi:        ## Точность GenBI на эталонных вопросах (execution accuracy)
	docker compose exec agent python evals/run_genbi.py

eval-tools:        ## Точность выбора инструментов MCP и подтверждений
	docker compose exec agent python evals/run_tools.py

test: env
	docker compose run --rm --no-deps -e OTEL_EXPORTER_OTLP_ENDPOINT= api pytest -q

lint: env
	docker compose run --rm --no-deps api ruff check src tests evals

logs:
	docker compose logs -f api
