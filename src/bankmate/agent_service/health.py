"""Health-probe для Docker/Kubernetes: python -m bankmate.agent_service.health [host:port]"""

import sys

import grpc
from grpc_health.v1 import health_pb2, health_pb2_grpc


def main() -> None:
    target = sys.argv[1] if len(sys.argv) > 1 else "localhost:50051"
    try:
        with grpc.insecure_channel(target) as channel:
            reply = health_pb2_grpc.HealthStub(channel).Check(
                health_pb2.HealthCheckRequest(service=""), timeout=3
            )
    except grpc.RpcError as e:
        sys.exit(f"unhealthy: {e.code().name}")
    if reply.status != health_pb2.HealthCheckResponse.SERVING:
        sys.exit(f"unhealthy: {reply.status}")


if __name__ == "__main__":
    main()
