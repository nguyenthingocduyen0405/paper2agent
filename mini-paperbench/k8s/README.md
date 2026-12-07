# 쿠버네티스(k3s)에서 실행하기

연구실 서버에는 docker가 없다. 그래서 아래는 **학교 VM**에서 한다.
VM은 Ubuntu이고 `sudo`를 쓸 수 있어야 한다.

## 1. 준비 (처음 한 번)

```bash
git clone https://github.com/nguyenthingocduyen0405/paper2agent.git
cd paper2agent/mini-paperbench
cp .env.example .env && chmod 600 .env
nano .env        # LLM_API_KEY= 뒤에 키를 넣는다
```

## 2. 설치와 배포

```bash
scripts/bootstrap.sh
```

이 스크립트는 아래를 순서대로 한다. 여러 번 실행해도 안전하다.

1. 스왑 2GB를 만든다.
2. k3s를 설치한다(traefik 없이).
3. 이미지 2개를 빌드해서 k3s에 넣는다. 태그는 커밋 해시다.
4. 논문, JudgeEval, 합성 논문을 `/data`에 둔다.
5. `.env`의 `LLM_API_KEY`로 Secret `llm-keys`를 만든다.
6. ConfigMap, Redis, judge 워커(2개)를 띄운다.

## 3. 실험

모든 명령은 `mini-paperbench` 폴더에서 실행한다.

| 하고 싶은 것 | 명령 |
| --- | --- |
| MOCK으로 20개 채점 (LLM 호출 없음) | `MOCK=1 scripts/k8s_run.sh judge m1 20` |
| 실제 judge로 채점 | `scripts/k8s_run.sh judge k1 77` |
| 합성 논문 제출물 채점 | `scripts/k8s_run.sh judge s1 23 --paper-dir data/synthetic/clipsign --submission-dir data/synthetic/clipsign/submissions/sub_subtle` |
| 워커 수 바꾸기 | `scripts/k8s_run.sh scale 4` |
| 장애 복구 확인 (채점 중 다른 터미널에서) | `scripts/k8s_run.sh kill-worker` |
| 진행 상황 | `scripts/k8s_run.sh status m1` |
| 에이전트 실행 | `scripts/k8s_run.sh agent a1` |

- run 이름은 매번 새로 정한다. 같은 이름은 다시 쓸 수 없다.
- 결과는 VM의 `/data/results/<run>.json`에 저장된다.

## 4. 결과 가져오기

```bash
scripts/collect.sh 사용자@VM주소     # 내 컴퓨터에서
scripts/collect.sh                  # VM 안에서
```

## 5. 끝나면

```bash
sudo systemctl stop k3s       # 클러스터 끄기 (다시 켤 때: sudo systemctl start k3s)
```

## EKS에서 실행하기 (쓰지 않을 때는 꺼 둔다)

같은 매니페스트를 Amazon EKS에도 올릴 수 있다. EKS 컨트롤 플레인은 시간당 요금이 붙고 멈출 수 없어서
(노드를 0대로 줄여도 계속 나간다) Learner Lab 세션이 끝난 뒤에도 크레딧이 나간다. 그래서 쓰지 않을 때는
노드를 지워 잠시 꺼 두거나(컨트롤 플레인 요금만 남는다) 클러스터까지 지우고, 필요할 때 스크립트로 다시 켠다.

```bash
# 내 PC(Git Bash)에서. AWS CLI 자격 증명은 Learner Lab의 AWS Details 값
K3S_SSH="ssh -i <키> ubuntu@<k3s 노드 주소>" scripts/eks_up.sh   # 만들기와 배포, 약 16분
scripts/eks_down.sh --pause                                      # 잠시 끄기: 노드와 LoadBalancer만 지운다
scripts/eks_down.sh                                              # 다 지우기, 약 11분 (--purge: ECR 저장소도 지운다)
```

- 클러스터 역할과 노드 역할 모두 LabRole을 쓴다. Learner Lab은 IAM 역할을 만들 수 없어서, 역할을 만드는 eksctl 대신 AWS CLI를 쓴다.
- 이미지: k3s 노드에 있는 이미지를 다시 빌드하지 않고 ECR(`paperbench/web`, `judge-worker`, `agent`)로 옮긴다.
- Job 템플릿: 이미지 주소만 ECR로 바꾼 템플릿을 ConfigMap `job-templates`로 `/app/k8s/jobs`에 덮어 쓴다. 앱 코드는 바꾸지 않는다.
- 외부 공개: `k8s/56-web-public.yaml`(Service type LoadBalancer). 시험 배포라 http만 연다.
- 운영 비밀과 데이터는 넣지 않는다: RDS 대신 `/data`의 SQLite, S3 없음, claude-bridge와 Claude 토큰 없음. 그래서 확인은 LLM을 부르지 않는 작업(예제 논문 + 기존 제출물 + 모의 채점)으로 한다.
- `/data`는 노드 디스크(hostPath)다. 노드 1대라 k3s와 같다. 운영으로 쓰려면 EBS CSI 드라이버의 PVC, 자기 도메인과 ACM 인증서(또는 지금처럼 Caddy와 고정 IP)가 필요하다.
- 확인 결과(2026-12-04): Kubernetes 1.37, 노드 1대(t3.large, Amazon Linux 2023). 모든 Pod가 ECR 이미지로 떴고, LoadBalancer 주소로 로그인해 합성 논문 예제(ClipSign-SGD, 기존 제출물, 모의 채점, 23개 항목)를 제출하자 27초 만에 완료됐다. orchestrator가 EKS에서 Job을 만들고 ECR 이미지로 실행하는 것도 확인했다.
- Windows에서 실행할 때: `kubectl.exe`는 `/dev/stdin`을 읽지 못하고 Git Bash는 `/`로 시작하는 인자를 Windows 경로로 바꾼다. 스크립트가 둘 다 처리한다.

## 구조

| 리소스 | 하는 일 |
| --- | --- |
| Namespace `paperbench` | 모든 것이 여기에 있다 |
| ConfigMap `llm-config` | 모델 이름, 주소, 제한값, MOCK 설정 |
| Secret `llm-keys` | API 키. 파일로 커밋하지 않는다 |
| Deployment+Service `redis` | 큐와 결과 저장소. AOF로 노드의 /var/lib/paperagent/redis에 1초마다 기록한다 |
| Deployment `judge-worker` | 워커. `RUN_ID`로 처리할 run을 정한다 |
| Job `task-generator`, `analyze`, `agent-run` | `k8s/jobs/`의 템플릿. `k8s_run.sh`가 채워서 실행한다 |

- 데이터는 노드의 `/data`(hostPath)에 있다. 노드가 1개라서 이렇게 해도 된다.
- 장애 복구는 로컬과 같다. Pod가 지워지면 그 Pod가 처리하던 작업은 `CLAIM_IDLE_SEC`(120초) 뒤 다른 워커가 가져간다.
- Redis Pod나 EC2가 다시 떠도 AOF에서 큐와 결과를 되살린다. 큐를 비우려면 Redis Pod를 내리고 /var/lib/paperagent/redis를 지운다.

## 웹 화면

`bootstrap.sh`가 웹(`k8s/40-web.yaml`)도 띄운다. 보안 그룹에 포트를 열지 않고 SSH 터널로 접속한다.

```bash
ssh -i <키> -L 8080:localhost:30080 ubuntu@<VM 주소>     # 내 컴퓨터에서
```

그다음 브라우저에서 http://localhost:8080 을 연다.

- 새 작업: 사용자는 논문(PDF 또는 `paper.md`)만 올린다. 채점 기준은 PaperAgent가 논문을 읽고 설계한다. 예제 논문(PaperBench 저자 기준)은 실험용 설정에서 고른다. `rubric_file`, `addendum_file`은 화면에 없고 API로 시험할 때만 쓴다.
- PDF를 올렸거나 `rubric.json`이 없으면 먼저 논문 준비 Job(`k8s/jobs/prepare.yaml`, `python -m agent.prepare`)이 돈다. PDF는 pymupdf4llm으로 markdown으로 바꾸고, 채점 기준은 LLM이 논문을 읽고 PaperBench 형식으로 만든다. 방법은 ConfigMap `llm-config`의 `RUBRIC_MODE`가 정한다: `deep`(기본, `agent/rubric_graph.py`, LangGraph로 초안 → 영역별 세분화 최대 3번 → 전체 검토, 호출 약 20회) 또는 `basic`(호출 1회, 20~40개).
- 같은 논문을 다시 올리면 전에 설계한 채점 기준을 다시 쓴다(결과를 비교할 수 있다). 같은 파일이면 바로 쓰고, 파일이 달라도
  (다시 받은 PDF, 학회 PDF와 arXiv PDF) 내용이 같은 판이거나 조금 고친 판이면 쓴다(`web/paper_match.py`: 글 서명 유사도 0.6
  이상 + 그 기준의 근거 문장 85% 이상이 이 글에 그대로 있음). 많이 고친 판, markdown과 PDF처럼 형식이 다른 파일은 대개 새로 설계한다. 자동 설계한 기준은 설계 방법(`RUBRIC_MODE`)이 지금과 같을 때만 다시 쓴다. PDF는 글로 바꾼 뒤에야 맞춰 볼 수 있어서,
  맞춰 볼 논문이 있으면 논문 준비 Job을 두 번(글로 바꾸기 → 없을 때만 채점 기준 설계) 돌린다.
- 웹이 Job을 차례로 만든다: 논문 준비(필요할 때), 에이전트(P1~P5), 작업 생성, 워커 배정(`RUN_ID`), 집계.
- 에이전트는 코드를 실행하지 않으므로 Code Development 항목만 검증한다.
- 작업 기록은 `/data/web/jobs/<id>/job.json`, 검증 결과는 `/data/results/<id>.json`에 있다.
- judge 워커는 한 번에 run 하나만 처리한다. 웹으로 작업을 돌리는 동안에는 `k8s_run.sh judge`를 같이 쓰지 않는다.
- 실험용 설정: 검증 항목 수 제한, 모의 채점(LLM 없이 무작위 점수), 기존 제출물로 코드 작성 건너뛰기.
