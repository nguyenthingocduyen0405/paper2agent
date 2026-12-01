# 웹 이미지: 논문 접수, 작업 진행(Job 생성), 결과 화면.
# 빌드(mini-paperbench 폴더에서): docker build -f docker/web.Dockerfile -t paperbench/web:<태그> .
FROM python:3.11.9-slim-bookworm
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
# glibc malloc은 큰 블록(로그인 scrypt의 16 MiB)을 free한 뒤 mmap 기준을 그만큼 올려, 다음부터는 스레드별 힙에서
# 받고 돌려준 뒤에도 OS에 반환하지 않는다(스레드 40개 x 16 MiB). 기준을 고정하면 128 KiB 이상은 늘 mmap으로 받고
# free하는 즉시 반환한다. 측정(로컬, 한도 768Mi): 동시 로그인 30번 후 RSS 619 MB → 136 MB, 100번은 OOM → 149 MB
ENV MALLOC_MMAP_THRESHOLD_=131072
COPY requirements.txt .
COPY web/requirements.txt web-requirements.txt
RUN pip install --no-cache-dir -r requirements.txt -r web-requirements.txt
# judge/: 루브릭 읽기와 Redis 키 이름, k8s/jobs/: Job 템플릿
COPY judge/ judge/
# 믿을 수 없는 입력(논문)과 LLM이 쓴 코드를 다루는 규칙: 에이전트·judge·웹이 함께 쓴다
COPY safety/ safety/
COPY k8s/jobs/ k8s/jobs/
COPY web/ web/
# data/ 와 results/ 는 hostPath(/data)로 붙인다
EXPOSE 8000
CMD ["uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-server-header"]
