// PaperAgent 성능 시험(k6): 부하, 스트레스, 스파이크, 지속. 실행: perf/run_all.sh (서버에서)
//
// 가정한 사용 패턴(기본값): 한 반 약 40명, 가장 붐빌 때 20명이 동시에 쓰고 작업은 시간당 약 10개.
// 사용자 한 명(VU)의 행동: 로그인(처음 한 번) → 작업 목록 → 작업 하나 열기 → 진행 화면을 3초마다 3번 갱신
//   → 가끔 새 작업 화면(20%)과 통계(10%) → 3~8초 쉰다.
// 작업 제출: 관리자 계정으로 예제 논문을 '모의 채점'(LLM을 부르지 않는다) + 기존 제출물로 낸다. 큐·워커·쿠버네티스 Job은
//   실제와 같이 돌고 LLM만 빠진다(LLM은 구독 한도 때문에 부하 시험을 할 수 없어 따로 적는다).
// 합격 기준: 화면 요청 p95 < 500 ms, 실패율 < 1%. 작업은 모두 끝나야 한다(run_all.sh가 확인).
import http from 'k6/http';
import { check, sleep } from 'k6';
import { Counter } from 'k6/metrics';

const BASE = __ENV.BASE || 'http://127.0.0.1:30080';
const TEST = __ENV.TEST || 'load';
const SOAK = __ENV.SOAK || '2h';
const PAPERS = ['1957_fatigued_perceptron', '1974_core_nn', '2000_dotcomboost', 'clipsign', 'minecraft_steve', 'procrastigd'];
const SUBS = ['sub_correct', 'sub_partial', 'sub_subtle', 'sub_wrong_method'];
const jobsSubmitted = new Counter('jobs_submitted');
const jobsRejected = new Counter('jobs_rejected');

const SCENARIOS = {
  // 예상 최대(20명)를 유지
  load: {
    browse: { executor: 'ramping-vus', startVUs: 0, exec: 'browse',
      stages: [{ duration: '2m', target: 20 }, { duration: '16m', target: 20 }, { duration: '2m', target: 0 }] },
    submit: { executor: 'constant-arrival-rate', exec: 'submit', rate: 10, timeUnit: '1h', duration: '20m',
      preAllocatedVUs: 2, maxVUs: 4 },
  },
  // 평소를 넘어 단계적으로 늘리고(10→20→50→100→200명, 작업 시간당 10→240개) 다시 10명으로 내려 회복을 본다
  stress: {
    browse: { executor: 'ramping-vus', startVUs: 0, exec: 'browse',
      stages: [
        { duration: '1m', target: 10 }, { duration: '3m', target: 10 },
        { duration: '1m', target: 20 }, { duration: '3m', target: 20 },
        { duration: '1m', target: 50 }, { duration: '3m', target: 50 },
        { duration: '1m', target: 100 }, { duration: '3m', target: 100 },
        { duration: '1m', target: 200 }, { duration: '3m', target: 200 },
        { duration: '1m', target: 10 }, { duration: '4m', target: 10 }] },
    submit: { executor: 'ramping-arrival-rate', exec: 'submit', startRate: 10, timeUnit: '1h',
      preAllocatedVUs: 4, maxVUs: 20,
      stages: [{ duration: '4m', target: 10 }, { duration: '4m', target: 30 }, { duration: '4m', target: 60 },
        { duration: '4m', target: 120 }, { duration: '4m', target: 240 }, { duration: '5m', target: 10 }] },
  },
  // 5명에서 10초 만에 100명으로 급증, 2분 유지 후 다시 5명. 급증하는 순간 작업 30개를 한꺼번에 낸다
  spike: {
    browse: { executor: 'ramping-vus', startVUs: 5, exec: 'browse',
      stages: [{ duration: '3m', target: 5 }, { duration: '10s', target: 100 }, { duration: '2m', target: 100 },
        { duration: '10s', target: 5 }, { duration: '5m', target: 5 }] },
    burst: { executor: 'shared-iterations', exec: 'submit', vus: 30, iterations: 30, startTime: '3m', maxDuration: '2m' },
  },
  // 10명과 시간당 작업 10개를 오래 유지(기본 2시간)
  soak: {
    browse: { executor: 'constant-vus', exec: 'browse', vus: 10, duration: SOAK },
    submit: { executor: 'constant-arrival-rate', exec: 'submit', rate: 10, timeUnit: '1h', duration: SOAK,
      preAllocatedVUs: 2, maxVUs: 4 },
  },
  // 스크립트 확인용(1분)
  dry: {
    browse: { executor: 'constant-vus', exec: 'browse', vus: 3, duration: '1m' },
    submit: { executor: 'shared-iterations', exec: 'submit', vus: 1, iterations: 2, maxDuration: '1m' },
  },
};

export const options = {
  scenarios: SCENARIOS[TEST],
  thresholds: {
    'http_req_failed{kind:page}': ['rate<0.01'],
    'http_req_duration{kind:page}': ['p(95)<500'],
    'checks{kind:page}': ['rate>0.99'],  // 200이어도 로그인 화면으로 돌려보내졌으면 실패로 센다
  },
  noCookiesReset: true,  // 로그인 쿠키를 반복마다 지우지 않는다(사람처럼 한 번 로그인하고 계속 쓴다)
  summaryTrendStats: ['avg', 'min', 'med', 'p(90)', 'p(95)', 'p(99)', 'max'],
  discardResponseBodies: false,
};

const HEADERS = { Origin: BASE };  // 웹은 같은 출처(Origin)에서 온 POST만 받는다

function login() {
  const res = http.post(`${BASE}/login`, { username: __ENV.ADMIN_USERNAME, password: __ENV.ADMIN_PASSWORD, next: '/' },
    { headers: HEADERS, tags: { name: 'login', kind: 'login' } });
  const ok = res.status === 200 && !(res.url || '').includes('/login');
  check(res, { 'login ok': () => ok }, { kind: 'login' });
  return ok;
}

// VU마다 따로(모듈 변수는 VU별로 있다). 로그인이 실패했거나(예: 서버 재시작 중) 로그인 화면으로 돌려보내지면
// 다음 반복에서 다시 로그인한다. 한 번 실패한 VU가 시험 끝까지 실패만 세지 않게 한다
let loggedIn = false;

function page(path, name) {
  const res = http.get(`${BASE}${path}`, { tags: { name, kind: 'page' } });
  const ok = res.status === 200 && !(res.url || '').includes('/login');
  check(res, { [`${name} 200`]: () => ok }, { kind: 'page' });
  if (res.url && res.url.includes('/login')) loggedIn = false;
  return res;
}

export function setup() {
  login();
  const html = http.get(`${BASE}/`).body || '';
  const ids = [...new Set([...html.matchAll(/\/jobs\/(w[0-9a-f]{6})/g)].map((m) => m[1]))];
  if (!ids.length) throw new Error('no jobs to open; create one job first');
  return { ids };
}

export function browse(data) {
  if (!loggedIn) loggedIn = login();
  const id = data.ids[Math.floor(Math.random() * data.ids.length)];
  page('/', 'list');
  sleep(2 + Math.random() * 3);
  page(`/jobs/${id}`, 'job');
  for (let i = 0; i < 3; i++) { sleep(3); page(`/jobs/${id}/live`, 'live'); }
  if (Math.random() < 0.2) page('/new', 'new');
  if (Math.random() < 0.1) page('/stats', 'stats');
  sleep(3 + Math.random() * 5);
}

export function submit() {
  if (!loggedIn) loggedIn = login();
  const p = PAPERS[Math.floor(Math.random() * PAPERS.length)];
  const s = SUBS[Math.floor(Math.random() * SUBS.length)];
  const res = http.post(`${BASE}/jobs`, { library_key: `synthetic/${p}`, mock: '1',
    skip_submission: `data/synthetic/${p}/submissions/${s}` }, { headers: HEADERS, tags: { name: 'submit', kind: 'submit' } });
  const ok = res.status === 200 && /\/jobs\/w[0-9a-f]{6}/.test(res.url);
  check(res, { 'job created': () => ok }, { kind: 'submit' });
  if (res.url && res.url.includes('/login')) loggedIn = false;
  if (ok) jobsSubmitted.add(1); else jobsRejected.add(1);
}
