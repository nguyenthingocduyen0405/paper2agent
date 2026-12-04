# 격리 CPU 런타임 이미지: 형식 검증(Lean 4 / Coq / Z3) 논문용.
# 빌드(mini-paperbench 폴더에서):
#   docker build -f docker/runtime-formal.Dockerfile -t paperbench/runtime-formal:<태그> .
FROM python:3.11.9-slim-bookworm
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    DEBIAN_FRONTEND=noninteractive \
    OFFLINE=1 \
    ELAN_HOME=/opt/elan \
    PATH="/opt/elan/bin:${PATH}"

RUN apt-get update && apt-get install -y --no-install-recommends \
      bash ca-certificates curl git make \
      coq z3 \
    && rm -rf /var/lib/apt/lists/*

# 비루트 사용자(UID 1000)를 먼저 만들고 같은 레이어에서 소유권을 맞춰 오버레이 중복 복사를 막는다
RUN useradd -m -u 1000 -s /bin/bash runner \
    && pip install --no-cache-dir z3-solver numpy scipy matplotlib pandas pytest \
    && curl -fsSL https://raw.githubusercontent.com/leanprover/elan/master/elan-init.sh \
         | sh -s -- -y --default-toolchain stable --no-modify-path \
    && /opt/elan/bin/elan toolchain install stable \
    && TC=$(/opt/elan/bin/elan toolchain list | head -n 1 | awk '{print $1}') \
    && /opt/elan/bin/elan default "$TC" \
    && /opt/elan/bin/lean --version \
    && /opt/elan/bin/lake --version \
    && chown -R runner:runner /opt/elan

# cpu_run은 실행 뒤 결과 확인(agent/run_check.py, 표준 라이브러리만 씀)을 GPU 실행과 같은 기준으로 한다
COPY agent/cpu_run.py agent/run_check.py /app/agent/
RUN touch /app/agent/__init__.py && chown -R runner:runner /app

USER runner
ENTRYPOINT ["python", "-m", "agent.cpu_run"]
