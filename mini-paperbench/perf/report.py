"""성능 시험 결과(run_all.sh가 남긴 폴더)로 보고서(REPORT.md), 그림, 요약(summary.json)을 만든다.

사용: python perf/report.py <결과 폴더> <보고서 폴더> --server "<서버 설명>"
필요: matplotlib. 한글 글꼴(NanumGothic 등)이 있으면 그림에 한글을 쓴다.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import math
import statistics as st
from collections import defaultdict
from pathlib import Path

SLO_P95_MS = 500.0
SLO_FAIL = 0.01
TEST_NAMES = {"load": "부하", "stress": "스트레스", "spike": "스파이크", "soak": "지속"}
TEST_ORDER = ["load", "stress", "spike", "soak"]


# ---------------------------------------------------------------- 읽기

def read_k6(path: Path) -> dict:
    """요청별 지연(ms), 실패, 체크, VU 수를 시각과 함께 읽는다."""
    lat, fail, chk, vus = [], [], [], []
    with gzip.open(path, "rt", newline="") as f:
        for r in csv.DictReader(f):
            m, t = r["metric_name"], float(r["timestamp"])
            tags = r.get("extra_tags") or ""
            kind = next((x.split("=", 1)[1] for x in tags.split("&") if x.startswith("kind=")), "")
            if m == "http_req_duration":
                lat.append((t, float(r["metric_value"]), r["name"], kind))
            elif m == "http_req_failed":
                fail.append((t, float(r["metric_value"]), kind))
            elif m == "checks":
                chk.append((t, float(r["metric_value"]), kind))
            elif m == "vus":
                vus.append((t, float(r["metric_value"])))
    return {"lat": lat, "fail": fail, "chk": chk, "vus": vus}


def read_monitor(path: Path) -> list[dict]:
    rows = []
    with path.open(newline="") as f:
        for r in csv.DictReader(f):
            rows.append({k: (float(v) if v not in ("", None) else None) for k, v in r.items()})
    return rows


def pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    k = (len(v) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def slope_per_hour(rows: list[dict], key: str) -> float | None:
    pts = [(r["t"], r[key]) for r in rows if r.get(key) is not None]
    if len(pts) < 3:
        return None
    t0 = pts[0][0]
    xs = [(t - t0) / 3600 for t, _ in pts]
    ys = [y for _, y in pts]
    mx, my = st.mean(xs), st.mean(ys)
    den = sum((x - mx) ** 2 for x in xs)
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den if den else None


# ---------------------------------------------------------------- 분석

def page_stats(k6: dict, t_from: float | None = None, t_to: float | None = None) -> dict:
    def inside(t):
        return (t_from is None or t >= t_from) and (t_to is None or t < t_to)
    lat = [v for t, v, _, kind in k6["lat"] if kind == "page" and inside(t)]
    fails = [v for t, v, kind in k6["fail"] if kind == "page" and inside(t)]
    checks = [v for t, v, kind in k6["chk"] if kind == "page" and inside(t)]
    bad = (sum(fails) + sum(1 for c in checks if c == 0))
    n = len(fails)
    return {"requests": n, "avg": st.mean(lat) if lat else None, "p50": pct(lat, .5), "p95": pct(lat, .95),
            "p99": pct(lat, .99), "max": max(lat) if lat else None,
            "fail_rate": (sum(fails) / n) if n else None,
            "check_fail_rate": (sum(1 for c in checks if c == 0) / len(checks)) if checks else None,
            "bad_rate": bad / n if n else None}


def per_endpoint(k6: dict) -> dict:
    by = defaultdict(list)
    for _, v, name, kind in k6["lat"]:
        if kind:  # 시험 준비(setup) 요청은 뺀다
            by[name].append(v)
    return {n: {"count": len(v), "p50": pct(v, .5), "p95": pct(v, .95), "max": max(v)} for n, v in sorted(by.items())}


def windows(k6: dict, mon: list[dict], start: float, end: float, step: float) -> list[dict]:
    out = []
    t = start
    while t < end:
        lat = [v for tt, v, _, kind in k6["lat"] if kind == "page" and t <= tt < t + step]
        fails = [v for tt, v, kind in k6["fail"] if kind == "page" and t <= tt < t + step]
        chks = [v for tt, v, kind in k6["chk"] if kind == "page" and t <= tt < t + step]
        vus = [v for tt, v in k6["vus"] if t <= tt < t + step]
        m = [r for r in mon if t <= r["t"] < t + step]
        bad = sum(fails) + sum(1 for c in chks if c == 0)
        out.append({"t": (t - start) / 60, "rps": len(fails) / step, "p50": pct(lat, .5), "p95": pct(lat, .95),
                    "bad_pct": 100 * bad / len(fails) if fails else None, "vus": max(vus) if vus else None,
                    "node_cpu": max((r["node_cpu_pct"] for r in m if r.get("node_cpu_pct") is not None), default=None),
                    "web_cpu": max((r["web_cpu_m"] for r in m if r.get("web_cpu_m") is not None), default=None),
                    "rss": max((r["web_rss_mb"] for r in m if r.get("web_rss_mb") is not None), default=None),
                    "waiting": max((r["jobs_waiting"] for r in m if r.get("jobs_waiting") is not None), default=None),
                    "judging": max((r["jobs_judging"] for r in m if r.get("jobs_judging") is not None), default=None)})
        t += step
    return out


def job_stats(jobs: list[dict]) -> dict:
    wait = [j["judge_started_at"] - j["created_at"] for j in jobs if j.get("judge_started_at")]
    turn = [j["finished_at"] - j["created_at"] for j in jobs if j.get("finished_at")]
    status = defaultdict(int)
    for j in jobs:
        status[j["status"]] += 1
    return {"submitted": len(jobs), "status": dict(status), "wait_p50": pct(wait, .5), "wait_p95": pct(wait, .95),
            "wait_max": max(wait) if wait else None, "turn_p50": pct(turn, .5), "turn_p95": pct(turn, .95),
            "turn_max": max(turn) if turn else None, "items": sum(j.get("judged") or 0 for j in jobs)}


def resource_stats(mon: list[dict]) -> dict:
    def col(k):
        return [r[k] for r in mon if r.get(k) is not None]
    first, last = (mon[0], mon[-1]) if mon else ({}, {})
    return {"node_cpu_max": max(col("node_cpu_pct"), default=None), "node_cpu_avg": st.mean(col("node_cpu_pct")) if col("node_cpu_pct") else None,
            "node_mem_max": max(col("node_mem_pct"), default=None), "web_cpu_max_m": max(col("web_cpu_m"), default=None),
            "web_rss_start": first.get("web_rss_mb"), "web_rss_end": last.get("web_rss_mb"), "web_rss_max": max(col("web_rss_mb"), default=None),
            "web_fds_start": first.get("web_fds"), "web_fds_end": last.get("web_fds"), "web_threads_max": max(col("web_threads"), default=None),
            "redis_start": first.get("redis_used_mb"), "redis_end": last.get("redis_used_mb"),
            "restarts": (last.get("pod_restarts") or 0) - (first.get("pod_restarts") or 0),
            "waiting_max": max(col("jobs_waiting"), default=None), "judging_max": max(col("jobs_judging"), default=None),
            "db_conns_max": max(col("db_conns"), default=None)}


def stress_levels(k6: dict) -> list[dict]:
    """VU 수가 단계(10, 20, 50, 100, 200)에 머문 동안의 지연과 실패. 마지막 10명 구간은 회복."""
    levels = [10, 20, 50, 100, 200]
    vus = sorted(k6["vus"])
    if not vus:
        return []
    peak_t = max(vus, key=lambda x: x[1])[0]
    segs: dict[tuple, list[float]] = defaultdict(list)
    for t, v in vus:
        near = min(levels, key=lambda lv: abs(lv - v))
        if abs(near - v) <= max(1, 0.05 * near):
            segs[(near, "회복" if t > peak_t and near == 10 else "")].append(t)
    out = []
    for (lv, tag), ts in sorted(segs.items(), key=lambda x: (x[0][1] != "", x[0][0])):
        if len(ts) < 30:
            continue
        s = page_stats(k6, min(ts), max(ts) + 1)
        s.update(level=lv, tag=tag, seconds=len(ts), rps=s["requests"] / max(1, len(ts)))
        out.append(s)
    return out


# ---------------------------------------------------------------- 그림

def chart(name: str, ws: list[dict], out: Path, title: str, mon: list[dict], start: float, soak: bool = False) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager
    for fam in ("NanumGothic", "Malgun Gothic", "Noto Sans CJK KR"):
        if any(fam in f.name for f in font_manager.fontManager.ttflist):
            plt.rcParams["font.family"] = fam
            break
    plt.rcParams["axes.unicode_minus"] = False
    n = 5 if soak else 4
    fig, ax = plt.subplots(n, 1, figsize=(10, 2.3 * n), sharex=True)
    x = [w["t"] for w in ws]
    ax[0].plot(x, [w["vus"] for w in ws], color="#1f6f5c", label="가상 사용자(VU)")
    ax0b = ax[0].twinx()
    ax0b.plot(x, [w["rps"] for w in ws], color="#c0782a", alpha=.8, label="요청/초")
    ax[0].set_ylabel("VU")
    ax0b.set_ylabel("요청/초")
    ax[0].legend(loc="upper left", fontsize=8)
    ax0b.legend(loc="upper right", fontsize=8)
    ax[1].plot(x, [w["p50"] for w in ws], label="p50", color="#5a8fd6")
    ax[1].plot(x, [w["p95"] for w in ws], label="p95", color="#c03a2b")
    ax[1].axhline(SLO_P95_MS, ls="--", color="gray", lw=1, label="기준 500 ms")
    ax[1].set_ylabel("화면 지연(ms)")
    ax[1].legend(fontsize=8)
    ax[2].plot(x, [w["bad_pct"] for w in ws], color="#c03a2b")
    ax[2].axhline(100 * SLO_FAIL, ls="--", color="gray", lw=1)
    ax[2].set_ylabel("실패(%)")
    mx = [(r["t"] - start) / 60 for r in mon]  # 자원은 표본(15초 안팎)마다 그대로 그린다
    ax[3].plot(mx, [r.get("node_cpu_pct") for r in mon], label="노드 CPU(%)", color="#1f6f5c")
    ax[3].plot(mx, [(r.get("web_cpu_m") or 0) / 10 for r in mon], label="웹 CPU(1코어 대비 %)", color="#5a8fd6")
    ax3b = ax[3].twinx()
    ax3b.plot(mx, [r.get("jobs_waiting") for r in mon], color="#c0782a", ls=":", label="대기 작업")
    ax3b.plot(mx, [r.get("jobs_judging") for r in mon], color="#7a4fb0", ls=":", label="검증 중 작업")
    ax[3].set_ylabel("CPU")
    ax3b.set_ylabel("작업 수")
    ax[3].legend(loc="upper left", fontsize=8)
    ax3b.legend(loc="upper right", fontsize=8)
    if soak:
        ax[4].plot(mx, [r.get("web_rss_mb") for r in mon], label="웹 RSS(MB)", color="#1f6f5c")
        ax[4].plot(mx, [r.get("redis_used_mb") for r in mon], label="Redis(MB)", color="#c0782a")
        ax4b = ax[4].twinx()
        ax4b.plot(mx, [r.get("web_fds") for r in mon], label="웹 열린 파일", color="#7a4fb0", ls=":")
        ax[4].set_ylabel("MB")
        ax4b.set_ylabel("파일 수")
        ax[4].legend(loc="upper left", fontsize=8)
        ax4b.legend(loc="upper right", fontsize=8)
    ax[-1].set_xlabel("시작 후 경과(분)")
    fig.suptitle(title)
    fig.tight_layout()
    fig.savefig(out, dpi=110)
    plt.close(fig)


# ---------------------------------------------------------------- 보고서

def fms(v: float | None) -> str:
    return "-" if v is None else f"{v:,.0f} ms" if v >= 10 else f"{v:.1f} ms"


def fpct(v: float | None) -> str:
    return "-" if v is None else f"{100 * v:.2f}%"


def fsec(v: float | None) -> str:
    return "-" if v is None else (f"{v / 60:.1f}분" if v >= 120 else f"{v:.0f}초")


def fnum(v, digits=0) -> str:
    return "-" if v is None else f"{v:,.{digits}f}"


def analyze(d: Path, name: str, img_dir: Path) -> dict:
    times = json.loads((d / "times.json").read_text())
    k6 = read_k6(d / "k6.csv.gz")
    mon = read_monitor(d / "monitor.csv") if (d / "monitor.csv").exists() else []
    jobs = json.loads((d / "jobs.json").read_text()) if (d / "jobs.json").exists() else []
    start = min((t for t, *_ in k6["lat"]), default=times["start"])
    end = max((t for t, *_ in k6["lat"]), default=times["k6_end"])
    step = 120 if name == "soak" else 30
    ws = windows(k6, mon, start, end + 1, step)
    res = {"name": name, "duration_min": (end - start) / 60, "page": page_stats(k6), "endpoints": per_endpoint(k6),
           "jobs": job_stats(jobs), "resources": resource_stats(mon), "drain_sec": times["drained"] - times["k6_end"],
           "max_vus": max((v for _, v in k6["vus"]), default=None),
           "avg_rps": len([1 for *_, kind in k6["fail"] if kind == "page"]) / max(1, end - start)}
    if name == "stress":
        res["levels"] = stress_levels(k6)
    if name == "spike":
        t_spike = start + 180
        t_down = start + 180 + 10 + 120 + 10
        res["phases"] = {"before": page_stats(k6, start, t_spike), "spike": page_stats(k6, t_spike, t_down),
                         "after": page_stats(k6, t_down, end + 1)}
        base = res["phases"]["before"]["p95"] or 0
        rec = None
        for w in ws:
            if w["t"] * 60 + start >= t_down and w["p95"] is not None and w["p95"] <= max(1.5 * base, base + 20):
                rec = w["t"] * 60 + start - t_down
                break
        res["recovery_sec"] = rec
        burst = [j for j in jobs if t_spike - 5 <= j["created_at"] <= t_spike + 130]
        if burst:
            res["burst_jobs"] = len(burst)
            res["burst_drain_sec"] = max((j.get("finished_at") or 0) for j in burst) - min(j["created_at"] for j in burst)
    if name == "soak":
        res["trend_per_hour"] = {k: slope_per_hour(mon, k) for k in ("web_rss_mb", "web_fds", "web_threads", "redis_used_mb", "disk_used_gb")}
        res["first_15m"] = page_stats(k6, start, start + 900)
        res["last_15m"] = page_stats(k6, end - 900, end + 1)
    res["slo"] = {"p95": (res["page"]["p95"] or 0) < SLO_P95_MS, "fail": (res["page"]["bad_rate"] or 0) < SLO_FAIL,
                  "jobs": res["jobs"]["status"].get("done", 0) == res["jobs"]["submitted"],
                  "restarts": (res["resources"]["restarts"] or 0) == 0}
    chart(name, ws, img_dir / f"{name}.png", f"{TEST_NAMES[name]} 시험", mon, start, soak=name == "soak")
    return res


def write_report(results: dict, out: Path, server: str, run_at: str) -> None:
    ok = lambda b: "통과" if b else "**미달**"  # noqa: E731
    L = [f"# PaperAgent 성능 시험 결과 ({server})", "",
         f"- 시험 날짜: {run_at}",
         f"- 대상: {server}",
         "- 도구: k6(가상 사용자), perf/monitor.py(서버 자원 15초마다), 스크립트는 `perf/`",
         "- 가정한 사용 패턴: 한 반 약 40명, 가장 붐빌 때 20명 동시 사용, 작업 시간당 약 10개",
         "- 사용자 행동: 로그인 → 작업 목록 → 작업 열기 → 진행 화면 3초마다 3번 갱신 → 가끔 새 작업(20%)·통계(10%) → 3~8초 쉼",
         "- 작업: 예제 논문을 모의 채점(LLM 없음, 항목당 3초)으로 낸다. 큐, judge 워커, 쿠버네티스 Job은 실제와 같이 돈다",
         f"- 합격 기준: 화면 요청 p95 < {SLO_P95_MS:.0f} ms, 실패(오류 응답 + 로그인 화면으로 돌려보내짐) < {100 * SLO_FAIL:.0f}%, "
         "낸 작업이 모두 끝남, Pod 재시작 0", ""]
    L += ["## 요약", "", "| 시험 | 입력 패턴 | 최대 VU | 화면 요청 | p95 | 실패 | 작업(끝/낸) | Pod 재시작 | 판정 |",
          "|---|---|---|---|---|---|---|---|---|"]
    patterns = {"load": "20명 유지 18분 + 작업 시간당 10개", "stress": "10→20→50→100→200명(3분씩), 작업 시간당 10→240개, 다시 10명",
                "spike": "5명 → 10초 만에 100명, 2분 유지, 다시 5명 + 작업 30개 한꺼번에", "soak": "10명 + 작업 시간당 10개를 오래 유지"}
    for name in TEST_ORDER:
        r = results.get(name)
        if not r:
            continue
        p, j, s = r["page"], r["jobs"], r["slo"]
        verdict = "통과" if all(s.values()) else "미달: " + ", ".join(k for k, v in s.items() if not v)
        L.append(f"| {TEST_NAMES[name]} | {patterns[name]} ({r['duration_min']:.0f}분) | {fnum(r['max_vus'])} | {fnum(p['requests'])} | "
                 f"{fms(p['p95'])} | {fpct(p['bad_rate'])} | {j['status'].get('done', 0)}/{j['submitted']} | {fnum(r['resources']['restarts'])} | {verdict} |")
    L.append("")
    for name in TEST_ORDER:
        r = results.get(name)
        if not r:
            continue
        p, j, rs = r["page"], r["jobs"], r["resources"]
        L += [f"## {TEST_NAMES[name]} 시험", "", f"![{TEST_NAMES[name]}]({name}.png)", "",
              "| 항목 | 값 |", "|---|---|",
              f"| 시간 | {r['duration_min']:.1f}분, 최대 VU {fnum(r['max_vus'])}, 평균 {r['avg_rps']:.1f} 요청/초 |",
              f"| 화면 지연 | 평균 {fms(p['avg'])}, p50 {fms(p['p50'])}, p95 {fms(p['p95'])}, p99 {fms(p['p99'])}, 최대 {fms(p['max'])} ({ok(r['slo']['p95'])}) |",
              f"| 실패 | 오류 응답 {fpct(p['fail_rate'])}, 체크 실패 {fpct(p['check_fail_rate'])} ({ok(r['slo']['fail'])}) |",
              f"| 작업 | 낸 {j['submitted']}개, 상태 {j['status']}, 검증한 항목 {fnum(j['items'])}개 ({ok(r['slo']['jobs'])}) |",
              f"| 작업 대기(접수→검증 시작) | p50 {fsec(j['wait_p50'])}, p95 {fsec(j['wait_p95'])}, 최대 {fsec(j['wait_max'])} |",
              f"| 작업 완료(접수→끝) | p50 {fsec(j['turn_p50'])}, p95 {fsec(j['turn_p95'])}, 최대 {fsec(j['turn_max'])} |",
              f"| 큐가 빈 시각 | 사용자 부하가 끝난 뒤 {fsec(r['drain_sec'])} |",
              f"| 노드 | CPU 최대 {fnum(rs['node_cpu_max'])}%(평균 {fnum(rs['node_cpu_avg'])}%), 메모리 최대 {fnum(rs['node_mem_max'])}% |",
              f"| 웹 Pod | CPU 최대 {fnum(rs['web_cpu_max_m'])} m, RSS {fnum(rs['web_rss_start'], 1)} → {fnum(rs['web_rss_end'], 1)} MB(최대 {fnum(rs['web_rss_max'], 1)}), "
              f"열린 파일 {fnum(rs['web_fds_start'])} → {fnum(rs['web_fds_end'])}, 스레드 최대 {fnum(rs['web_threads_max'])} |",
              f"| Redis | {fnum(rs['redis_start'], 2)} → {fnum(rs['redis_end'], 2)} MB |",
              f"| 작업 큐 | 대기 최대 {fnum(rs['waiting_max'])}, 검증 중 최대 {fnum(rs['judging_max'])} |",
              f"| Pod 재시작 | {fnum(rs['restarts'])} ({ok(r['slo']['restarts'])}) |"]
        if rs.get("db_conns_max") is not None:
            L.append(f"| DB 연결 | 최대 {fnum(rs['db_conns_max'])} |")
        L += ["", "화면별 지연:", "", "| 요청 | 수 | p50 | p95 | 최대 |", "|---|---|---|---|---|"]
        L += [f"| {n} | {e['count']:,} | {fms(e['p50'])} | {fms(e['p95'])} | {fms(e['max'])} |" for n, e in r["endpoints"].items()]
        L.append("")
        if name == "stress" and r.get("levels"):
            L += ["VU 단계별(그 단계에 머문 동안):", "", "| 단계 | 머문 시간 | 요청/초 | p50 | p95 | 실패 |", "|---|---|---|---|---|---|"]
            for lv in r["levels"]:
                L.append(f"| {lv['level']}명{' (' + lv['tag'] + ')' if lv['tag'] else ''} | {lv['seconds']}초 | {lv['rps']:.1f} | "
                         f"{fms(lv['p50'])} | {fms(lv['p95'])} | {fpct(lv['bad_rate'])} |")
            knee = next((lv for lv in r["levels"] if not lv["tag"] and ((lv["p95"] or 0) >= SLO_P95_MS or (lv["bad_rate"] or 0) >= SLO_FAIL)), None)
            L += ["", f"기준을 처음 넘은 단계: {str(knee['level']) + '명' if knee else '없음(200명까지 기준 안)'}.", ""]
        if name == "spike" and r.get("phases"):
            ph = r["phases"]
            L += ["| 구간 | p95 | 실패 |", "|---|---|---|"]
            L += [f"| {lab} | {fms(ph[k]['p95'])} | {fpct(ph[k]['bad_rate'])} |" for k, lab in (("before", "급증 전(5명)"), ("spike", "급증(100명)"), ("after", "다시 5명"))]
            L += ["", f"회복: 급증이 끝난 뒤 지연이 급증 전 수준(p95 1.5배 안)으로 돌아오기까지 {fsec(r.get('recovery_sec'))}."]
            if r.get("burst_jobs"):
                L.append(f"한꺼번에 낸 작업 {r['burst_jobs']}개가 모두 끝나기까지 {fsec(r['burst_drain_sec'])}.")
            L.append("")
        if name == "soak":
            tr = r["trend_per_hour"]
            L += ["시간당 변화(선형 추세, 누수 확인):", "", "| 지표 | 시간당 변화 |", "|---|---|",
                  f"| 웹 RSS | {fnum(tr['web_rss_mb'], 2)} MB/h |", f"| 웹 열린 파일 | {fnum(tr['web_fds'], 2)} 개/h |",
                  f"| 웹 스레드 | {fnum(tr['web_threads'], 2)} 개/h |", f"| Redis 메모리 | {fnum(tr['redis_used_mb'], 3)} MB/h |",
                  f"| 디스크 사용 | {fnum(tr['disk_used_gb'], 3)} GB/h |", "",
                  f"처음 15분 p95 {fms(r['first_15m']['p95'])}, 마지막 15분 p95 {fms(r['last_15m']['p95'])}.", ""]
    L += ["## 시험의 한계", "",
          "- LLM은 빼고 시험했다(모의 채점). 실제 작업은 LLM 응답(호출당 20~40초)과 Claude 구독 사용 한도가 병목이며, 이 시험은 "
          "웹·큐·워커·쿠버네티스가 그 앞에서 버티는지를 본다.",
          "- 가상 사용자는 같은 관리자 계정으로 로그인한다(일반 사용자는 하루 작업 수 제한이 있어 시험 작업을 낼 수 없다).",
          "- 부하 발생기(k6)의 위치와 경로는 위 '대상'에 적었다. 서버와 같은 호스트면 네트워크 지연이 빠지고 CPU를 조금 나눠 쓴다.", ""]
    (out / "REPORT.md").write_text("\n".join(L), encoding="utf-8", newline="\n")  # Windows에서도 LF


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("results")
    ap.add_argument("out")
    ap.add_argument("--server", required=True)
    args = ap.parse_args()
    src, out = Path(args.results), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    results = {}
    for name in TEST_ORDER:
        d = src / name
        if (d / "times.json").exists() and (d / "k6.csv.gz").exists():
            results[name] = analyze(d, name, out)
            print(f"{name}: p95 {results[name]['page']['p95']:.1f} ms, bad {100 * (results[name]['page']['bad_rate'] or 0):.2f}%, "
                  f"jobs {results[name]['jobs']['status']}")
    run_at = ""
    if results:
        from datetime import datetime, timedelta, timezone
        first = min(json.loads((src / n / "times.json").read_text())["start"] for n in results)
        run_at = datetime.fromtimestamp(first, timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M KST")
    (out / "summary.json").write_text(json.dumps(results, ensure_ascii=False, indent=1, default=str), encoding="utf-8",
                                      newline="\n")
    write_report(results, out, args.server, run_at)
    print(f"wrote {out / 'REPORT.md'}")


if __name__ == "__main__":
    main()
