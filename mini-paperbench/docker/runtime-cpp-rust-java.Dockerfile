# 격리 CPU 런타임 이미지: C++ / Rust / Java / LLVM 컴파일러·시스템 도구·퍼징 논문용.
# 빌드(mini-paperbench 폴더에서):
#   docker build -f docker/runtime-cpp-rust-java.Dockerfile -t paperbench/runtime-cpp-rust-java:<태그> .
FROM python:3.11.9-slim-bookworm
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    DEBIAN_FRONTEND=noninteractive \
    CARGO_NET_OFFLINE=true \
    OFFLINE=1

RUN apt-get update && apt-get install -y --no-install-recommends \
      bash ca-certificates git make cmake ninja-build pkg-config \
      build-essential clang llvm lld \
      rustc cargo \
      default-jdk-headless \
    && rm -rf /var/lib/apt/lists/*

# 비루트 사용자(UID 1000)로 실행해 호스트·컨테이너 격리를 유지한다
RUN pip install --no-cache-dir numpy scipy matplotlib pandas pytest \
    && useradd -m -u 1000 -s /bin/bash runner
# cpu_run은 실행 뒤 결과 확인(agent/run_check.py, 표준 라이브러리만 씀)을 GPU 실행과 같은 기준으로 한다
COPY agent/cpu_run.py agent/run_check.py /app/agent/
RUN touch /app/agent/__init__.py && chown -R runner:runner /app

USER runner
ENTRYPOINT ["python", "-m", "agent.cpu_run"]
