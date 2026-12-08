FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src PIP_NO_CACHE_DIR=1
WORKDIR /app

COPY pyproject.toml ./
RUN python - <<'EOF' > /tmp/req.txt
import tomllib
p = tomllib.load(open("pyproject.toml", "rb"))["project"]
print("\n".join(p["dependencies"] + p["optional-dependencies"]["dev"]))
EOF
RUN pip install -r /tmp/req.txt

COPY proto ./proto
COPY src ./src
# gRPC-код генерируется из proto при сборке (в git не хранится)
RUN python -m grpc_tools.protoc -I proto --python_out=src --grpc_python_out=src --pyi_out=src \
    proto/bankmate/rpc/agent.proto
COPY web ./web
COPY tests ./tests
COPY evals ./evals

EXPOSE 8000
CMD ["uvicorn", "bankmate.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
