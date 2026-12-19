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
- `/data`는 노드 디스크다(시험 배포라 EFS를 붙이지 않았다). k3s 운영 구성은 아래 'AWS에서 노드 여러 대로 실행하기'처럼 EFS를 쓴다.
- 확인 결과(2026-12-04): Kubernetes 1.37, 노드 1대(t3.large, Amazon Linux 2023). 모든 Pod가 ECR 이미지로 떴고, LoadBalancer 주소로 로그인해 합성 논문 예제(ClipSign-SGD, 기존 제출물, 모의 채점, 23개 항목)를 제출하자 27초 만에 완료됐다. orchestrator가 EKS에서 Job을 만들고 ECR 이미지로 실행하는 것도 확인했다.
- Windows에서 실행할 때: `kubectl.exe`는 `/dev/stdin`을 읽지 못하고 Git Bash는 `/`로 시작하는 인자를 Windows 경로로 바꾼다. 스크립트가 둘 다 처리한다.

## AWS에서 노드 여러 대로 실행하기 (EFS + ECR + Network Load Balancer)

클라우드컴퓨팅 14장(EFS로 웹 서버 파일 공유)과 15장(Elastic Load Balancing)을 k3s에 적용한 구성이다.

```
인터넷 ─ Elastic IP ─ Network Load Balancer (TCP 80/443, 교차 영역 분산, 대상 그룹 health check)
                         ├─ 노드 1, us-east-1a (k3s 서버): Caddy, 웹, judge 워커, Job, Redis, 오케스트레이터
                         └─ 노드 2, us-east-1b (k3s 에이전트): Caddy, 웹, judge 워커, Job, claude-bridge
공유: Amazon EFS(/data, Caddy 인증서) · Amazon ECR(이미지) · RDS(DB) · S3(보관, 백업)
```

- 저장소: 모든 Pod가 PVC `paperagent-data`를 쓴다. `.env`에 `EFS_ID`가 있으면 EFS CSI driver가 EFS를 마운트하고
  (`k8s/15-storage-efs.yaml`), 없으면 bootstrap.sh를 돌린 노드의 디스크를 쓰고 그 노드에 묶는다(`k8s/15-storage-local.yaml`, 학교 서버).
- 이미지: `.env`에 `IMAGE_REGISTRY`가 있으면 bootstrap.sh가 ECR에 올리고 모든 Pod와 Job이 거기서 받는다. 노드의 kubelet은
  `scripts/ecr_credential_provider.sh`가 설치한 ecr-credential-provider로 노드의 IAM 역할(LabRole)을 써서 로그인한다(토큰을 파일에 두지 않는다).
  노드가 2대 이상인데 `IMAGE_REGISTRY`가 없으면 bootstrap.sh가 멈춘다.
- 로드 밸런서: ALB는 HTTPS에 도메인과 ACM 인증서가 필요해서, Elastic IP를 붙일 수 있는 NLB(L4)를 쓴다. HTTPS는 노드마다 뜬
  Caddy가 EFS의 같은 인증서로 푼다. 공개 주소(`https://<IP>.sslip.io`)는 그대로다. 클라이언트 IP는 그대로 넘어간다(로그인 잠금).
- 노드 디스크에 남는 것: Redis(AOF는 쓰기가 잦아 EFS에 두지 않는다)와 Hermes는 라벨 `paperagent/primary=true`(bootstrap.sh를 돌린 노드)에 묶인다.
- 나눠 놓기: 웹과 Caddy는 노드마다 반드시 하나씩(DoNotSchedule), judge 워커는 되도록 고르게 둔다. 노드가 내려갔다 돌아오면
  스케줄러는 옮겨 간 Pod를 되돌리지 않으므로, descheduler(`k8s/addons/descheduler-v0.37.0.yaml`, 5분마다)가 규칙을 어긴 Pod만 내보내 다시 나눈다.
- 장애 시험(2026-12-10, 노드 2의 k3s와 컨테이너를 모두 멈춤, 0.5초마다 요청): 400개 중 392개 성공. 실패 8개는 멈춘 뒤 18~42초 사이
  (NLB health check가 노드를 빼기 전 시간 초과 4개, 웹 Pod 목록이 갱신되기 전 502 4개). 그 뒤 8분 동안 모두 성공.
  다시 나누는 동안(descheduler가 Pod 5개 이동) 요청 200개는 모두 성공했다.
- 아직 한 곳에만 있는 것: k3s 서버(컨트롤 플레인), CoreDNS, Redis, 오케스트레이터가 노드 1에 있다. 노드 2가 내려가면 NLB health check가
  20초 안에 빼고 Pod가 노드 1로 옮겨 가므로 서비스는 계속된다(그 사이 일부 요청은 실패할 수 있다). 노드 1이 내려가면 노드 2의 Caddy가
  이름(web)을 찾지 못하므로 서비스가 멈춘다. 이것까지 없애려면 k3s 서버 3대(또는 2대 + 외부 datastore RDS), CoreDNS 2개, ElastiCache가 필요하다.
  그래서 장애 시연은 노드 2를 멈춰서 한다.

만들기(내 PC, Git Bash):

```bash
scripts/aws_ha.sh ecr       # ECR 저장소 → IMAGE_REGISTRY=... 를 .env에
scripts/aws_ha.sh efs       # EFS, 보안 그룹 paperagent-efs, AZ마다 탑재 대상 → EFS_ID=... 를 .env에
# (노드 1에 이미 데이터가 있으면 아래 'EFS로 옮기기')
scripts/aws_ha.sh node      # us-east-1b에 노드 2를 만들어 클러스터에 붙인다
# 노드 1에서: scripts/bootstrap.sh
scripts/aws_ha.sh nlb       # NLB를 만들고 노드 1의 Elastic IP를 NLB로 옮긴다(2~3분 끊김, 노드 1의 SSH 주소가 바뀐다)
scripts/aws_ha.sh status    # 노드, EFS, 대상 그룹 상태
```

EFS로 옮기기(노드 디스크의 /data가 이미 있을 때, 노드 1에서 한 번):

```bash
K="sudo k3s kubectl -n paperbench"
$K get jobs                                    # 돌고 있는 Job이 없는지 확인
$K scale deploy/web deploy/orchestrator deploy/judge-worker deploy/caddy --replicas=0
EFS=<EFS_ID>.efs.us-east-1.amazonaws.com; OPTS=nfsvers=4.1,rsize=1048576,wsize=1048576,hard,timeo=600,retrans=2,noresvport
sudo apt-get install -y nfs-common && sudo mkdir -p /mnt/paperagent-efs
sudo mount -t nfs4 -o $OPTS $EFS:/ /mnt/paperagent-efs && sudo mkdir -p /mnt/paperagent-efs/data /mnt/paperagent-efs/caddy
sudo rsync -aHAX /data/ /mnt/paperagent-efs/data/ && sudo rsync -aHAX /var/lib/paperagent/caddy/ /mnt/paperagent-efs/caddy/
sudo umount /mnt/paperagent-efs && sudo mv /data /data.local-$(date +%Y%m%d)   # 되돌릴 때를 위해 남겨 둔다
$K delete pvc paperagent-data paperagent-caddy --ignore-not-found; sudo k3s kubectl delete pv paperagent-data paperagent-caddy --ignore-not-found
scripts/bootstrap.sh                           # /data를 EFS로 마운트하고 PV를 EFS로 만든 뒤 모두 다시 띄운다
```

## judge 워커 자동 확장 (KEDA)

워커 수를 6개로 고정하지 않고, 큐에 남은 일만큼 1~8개 사이에서 자동으로 바꾼다.

```
웹 /api/queue/backlog ──(10초마다)── KEDA ──→ HPA ──→ judge-worker replicas
```

- 남은 일 = 모든 작업의 "아직 안 가져간 메시지 + 가져갔지만 ACK 안 된 메시지"(`judge/backlog.py`).
  run마다 스트림 이름이 달라서 KEDA의 redis-streams 스케일러 대신 metrics-api 스케일러로 웹에 묻는다.
- 목표: 워커 1개당 남은 일 5개(바꿀 수 있다). 최소 1개, 최대 8개. 조회가 3번 실패하면 6개로 둔다.
- 인증: 웹의 서비스 토큰(Secret `web-secrets`의 `SERVICE_TOKEN`)을 Bearer로 보낸다. `.env`에 `SERVICE_TOKEN`이 있어야 한다.

```bash
scripts/keda.sh on        # KEDA 설치(처음 한 번) + 자동 확장 켜기. 웹 이미지가 이 커밋 이후여야 한다
scripts/keda.sh watch     # 남은 일과 워커 수를 5초마다 본다(시연용)
scripts/keda.sh off       # 끄고 워커 6개로 고정
```

시연: `scripts/keda.sh watch`를 켜 두고 관리 > 자동 확장에서 **일 몰아넣기**로 200~400개를 넣는다(목표가 워커당 5개라
예제 논문 몇 개로는 남은 일이 적어 워커가 거의 늘지 않는다). 남은 일이 늘면 15초 안에 워커가 늘고, 다 끝나면
2분 지켜본 뒤 1분에 2개씩 1개까지 줄어든다(8개 → 1개 약 5분). `cooldownPeriod`는 0개로 줄일 때만 쓰여 지금은 효과가 없다.
Claude 사용 한도로 쉬는 중에도 모의 채점(부하 시험)은 돈다. 그동안 실제 채점의 남은 일은 워커 수에 넣지 않는다.
`scripts/keda.sh status`의 "KEDA 조회: Ready=True"로 KEDA가 웹 API를 실제로 읽는지 본다. 켜 둔 동안 `k8s_run.sh scale`은 HPA가 곧 되돌린다.

화면으로 보기: 관리 > 자동 확장(`/admin/scaling`). 남은 일과 워커 수를 같은 시간축의 그래프 두 개로 3초마다 그린다.
같은 화면의 시연 버튼:

- **일 몰아넣기**: 모의 채점 항목 n개(최대 1000)를 `loadtest-*` run으로 넣는다. LLM을 부르지 않아 한도와 비용이 들지 않는다.
- **워커 하나 죽이기**: judge 워커 Pod 하나를 grace 0으로 지운다. 그 Pod가 가져간 항목은 "멈춘 일"로 보이다가
  `MOCK_CLAIM_IDLE_SEC`(기본 30초) 뒤 다른 워커가 XAUTOCLAIM으로 가져간다. 실제 채점 항목은 `CLAIM_IDLE_SEC`(ConfigMap 900초) 뒤다.
  웹 Role에 pods delete 권한이 필요하다(40-web.yaml). 이 권한은 라벨로 좁힐 수 없어 네임스페이스의 모든 Pod에 걸린다.
  코드는 `app=judge-worker` Pod만 지운다.
- **시험 멈추기**: 남은 `loadtest-*` run을 중단한다. 실제 작업은 건드리지 않는다.

## 구조

| 리소스 | 하는 일 |
| --- | --- |
| Namespace `paperbench` | 모든 것이 여기에 있다 |
| ConfigMap `llm-config` | 모델 이름, 주소, 제한값, MOCK 설정 |
| Secret `llm-keys` | API 키. 파일로 커밋하지 않는다 |
| PV+PVC `paperagent-data`, `paperagent-caddy` | 데이터와 Caddy 인증서. EFS(AWS) 또는 노드 디스크(`k8s/15-storage-*.yaml`) |
| Deployment+Service `redis` | 큐와 결과 저장소. AOF로 노드 1(라벨 `paperagent/primary=true`)의 /var/lib/paperagent/redis에 1초마다 기록한다 |
| Deployment `judge-worker` | 워커. `RUN_ID`로 처리할 run을 정한다 |
| Job `task-generator`, `analyze`, `agent-run` | `k8s/jobs/`의 템플릿. `k8s_run.sh`가 채워서 실행한다 |

- 데이터는 PVC `paperagent-data`에 있다. AWS는 EFS라서 어느 노드의 Pod든 같은 데이터를 보고, 학교 서버는 노드 디스크의 `/data`다.
- 장애 복구는 로컬과 같다. Pod가 갑자기 죽으면 그 Pod가 처리하던 작업은 `CLAIM_IDLE_SEC`(ConfigMap 900초, 모의 채점은 30초) 뒤 다른 워커가 가져간다.
  KEDA가 줄이거나 배포로 Pod를 바꿀 때(SIGTERM)는 워커가 지금 항목을 끝내고 ACK한 뒤 나간다(`terminationGracePeriodSeconds: 660`).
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
