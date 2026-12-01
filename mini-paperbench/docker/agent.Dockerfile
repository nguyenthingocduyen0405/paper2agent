# 에이전트 이미지: 논문을 읽고 제출물을 만든다(P1~P5). 논문 준비(agent.prepare: PDF 변환, 채점 기준 생성)도 이 이미지로 돈다.
# 빌드(mini-paperbench 폴더에서): docker build -f docker/agent.Dockerfile -t paperbench/agent:<태그> .
FROM python:3.11.9-slim-bookworm
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 CUDA_VISIBLE_DEVICES=""
COPY requirements.txt .
# pip 25: GPU 실행(agent.gpu_run)이 Python 3.12 linux용 wheel을 고를 때 쓴다. 기본 pip 24.0은 이 해석에서 멈췄다
RUN pip install --no-cache-dir pip==25.1.1 && pip install --no-cache-dir -r requirements.txt
# PDF → markdown (agent.prepare만 쓴다)
RUN pip install --no-cache-dir pymupdf4llm==2.1
# 채점 기준 자세히 만들기(agent.rubric_graph, RUBRIC_MODE=deep)만 쓴다. 다른 이미지에는 넣지 않는다
RUN pip install --no-cache-dir langgraph==1.2.24
COPY agent/ agent/
# 믿을 수 없는 입력(논문)과 LLM이 쓴 코드를 다루는 규칙: 에이전트·judge·웹이 함께 쓴다
COPY safety/ safety/
CMD ["python", "-m", "agent.pipeline", "--help"]
