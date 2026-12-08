.PHONY: kind-up kind-secrets kind-deploy kind-down certs env up up-docker-llm down reset data ingest load-bank eval-genbi eval-tools replay-dlq test lint logs

env:
	@test -f .env || cp .env.example .env
	@# Токен MCP-сервера генерируется локально и в git не попадает (.env в .gitignore)
	@grep -q '^MCP_BANK_TOKEN=.' .env || echo "MCP_BANK_TOKEN=$$(openssl rand -hex 24)" >> .env
	@grep -q '^JWT_SECRET=.' .env || echo "JWT_SECRET=$$(openssl rand -hex 32)" >> .env
	@grep -q '^DEMO_PASSWORD=.' .env || echo "DEMO_PASSWORD=$$(openssl rand -base64 12 | tr -d '/+=')" >> .env
	@test -f deploy/certs/api/tls.crt || $(MAKE) --no-print-directory certs

# Внутренний CA и сертификаты сервисов для mTLS (deploy/certs, в git не попадает).
# Перевыпуск: удалить папку deploy/certs, выполнить make certs и перезапустить сервисы.
certs:
	docker compose build api
	docker compose run --rm --no-deps -v "$(CURDIR)/deploy/certs:/out" api python -m bankmate.certs /out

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
	docker compose run --rm --no-deps -e OTEL_EXPORTER_OTLP_ENDPOINT= \
	  -e TLS_CA_FILE= -e TLS_CERT_FILE= -e TLS_KEY_FILE= api pytest -q

lint: env
	docker compose run --rm --no-deps api ruff check src tests evals

logs:
	docker compose logs -f api

# ---------- Kubernetes (kind + Helm) ----------
KIND ?= $(HOME)/.local/bin/kind
HELM ?= $(HOME)/.local/bin/helm
K8S_NS ?= bankmate

kind-up:           ## Создать кластер kind
	@$(KIND) get clusters | grep -qx bankmate || $(KIND) create cluster --config deploy/kind.yaml

# Секреты — из .env прямо в Secret, значения не выводятся. Пароли БД генерируются один раз.
kind-secrets: env kind-up
	@kubectl create namespace $(K8S_NS) --dry-run=client -o yaml | kubectl apply -f - >/dev/null
	@kubectl -n $(K8S_NS) get secret bankmate-secrets >/dev/null 2>&1 || ( set -a; . ./.env; set +a; \
	  kubectl -n $(K8S_NS) create secret generic bankmate-secrets \
	    --from-literal=POSTGRES_PASSWORD=$$(openssl rand -hex 16) \
	    --from-literal=GENBI_READER_PASSWORD=$$(openssl rand -hex 16) \
	    --from-literal=MCP_CORE_PASSWORD=$$(openssl rand -hex 16) \
	    --from-literal=JWT_SECRET="$$JWT_SECRET" --from-literal=MCP_BANK_TOKEN="$$MCP_BANK_TOKEN" \
	    --from-literal=DEMO_PASSWORD="$$DEMO_PASSWORD" --from-literal=LLM_API_KEY="$${LLM_API_KEY:-ollama}" \
	  >/dev/null && echo "secret bankmate-secrets created" )
	@# mTLS: каждому сервису — свой Secret (ca.crt, tls.crt, tls.key), как выпускает cert-manager
	@for svc in api agent mcp-bank; do \
	  kubectl -n $(K8S_NS) create secret generic bankmate-tls-$$svc --from-file=deploy/certs/$$svc \
	    --dry-run=client -o yaml | kubectl apply -f - >/dev/null; done; echo "tls secrets applied"

kind-deploy: kind-secrets  ## Собрать образ, загрузить в kind и установить чарт
	docker build --target runtime -t bankmate:runtime .
	@# Тег — по содержимому образа: новый код меняет тег, и Kubernetes перезапускает поды
	@# (с постоянным тегом спецификация не меняется и поды остаются на старом коде)
	@# Образы postgres/redis/redpanda/jaeger узел скачивает из реестра сам: kind load не
	@# умеет многоплатформенные образы из containerd-хранилища Docker Desktop
	@TAG=$$(docker image inspect -f '{{.Id}}' bankmate:runtime | cut -d: -f2 | cut -c1-12) && \
	  docker tag bankmate:runtime bankmate:$$TAG && \
	  $(KIND) load docker-image --name bankmate bankmate:$$TAG && \
	  $(HELM) upgrade --install bankmate deploy/helm/bankmate -n $(K8S_NS) \
	    -f deploy/helm/bankmate/values-kind.yaml --set image.tag=$$TAG --wait --timeout 10m
	$(HELM) test bankmate -n $(K8S_NS) --logs

kind-down:         ## Удалить кластер kind
	$(KIND) delete cluster --name bankmate
