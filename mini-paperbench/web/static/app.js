// PaperAgent 화면 동작: 진행 상황 갱신, 양식 전환, 결과 표 거르기
(function () {
  // 작업 상세: 진행 중이면 3초마다 상태 부분만 다시 받는다
  const live = document.getElementById("live");
  if (live) {
    const running = () => {
      const s = live.querySelector("[data-status]");
      return s && s.dataset.status === "running";
    };
    const poll = async () => {
      if (!running()) return;
      const wasRunning = running();
      try {
        const r = await fetch(live.dataset.url, { cache: "no-store" });
        if (r.ok) {
          // 펼쳐 둔 목록(채점 기준 등)은 새로 받아도 펼친 채로 둔다
          const open = [...live.querySelectorAll("details[id]")].filter((d) => d.open).map((d) => d.id);
          live.innerHTML = await r.text();
          open.forEach((id) => { const d = document.getElementById(id); if (d) d.open = true; });
          // 논문 준비가 끝나 채점 기준이 막 생겼으면 한 번 새로 고쳐 채점 기준 전체를 보여 준다
          const s = live.querySelector("[data-status]");
          if (s && s.dataset.rubric === "1" && !document.getElementById("rubric-card")) {
            location.reload();
            return;
          }
          // 작업(또는 GPU 실행)이 막 끝났으면 한 번 새로 고친다: 실행 여부를 묻는 창과 최종 결과를 보여 준다
          if (wasRunning && !running()) {
            location.reload();
            return;
          }
        }
      } catch (e) {
        // 네트워크가 잠깐 끊겨도 다음 차례에 다시 받는다
      }
      setTimeout(poll, 3000);
    };
    setTimeout(poll, 3000);
  }

  // 작업 목록: 진행 중인 작업이 있으면 10초마다 새로 고친다
  if (document.querySelector("[data-autorefresh]")) {
    setTimeout(() => location.reload(), 10000);
  }
  document.querySelectorAll("tr[data-href]").forEach((tr) => {
    tr.addEventListener("click", (e) => {
      if (!e.target.closest("a")) location.href = tr.dataset.href;
    });
  });

  // 새 작업: 논문 파일을 끌어다 놓거나 눌러서 고른다 + 0-token 사전 점검
  const drop = document.getElementById("drop");
  const form = document.getElementById("new-job");
  const pfBox = document.getElementById("preflight");
  const arxivInput = document.getElementById("arxiv_url");
  const arxivBtn = document.getElementById("arxiv-check-btn");
  const scopeInput = document.getElementById("scope_text");
  const profileSelect = document.getElementById("runtime_profile");
  const submitBtn = form ? form.querySelector("button[type=submit]") : null;
  const initiallyDisabled = submitBtn ? submitBtn.disabled : false;
  let pfController = null;
  let pfBlocked = false;

  const syncSubmit = () => {
    if (!submitBtn) return;
    if (initiallyDisabled) { submitBtn.disabled = true; return; }
    submitBtn.disabled = pfBlocked;
  };

  const clearPreflight = () => {
    if (pfController) { pfController.abort(); pfController = null; }
    pfBlocked = false;
    syncSubmit();
    if (pfBox) { pfBox.hidden = true; pfBox.className = "preflight"; pfBox.replaceChildren(); }
  };

  const renderPreflight = (data, onReset) => {
    if (!pfBox) return;
    const status = data.status === "bad" ? "bad" : data.status === "warn" ? "warn" : "ok";
    const labels = { ok: "적합", warn: "환경 제약", bad: "불가항력 감지" };
    const badgeClass = { ok: "ok", warn: "wait", bad: "bad" };
    pfBox.className = `preflight ${status}`;
    pfBox.replaceChildren();

    const head = document.createElement("div");
    head.className = "preflight-head";
    const badge = document.createElement("span");
    badge.className = `badge ${badgeClass[status]}`;
    badge.textContent = labels[status];
    const title = document.createElement("span");
    title.className = "preflight-title";
    title.textContent = "사전 점검 결과 (무료 · LLM 미사용)";
    head.append(badge, title);
    pfBox.appendChild(head);

    if (data.title_guess) {
      const tg = document.createElement("div");
      tg.className = "small muted";
      tg.textContent = `감지된 제목: ${data.title_guess}`;
      pfBox.appendChild(tg);
    }

    const sum = document.createElement("p");
    sum.className = "mt-s small";
    sum.textContent = data.summary || "";
    pfBox.appendChild(sum);

    if (Array.isArray(data.findings) && data.findings.length) {
      const ul = document.createElement("ul");
      ul.className = "preflight-list";
      data.findings.forEach((f) => {
        const li = document.createElement("li");
        li.className = "preflight-item";
        const row = document.createElement("div");
        row.className = "preflight-item-head";
        const catBadge = document.createElement("span");
        const isInherent = f.category === "inherent" || f.level === "bad";
        catBadge.className = `badge ${isInherent ? "bad" : "wait"}`;
        catBadge.textContent = isInherent ? "불가항력" : "환경 제약";
        const st = document.createElement("strong");
        st.textContent = f.title || "";
        row.append(catBadge, st);
        const dt = document.createElement("p");
        dt.textContent = f.detail || "";
        li.append(row, dt);
        if (f.suggestion) {
          const sg = document.createElement("p");
          sg.className = "muted";
          sg.textContent = `권장: ${f.suggestion}`;
          li.appendChild(sg);
        }
        if (Array.isArray(f.matched) && f.matched.length) {
          const chips = document.createElement("div");
          chips.className = "chips";
          f.matched.forEach((m) => {
            const c = document.createElement("span");
            c.className = "chip";
            c.textContent = m;
            chips.appendChild(c);
          });
          li.appendChild(chips);
        }
        ul.appendChild(li);
      });
      pfBox.appendChild(ul);
    }

    if (profileSelect && data.recommended_profile && data.recommended_profile !== "pytorch-gpu" && profileSelect.value !== data.recommended_profile) {
      const recWrap = document.createElement("div");
      recWrap.className = "preflight-ack";
      const recTxt = document.createElement("span");
      recTxt.className = "small";
      recTxt.textContent = `추천 실행 환경: ${data.recommended_profile_label || data.recommended_profile}`;
      const recBtn = document.createElement("button");
      recBtn.type = "button";
      recBtn.className = "btn btn-sm";
      recBtn.textContent = "추천 프로필로 전환";
      recBtn.addEventListener("click", () => {
        profileSelect.value = data.recommended_profile;
        recBtn.disabled = true;
        recBtn.textContent = "전환됨";
      });
      recWrap.append(recTxt, recBtn);
      pfBox.appendChild(recWrap);
    }

    if (status === "bad") {
      pfBlocked = true;
      const ackWrap = document.createElement("div");
      ackWrap.className = "preflight-ack";
      const lbl = document.createElement("label");
      lbl.className = "check";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.id = "preflight-ack";
      cb.addEventListener("change", () => {
        pfBlocked = !cb.checked;
        syncSubmit();
      });
      const span = document.createElement("span");
      span.textContent = "위 한계를 확인했으며, 그래도 작업을 진행합니다";
      lbl.append(cb, span);
      ackWrap.appendChild(lbl);

      const resetBtn = document.createElement("button");
      resetBtn.type = "button";
      resetBtn.className = "btn btn-sm";
      resetBtn.textContent = "다른 논문 고르기";
      resetBtn.addEventListener("click", () => { if (onReset) onReset(); });
      ackWrap.appendChild(resetBtn);
      pfBox.appendChild(ackWrap);
    } else {
      pfBlocked = false;
    }

    syncSubmit();
    pfBox.hidden = false;
  };

  const runPreflight = async (fd, onReset) => {
    if (!pfBox) return;
    if (pfController) pfController.abort();
    pfController = new AbortController();
    pfBox.className = "preflight";
    pfBox.replaceChildren();
    const loading = document.createElement("div");
    loading.className = "small muted";
    loading.textContent = "논문을 사전 점검하는 중... (무료 · LLM 미사용)";
    pfBox.appendChild(loading);
    pfBox.hidden = false;
    try {
      const r = await fetch("/api/preflight", { method: "POST", body: fd, signal: pfController.signal });
      const data = await r.json();
      if (!r.ok) {
        pfBox.className = "preflight warn";
        pfBox.replaceChildren();
        const err = document.createElement("div");
        err.className = "small";
        err.textContent = data.detail || "사전 점검을 완료하지 못했습니다.";
        pfBox.appendChild(err);
        pfBlocked = false;
        syncSubmit();
        return;
      }
      renderPreflight(data, onReset);
    } catch (e) {
      if (e && e.name === "AbortError") return;
      pfBox.hidden = true;
      pfBlocked = false;
      syncSubmit();
    }
  };

  if (drop) {
    const input = drop.querySelector("input[type=file]");
    const name = drop.querySelector(".drop-name");
    const resetFile = () => {
      input.value = "";
      if (arxivInput) arxivInput.value = "";
      name.textContent = "";
      drop.classList.remove("has-file");
      clearPreflight();
    };
    const show = (triggerCheck) => {
      const f = input.files[0];
      name.textContent = f ? `${f.name} (${(f.size / 1024 / 1024).toFixed(1)} MB)` : "";
      drop.classList.toggle("has-file", !!f);
      if (f && triggerCheck) {
        const fd = new FormData();
        fd.append("paper_file", f);
        if (scopeInput && scopeInput.value.trim()) fd.append("scope_text", scopeInput.value.trim());
        runPreflight(fd, resetFile);
      } else if (!f && triggerCheck) {
        clearPreflight();
      }
    };
    input.addEventListener("change", () => show(true));
    ["dragenter", "dragover"].forEach((t) => drop.addEventListener(t, (e) => { e.preventDefault(); drop.classList.add("over"); }));
    ["dragleave", "drop"].forEach((t) => drop.addEventListener(t, (e) => { e.preventDefault(); drop.classList.remove("over"); }));
    drop.addEventListener("drop", (e) => {
      if (e.dataTransfer.files.length) {
        input.files = e.dataTransfer.files;
        show(true);
      }
    });
    show(false);
  }

  if (arxivBtn && arxivInput) {
    arxivBtn.addEventListener("click", () => {
      const val = arxivInput.value.trim();
      if (!val) {
        arxivInput.focus();
        return;
      }
      const fd = new FormData();
      fd.append("arxiv_url", val);
      if (scopeInput && scopeInput.value.trim()) fd.append("scope_text", scopeInput.value.trim());
      runPreflight(fd, () => {
        arxivInput.value = "";
        clearPreflight();
        arxivInput.focus();
      });
    });
  }

  if (scopeInput) {
    document.querySelectorAll("[data-scope-insert]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const snippet = btn.dataset.scopeInsert || "";
        const cur = scopeInput.value.trim();
        if (!cur) scopeInput.value = snippet;
        else if (!cur.includes(snippet)) scopeInput.value = `${cur}\n${snippet}`;
        scopeInput.focus();
      });
    });
  }

  if (form) {
    form.addEventListener("submit", (e) => {
      if (pfBlocked) {
        e.preventDefault();
        return;
      }
      const b = form.querySelector("button[type=submit]");
      b.disabled = true;
      b.textContent = "접수하는 중...";
    });
  }

  // 실행 기록은 마지막 줄이 보이게 아래로 내려 둔다(#live를 다시 받아도)
  const toEnd = () => document.querySelectorAll("pre[data-end]").forEach((p) => { p.scrollTop = p.scrollHeight; });
  toEnd();
  if (live) new MutationObserver(toEnd).observe(live, { childList: true });

  // 되돌리기 어려운 요청(실행 취소 등)은 한 번 더 묻는다. #live 안의 폼도 있으므로 문서에 건다
  document.addEventListener("submit", (e) => {
    const f = e.target.closest("form[data-confirm]");
    if (f && !window.confirm(f.dataset.confirm)) e.preventDefault();
  });

  // 결과 표 거르기. #live 내용이 바뀌어도 동작하도록 문서에 한 번만 건다
  document.addEventListener("click", (e) => {
    const copyBtn = e.target.closest("[data-copy]");
    if (copyBtn) {
      const text = copyBtn.dataset.copy || "";
      const orig = copyBtn.textContent;
      const done = () => {
        copyBtn.textContent = "복사됨 ✓";
        setTimeout(() => { copyBtn.textContent = orig; }, 1600);
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(done).catch(() => {});
      } else {
        const ta = document.createElement("textarea");
        ta.value = text;
        document.body.appendChild(ta);
        ta.select();
        try { document.execCommand("copy"); done(); } catch (_) {}
        document.body.removeChild(ta);
      }
      return;
    }
    const btn = e.target.closest("[data-filter]");
    if (!btn) return;
    const card = btn.closest(".card");
    card.querySelectorAll("[data-filter]").forEach((b) => b.classList.toggle("active", b === btn));
    card.querySelectorAll("tr[data-score]").forEach((tr) => {
      tr.hidden = !(btn.dataset.filter === "all" || tr.dataset.score === btn.dataset.filter);
    });
  });
})();

// 미리 받기: speculation rules를 모르는 브라우저(Firefox, Safari)는 마우스를 올린 링크를 <link rel=prefetch>로 받아 둔다
(() => {
  if (window.HTMLScriptElement && HTMLScriptElement.supports && HTMLScriptElement.supports("speculationrules")) return;
  const skip = /\/(code\.zip|report\.md|files\/|gpu\/|api\/)/;
  const done = new Set();
  let timer = null;
  document.addEventListener("mouseover", (e) => {
    const a = e.target.closest && e.target.closest("a[href^='/']");
    if (!a || a.hasAttribute("download") || a.target === "_blank" || skip.test(a.pathname) || done.has(a.href)) return;
    clearTimeout(timer);
    timer = setTimeout(() => {
      done.add(a.href);
      const link = document.createElement("link");
      link.rel = "prefetch";
      link.href = a.href;
      document.head.appendChild(link);
    }, 80);
  }, { passive: true });
})();
