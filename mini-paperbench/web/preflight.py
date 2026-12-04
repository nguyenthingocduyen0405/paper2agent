"""논문 접수 전 사전 점검(0-token, 표준 라이브러리 전용).

LLM을 호출하지 않고 업로드된 PDF/Markdown 본문(또는 arXiv 초록)에서
1) 본질적·물리적 불가항력(category="inherent", level="bad")
2) 현재 실행 환경 제약(category="environment", level="warn")
을 미리 감지해 사용자에게 안내한다.
"""
from __future__ import annotations

import html
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from dataclasses import asdict, dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable

from web import runtime_profiles

MIN_TEXT_CHARS = 2000
MAX_PDF_SCAN_BYTES = 20 * 1024 * 1024
MAX_STREAMS_TO_INFLATE = 160
MAX_INFLATED_BYTES = 512 * 1024
MAX_EXTRACTED_CHARS = 60_000


@dataclass(frozen=True)
class Finding:
    code: str
    level: str     # "bad" | "warn"
    category: str  # "inherent" | "environment"
    title: str
    detail: str
    suggestion: str
    matched: list[str]


_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.S)
_BT_ET_RE = re.compile(rb"BT\b(.*?)\bET", re.S)
_PDF_STR_RE = re.compile(rb"\((?:\\.|[^\\()])*\)")
_PDF_INFO_TITLE_RE = re.compile(rb"/Title\s*\(([^()]{3,240})\)")
_XMP_TITLE_RE = re.compile(rb"<dc:title>.*?<rdf:li[^>]*>(.*?)</rdf:li>", re.S | re.I)


def _unescape_pdf_str(raw: bytes) -> str:
    """PDF 리터럴 문자열의 기본 이스케이프만 안전하게 푼다."""
    out = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        b = raw[i]
        if b == 92 and i + 1 < n:  # backslash
            nxt = raw[i + 1]
            if nxt in b"nrtbf()\\":
                out.append({ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12}.get(nxt, nxt))
                i += 2
                continue
            if 48 <= nxt <= 55:  # octal
                oct_digits = raw[i + 1:i + 4]
                m = re.match(rb"[0-7]{1,3}", oct_digits)
                if m:
                    out.append(int(m.group(0), 8) & 0xFF)
                    i += 1 + len(m.group(0))
                    continue
            i += 1
        out.append(b)
        i += 1
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        return out.decode("latin-1", errors="ignore")


def _clean_pdf_chunk(s: str) -> str:
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _iter_pdf_text_streams(buf: bytes):
    """이미지/폰트 바이너리 스트림을 건너뛰며 빠르게 PDF 스트림을 순회한다(정규식 역추적 방지)."""
    pos = 0
    n = len(buf)
    while pos < n:
        idx = buf.find(b"stream", pos)
        if idx == -1:
            break
        # "endstream" 안의 "stream"은 건너뛴다
        if idx >= 3 and buf[idx - 3:idx] == b"end":
            pos = idx + 6
            continue
        start = idx + 6
        if start < n and buf[start:start + 2] == b"\r\n":
            start += 2
        elif start < n and buf[start:start + 1] in (b"\n", b"\r"):
            start += 1
        else:
            pos = start
            continue
        end = buf.find(b"endstream", start)
        if end == -1:
            break
        pos = end + 9
        # 스트림 직전 딕셔너리에 이미지·내장 폰트 표시가 있으면 압축 해제를 생략한다
        hdr = buf[max(0, idx - 320):idx]
        if b"/Image" in hdr or b"/FontFile" in hdr or b"/Length1" in hdr:
            continue
        raw = buf[start:end].rstrip(b"\r\n")
        if raw:
            yield hdr, raw


def extract_pdf_preview(data: bytes) -> dict:
    """표준 라이브러리만으로 PDF 전체의 텍스트와 스캔 여부를 빠르게 추정한다."""
    buf = data[:MAX_PDF_SCAN_BYTES]
    has_fonts = bool(re.search(rb"/Font\b|/BaseFont\b|/ObjStm\b", buf))
    image_count = len(re.findall(rb"/Subtype\s*/Image\b", buf))

    title = ""
    m_xmp = _XMP_TITLE_RE.search(buf)
    if m_xmp:
        title = _clean_pdf_chunk(m_xmp.group(1).decode("utf-8", errors="ignore"))
    if not title:
        m_title = _PDF_INFO_TITLE_RE.search(buf)
        if m_title:
            title = _clean_pdf_chunk(_unescape_pdf_str(m_title.group(1)))

    extracted = ""
    for extractor in (_extract_with_pypdf, _extract_with_fitz):
        extracted = extractor(data)
        if extracted:
            break

    if not extracted:
        chunks: list[str] = []
        total = 0
        inflated_count = 0
        for hdr, raw_stream in _iter_pdf_text_streams(buf):
            if total >= MAX_EXTRACTED_CHARS or inflated_count >= MAX_STREAMS_TO_INFLATE:
                break
            payload = raw_stream
            if b"/FlateDecode" in hdr or raw_stream.startswith((b"\x78\x9c", b"\x78\x01", b"\x78\xda", b"\x78\x5e")):
                try:
                    decomp = zlib.decompressobj()
                    payload = decomp.decompress(raw_stream, MAX_INFLATED_BYTES)
                    inflated_count += 1
                except zlib.error:
                    continue
            if b"BT" not in payload or (b"Tj" not in payload and b"TJ" not in payload):
                continue
            for bt in _BT_ET_RE.finditer(payload):
                parts = [_unescape_pdf_str(s.group(0)[1:-1]) for s in _PDF_STR_RE.finditer(bt.group(1))]
                piece = _clean_pdf_chunk(" ".join(parts))
                if len(piece) >= 2:
                    chunks.append(piece)
                    total += len(piece)
                    if total >= MAX_EXTRACTED_CHARS:
                        break
        extracted = "\n".join(chunks)

    if title and title.lower() not in extracted[:1500].lower():
        extracted = f"{title}\n\n{extracted}".strip()

    # 글꼴(/Font, /ObjStm) 객체가 전혀 없고 이미지만 있는 PDF만 스캔 PDF로 판정한다(CID/한글·PDF 1.5 오탐 방지)
    printable_letters = len(re.findall(r"[A-Za-z가-힣]", extracted))
    scanned_likely = (not has_fonts and image_count >= 1 and printable_letters < 200) or (
        image_count >= 3 and printable_letters < 40 and not has_fonts
    )
    return {
        "text": extracted[:MAX_EXTRACTED_CHARS],
        "title": title,
        "has_fonts": has_fonts,
        "image_count": image_count,
        "scanned_likely": scanned_likely,
    }


def _extract_with_pypdf(data: bytes) -> str:
    try:
        import io
        import pypdf  # type: ignore
    except Exception:
        return ""
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        out = []
        total = 0
        for page in reader.pages[:12]:
            t = page.extract_text() or ""
            out.append(t)
            total += len(t)
            if total >= MAX_EXTRACTED_CHARS:
                break
        return "\n".join(out)
    except Exception:
        return ""


def _extract_with_fitz(data: bytes) -> str:
    try:
        import fitz  # type: ignore
    except Exception:
        return ""
    try:
        doc = fitz.open(stream=data, filetype="pdf")
        out = []
        total = 0
        for page in doc[:12]:
            t = page.get_text("text") or ""
            out.append(t)
            total += len(t)
            if total >= MAX_EXTRACTED_CHARS:
                break
        doc.close()
        return "\n".join(out)
    except Exception:
        return ""


def _unique_matches(patterns: Iterable[tuple[str, re.Pattern[str]]], text: str, limit: int = 3) -> list[str]:
    found: list[str] = []
    for label, pat in patterns:
        if pat.search(text) and label not in found:
            found.append(label)
            if len(found) >= limit:
                break
    return found


# ---------- 1) 본질적·물리적 불가항력 패턴 ----------

_SURVEY_TITLE_PATS = (
    ("Survey", re.compile(r"\b(?:a\s+survey|survey\s+and\s+prospects|comprehensive\s+survey|systematic\s+survey|survey\s+of)\b", re.I)),
    ("Literature review", re.compile(r"\b(?:literature\s+review|systematic\s+review|review\s+paper|state[- ]of[- ]the[- ]art\s+review|taxonomy\s+and\s+review)\b", re.I)),
    ("서베이/문헌조사", re.compile(r"(?:서베이|문헌\s*조사|동향\s*조사|종합\s*고찰)")),
)
_SURVEY_BODY_PATS = (
    ("in this survey", re.compile(r"\b(?:in\s+this\s+survey|this\s+survey\s+(?:reviews|presents|provides|examines|categorizes)|this\s+paper\s+surveys|we\s+survey\s+the)\b", re.I)),
    ("taxonomy/literature review", re.compile(r"\b(?:systematic\s+literature\s+review|comprehensive\s+review\s+of\s+the\s+literature)\b", re.I)),
)

_POSITION_EXPLICIT_PATS = (
    ("Position paper", re.compile(r"\b(?:position\s*:\s*|position\s+paper|perspective\s+paper|opinion\s+paper)\b", re.I)),
    ("정책/윤리 제언", re.compile(r"(?:정책\s*제언|윤리적\s*고찰|거버넌스\s*프레임워크)")),
)
_POSITION_SOFT_PATS = (
    ("AI governance / policy", re.compile(r"\b(?:ai\s+governance|regulatory\s+framework|policy\s+recommendations?|ethical\s+implications|normative\s+framework)\b", re.I)),
)

_THEORY_PATS = (
    ("Theorem", re.compile(r"\btheorem\s+\d", re.I)),
    ("Lemma", re.compile(r"\blemma\s+\d", re.I)),
    ("Proof", re.compile(r"\bproof\s+of\s+(?:theorem|lemma|proposition)|\bq\.e\.d\.|\bcorollary\s+\d", re.I)),
    ("Proposition", re.compile(r"\bproposition\s+\d", re.I)),
)
_EMPIRICAL_SIGNAL_RE = re.compile(
    r"\b(?:dataset|experiments?|experimental\s+results?|epochs?|batch\s+size|hyperparameters?|accuracy|"
    r"cifar|mnist|imagenet|pytorch|tensorflow|baseline|gpu|training\s+loss|ablation|f1\s+score|bleu|fid)\b",
    re.I,
)

_HUMAN_WETLAB_STRONG_PATS = (
    ("IRB / 사용자 연구", re.compile(r"\b(?:institutional\s+review\s+board|irb\s+approv|semi[- ]structured\s+interviews?|think[- ]aloud\s+protocol|ethnographic\s+study|thematic\s+analysis\s+of\s+interviews?)\b", re.I)),
    ("임상 시험 (Clinical trial)", re.compile(r"\b(?:randomized\s+controlled\s+trial|double[- ]blind\s+trial|clinical\s+trial|patient\s+cohort|placebo\s+group)\b", re.I)),
    ("습식 실험 (Wet-lab)", re.compile(r"\b(?:cell\s+culture|western\s+blot|pcr\s+amplification|in\s+vivo\s+and\s+in\s+vitro|mice\s+were\s+(?:housed|injected)|wet[- ]lab\s+experiment|spectrophotometer|petri\s+dish)\b", re.I)),
    ("설문·참가자 실험", re.compile(r"(?:설문\s*조사|피험자\s*\d+\s*명|심층\s*면접|임상\s*시험)")),
)
_HUMAN_STUDY_PAIR_A = re.compile(r"\b(?:user\s+study|within[- ]subjects?\s+study|between[- ]subjects?\s+study|likert\s+scale)\b", re.I)
_HUMAN_STUDY_PAIR_B = re.compile(r"\b(?:\d+\s+participants?|n\s*=\s*\d+|participants?|recruited\s+\d+|focus\s+group|qualitative\s+coding)\b", re.I)

_SYS_STRONG_PATS = (
    ("HW–SW co-design", re.compile(r"\b(?:hardware[- ]software\s+co[- ]?design|hw[- /]sw\s+co[- ]?design)\b", re.I)),
    ("Linux kernel / hypervisor / eBPF", re.compile(r"\b(?:linux\s+kernel\s+(?:module|patch|modification|6\.\d|5\.\d)|kvm\s+hypervisor|xen\s+hypervisor|guest\s+kernel|ring\s+0|ebpf.{0,80}linux\s+kernel|linux\s+kernel.{0,80}ebpf)\b", re.I | re.S)),
    ("CPU hardware / ISA", re.compile(r"\b(?:intel\s+pks|wrpkrs|pkrs|sgx\s+enclave|amd\s+sev[- ]snp|arm\s+cca|instruction\s+set\s+extension|microarchitectur(?:e|al)\s+simulation)\b", re.I)),
    ("FPGA / ASIC / RTL", re.compile(r"\b(?:fpga\s+(?:prototype|implementation|synthesis|accelerators?|nics?|boards?|executors?|offload)|on\s+(?:an\s+)?fpgas?|soft[- ]cpu|asic\s+(?:tape[- ]?out|synthesis)|verilog|systemverilog|rtl\s+simulation)\b", re.I)),
    ("gem5 / bare-metal", re.compile(r"\b(?:gem5\s+simulat|bare[- ]metal\s+(?:cluster|server)|cray\s+xc\d*)\b", re.I)),
)
_SYS_SECONDARY_PATS = (
    ("kernel / OS", re.compile(r"\b(?:kernel\s+space|page\s+table|syscall|system\s+call|hypervisor|root\s+privileges?)\b", re.I)),
    ("GPU sharing / MPS", re.compile(r"\b(?:nvidia\s+mps|multi[- ]process\s+service|gpu\s+sharing|mig\s+partition|pynvml|nvidia[- ]smi)\b", re.I)),
    ("container runtime / HPC", re.compile(r"\b(?:runc|singularity|apptainer|charliecloud|slurm|torque|supercomputer)\b", re.I)),
)

_PHYSICAL_ROBOTICS_PATS = (
    ("실물 로봇 실험", re.compile(r"\b(?:real[- ]world\s+robot(?:ic)?\s+(?:experiments?|deployment|trials?)|franka\s+emika|ur5e?\s+robot|baxter\s+robot|spot\s+quadruped|physical\s+robot\s+arm)\b", re.I)),
    ("드론·실외 주행 실측", re.compile(r"\b(?:quadrotor\s+(?:flight|testbed)|outdoor\s+flight\s+test|real[- ]world\s+autonomous\s+driving|on[- ]road\s+testing)\b", re.I)),
    ("무선·RF·IoT 하드웨어 실측", re.compile(r"\b(?:software[- ]defined\s+radio|usrp(?:\s+(?:n\d+|b\d+|x\d+))?|openairinterface|srsran|open5gs|mmwave\s+testbed|5g\s+testbed|rf\s+transceiver|anechoic\s+chamber|hardware\s+testbed)\b", re.I)),
)
_PHYSICAL_ROBOT_PAIR_A = re.compile(r"\b(?:quadrotors?|quadcopters?|uavs?|drones?|robot(?:ic)?\s+arms?|aerial\s+manipulation|quadrupeds?|humanoid\s+robots?)\b", re.I)
_PHYSICAL_ROBOT_PAIR_B = re.compile(r"\b(?:real[- ]world\s+(?:experiments?|flights?|tests?|trials?|deployment)|onboard\s+controller|hardware\s+experiments?)\b", re.I)

_CLOSED_DATA_PATS = (
    ("비공개·사내 데이터", re.compile(r"\b(?:proprietary\s+dataset|internal\s+production\s+logs?|commercial\s+search\s+logs?|cannot\s+be\s+publicly\s+released|not\s+publicly\s+available\s+due\s+to\s+privacy|private\s+hospital\s+data)\b", re.I)),
    ("데이터셋·벤치마크 구축 논문", re.compile(
        r"(?:\bdatasets?\s+and\s+benchmarks?\s+track\b|"
        r":\s+an?\s+(?:open\s+)?large[- ]scale\s+(?:dataset|benchmark)\b|"
        r"\bwe\s+(?:introduce|present|release)\s+(?:[\w-]+\s*[,:\-–—]?\s*)?(?:a\s+)?(?:new\s+)?(?:open\s+)?(?:large[- ]scale\s+)?(?:dataset|benchmark|corpus)\s+(?:consisting\s+of|of|with|containing)\s+\d|"
        r"\bcrowdsourced?\s+annotation\s+pipeline\b)",
        re.I,
    )),
)

# ---------- 2) 현재 실행 환경 제약 패턴 ----------

_OFFLINE_DIRECT_PATS = (
    ("HuggingFace / pretrained VLM·LLM", re.compile(
        r"\b(?:open_clip|openflamingo|huggingface|from_pretrained|"
        r"clip\s+(?:model|vision\s+encoder|vit[- ]?[bl]/\d+)|"
        r"llava(?:[- ]?1\.5)?|llama[- ]?[23]|mistral[- ]?7b|qwen[- ]?\d|gemma[- ]?\d|stable\s+diffusion|"
        r"gpt[- ]?2\s+(?:medium|large|xl)|rlhf|"
        r"(?:instruction[- ]?tun(?:e|ing)|fine[- ]?tun(?:e|ing))\s+(?:\w+\s+){0,4}(?:llms?|large\s+(?:language|multimodal|vision[- ]language)\s+models?|lvlms?|vlms?|unsupervised\s+lms?))\b",
        re.I,
    )),
    ("외부 유료/평가 API", re.compile(
        r"\b(?:perspective\s+api|openai\s+api|claude\s+api|gemini\s+api|"
        r"gpt[- ]?4(?:o|v)?\s*(?:[- ]?(?:generated|as\s+a\s+judge|evaluation|api|prompt|distill))|"
        r"(?:evaluat\w+|compar\w+|generat\w+|judg\w+)\s+(?:\w+\s+){0,3}gpt[- ]?4(?:o|v)?)\b",
        re.I,
    )),
    ("접근 허가 필요 모델/데이터", re.compile(r"\b(?:penn\s+treebank|licensed\s+corpus|requires?\s+permission|gated\s+model|test[- ]server\s+access)\b", re.I)),
)

_COMPUTE_PATS = (
    ("다중 GPU / 장기 학습", re.compile(r"\b(?:(?:8|16|32|64|128|256)\s*(?:x|×)?\s*(?:a100|h100|v100|p100|tpus?|gpus?)|\d+(?:\.\d+)?\s*(?:days|weeks)\s+on\s+\d+\s+gpus?|\d+\s*[-–]\s*\d+\s*hours\s+on\s+a\s+gpu|(?:one|\d+)\s+gpu[- ]?(?:weeks?|days?))\b", re.I)),
    ("대규모 데이터셋(ImageNet/WMT 등)", re.compile(r"\b(?:imagenet[- ]?1k|ilsvrc\s*201\d|wmt\s*20?14|36m\s+sentence|600k\s+iterations|fid[- ]?50k)\b", re.I)),
    ("대형 RL 시뮬레이터(IsaacGym 등)", re.compile(r"\b(?:isaac\s*gym|isaac\s*lab|brax|2e10\s+samples|billion\s+(?:frames|steps|tokens))\b", re.I)),
)

_NON_PYTHON_STACK_PATS = (
    ("형식 검증(Lean/Coq/Z3)", re.compile(
        r"\b(?:lean\s*4|coq\s+proof\s+assistant|isabelle/hol|formalized\s+in\s+(?:lean|coq)|"
        r"proof\s+assistants?\s+(?:such\s+as\s+)?(?:lean|coq|isabelle)|lean(?:'s)?\s+math(?:\s+library|lib)|mathlib|"
        r"z3\s+(?:smt\s+)?solver|z3.{0,40}(?:formal|verif|smt|sat|solver)|(?:formal|verif|smt).{0,40}z3|"
        r"cvc[45]|smt[- ]?lib|sat/smt\s+solver)\b",
        re.I | re.S,
    )),
    ("컴파일러·SE·비Python(C++/Rust/Java/LLVM)", re.compile(
        r"\b(?:llvm\s+(?:pass|ir|compiler|backend)|rust\s+compiler|coverage[- ]guided\s+fuzzing|afl\+\+|libfuzzer|"
        r"static\s+analysis\s+of\s+\d+\s+github|"
        r"java\s+bytecode|jvm\s+(?:compiler|runtime|jit)|maven|gradle|javac|openjdk|"
        r"cmakelists\.txt|cmake\s+build|c\+\+(?:17|20|23)\s+(?:implementation|compiler|library|parallel|stl)|"
        r"c\+\+\s+parallel\s+stl|pstl|std::execution|openmp\s+parallel)\b",
        re.I,
    )),
    ("특수 CUDA·3D·Video·분자동역학", re.compile(
        r"\b(?:pytorch3d|diff[- ]gaussian[- ]rasterization|3d\s+gaussian\s+splatting|openmm|gromacs|"
        r"custom\s+cuda\s+kernel\s+compil|video\s+diffusion\s+model|text[- ]to[- ]video\s+(?:generation|synthesis)|decord)\b",
        re.I,
    )),
)

_PURE_MATH_ARXIV_CATS = frozenset({
    "math.AC", "math.AG", "math.AT", "math.CA", "math.CO", "math.CT", "math.CV",
    "math.DG", "math.DS", "math.FA", "math.GM", "math.GN", "math.GR", "math.GT",
    "math.HO", "math.KT", "math.LO", "math.MG", "math.NT", "math.OA", "math.QA",
    "math.RA", "math.RT", "math.SG", "math.SP",
})


def analyze_text(
    text: str,
    filename: str = "",
    *,
    scope_text: str = "",
    scanned_likely: bool = False,
    is_pdf: bool = False,
    arxiv_category: str = "",
) -> dict:
    """논문 본문(또는 초록)에서 본질적 불가항력과 현재 환경 제약을 0-token 휴리스틱으로 검사한다."""
    findings: list[Finding] = []
    clean = (text or "").strip()
    head_zone = f"{Path(filename).stem.replace('-', ' ').replace('_', ' ')}\n{clean[:3000]}"

    if scanned_likely:
        findings.append(Finding(
            code="scanned_pdf",
            level="bad",
            category="inherent",
            title="스캔한 PDF(이미지 위주)로 보입니다",
            detail="PDF 안에서 텍스트 글꼴을 찾지 못했습니다. 글자가 이미지로 들어 있는 파일은 본문을 읽지 못해 준비 단계에서 실패할 가능성이 높습니다.",
            suggestion="텍스트가 선택되는 원본 PDF(예: arXiv PDF)나 markdown(.md) 파일을 올려 주세요.",
            matched=["텍스트 글꼴 없음"],
        ))
    elif not is_pdf and len(clean) < MIN_TEXT_CHARS:
        findings.append(Finding(
            code="too_short",
            level="bad",
            category="inherent",
            title="논문 본문이 너무 짧습니다",
            detail=f"추출된 글자 수가 {len(clean):,}자입니다. 최소 {MIN_TEXT_CHARS:,}자 이상의 논문 본문이 필요합니다.",
            suggestion="초록만 올리지 말고 논문 전체 본문 파일을 올려 주세요.",
            matched=[f"{len(clean):,}자"],
        ))

    # 1) 서베이/리뷰 논문
    survey_hits = _unique_matches(_SURVEY_TITLE_PATS, head_zone[:1500]) or _unique_matches(_SURVEY_BODY_PATS, clean[:4500])
    if survey_hits:
        findings.append(Finding(
            code="survey",
            level="bad",
            category="inherent",
            title="서베이·리뷰 논문으로 보입니다",
            detail="자체 실험이 없는 서베이 논문은 재현할 코드가 명확하지 않아 채점 기준만 과도하게 커지고, 기존 문헌 수치를 그대로 옮겨 적는 결과가 나오기 쉽습니다.",
            suggestion="직접 제안한 알고리즘과 실험이 있는 일반 연구 논문을 권장합니다.",
            matched=survey_hits,
        ))

    # 2) 관점·정책·윤리 논문
    pos_explicit = _unique_matches(_POSITION_EXPLICIT_PATS, head_zone[:1600])
    pos_soft = _unique_matches(_POSITION_SOFT_PATS, head_zone[:2500])
    has_empirical = bool(_EMPIRICAL_SIGNAL_RE.search(clean[:25000]))
    if pos_explicit or (pos_soft and not has_empirical):
        findings.append(Finding(
            code="position_policy",
            level="bad",
            category="inherent",
            title="관점·정책·윤리 중심 논문으로 보입니다",
            detail="논증·정책·거버넌스 중심 논문에는 코드로 실행해 검증할 실험이 없어 자동 코드 재현 대상에 맞지 않습니다.",
            suggestion="구현과 정량 실험이 포함된 연구 논문을 올려 주세요.",
            matched=(pos_explicit or pos_soft)[:3],
        ))

    # 3) 순수 이론·수학 증명 논문 (본문이 충분히 길고 실증 실험 신호가 없을 때, 또는 arXiv 순수 수학 주분류일 때)
    theory_hits = _unique_matches(_THEORY_PATS, clean[:25000])
    is_pure_math_cat = arxiv_category in _PURE_MATH_ARXIV_CATS and not has_empirical
    if is_pure_math_cat or (len(clean) >= MIN_TEXT_CHARS and len(theory_hits) >= 2 and not has_empirical):
        matched_theory = ([f"arXiv {arxiv_category}"] + theory_hits)[:3] if is_pure_math_cat else theory_hits
        findings.append(Finding(
            code="pure_theory",
            level="bad",
            category="inherent",
            title="실험이 없는 순수 이론·수학 증명 논문으로 보입니다",
            detail="정리(Theorem)와 증명 위주이며 데이터셋·학습·평가 실험 신호가 보이지 않습니다. 코드 재현보다는 수학적 검증 성격이 강합니다.",
            suggestion="수치 시뮬레이션 검증만 원하신다면 '재현 범위'에 구체적인 수치 확인 항목을 적어 주세요.",
            matched=matched_theory,
        ))

    # 4) 사람 대상 연구(HCI) · 임상 · 습식 실험(Wet-lab)
    human_hits = _unique_matches(_HUMAN_WETLAB_STRONG_PATS, clean[:20000])
    if not human_hits and _HUMAN_STUDY_PAIR_A.search(clean[:20000]) and _HUMAN_STUDY_PAIR_B.search(clean[:20000]):
        human_hits = ["User study / participants"]
    if human_hits:
        findings.append(Finding(
            code="human_wetlab",
            level="bad",
            category="inherent",
            title="사람 대상 연구·임상·습식 실험(Wet-lab)이 핵심인 논문으로 보입니다",
            detail="참가자 설문·인터뷰, 임상 시험, 생물·화학 실험실 측정은 소프트웨어 코드 실행으로 대체할 수 없습니다.",
            suggestion="공개된 데이터에 대한 통계 분석·시각화 코드만 필요하면 '재현 범위'에 해당 분석만 지정해 주세요.",
            matched=human_hits,
        ))

    # 5) 하드웨어·커널·OS·시스템 논문
    sys_strong = _unique_matches(_SYS_STRONG_PATS, clean[:15000])
    sys_sec = _unique_matches(_SYS_SECONDARY_PATS, clean[:15000])
    if sys_strong or len(sys_sec) >= 2:
        findings.append(Finding(
            code="systems_hw",
            level="bad",
            category="inherent",
            title="하드웨어·커널·시스템 특화 논문으로 보입니다",
            detail="커널 수정, 특수 CPU/GPU 하드웨어 기능, root 권한이나 전용 클러스터가 필요한 실험은 공용 컨테이너 환경에서 실제로 측정할 수 없습니다.",
            suggestion="순수 소프트웨어(Python/PyTorch)로 재현 가능한 논문인지 확인하거나, 시뮬레이션 부분만 '재현 범위'에 지정해 주세요.",
            matched=(sys_strong + sys_sec)[:3],
        ))

    # 6) 실세계 로봇·드론·무선통신 하드웨어 실측
    phys_hits = _unique_matches(_PHYSICAL_ROBOTICS_PATS, clean[:20000])
    if not phys_hits and _PHYSICAL_ROBOT_PAIR_A.search(clean[:20000]) and _PHYSICAL_ROBOT_PAIR_B.search(clean[:20000]):
        phys_hits = ["실물 로봇·드론 실측"]
    if phys_hits:
        findings.append(Finding(
            code="physical_robotics",
            level="bad",
            category="inherent",
            title="실물 로봇·센서·무선통신 실측 환경이 필요한 논문으로 보입니다",
            detail="실제 로봇 팔, 드론 비행, RF/5G 테스트베드 등 물리 장비 측정은 클라우드 GPU 컨테이너에서 재현할 수 없습니다.",
            suggestion="논문에 포함된 순수 시뮬레이션·알고리즘 실험만 재현하려면 '재현 범위'에 명시해 주세요.",
            matched=phys_hits,
        ))

    # 7) 비공개·사내 데이터 또는 데이터셋 구축 중심 논문
    closed_hits = _unique_matches(_CLOSED_DATA_PATS, clean[:20000])
    if closed_hits:
        findings.append(Finding(
            code="closed_or_dataset_only",
            level="bad",
            category="inherent",
            title="비공개 데이터 또는 데이터셋 구축이 핵심인 논문으로 보입니다",
            detail="접근할 수 없는 사내·비공개 데이터나 대규모 수집·라벨링 과정 자체는 코드 실행으로 재현할 수 없습니다.",
            suggestion="합성 데이터로 베이스라인 모델·평가 코드만 검증하려면 '재현 범위'에 그 내용을 적어 주세요.",
            matched=closed_hits,
        ))

    # 8) 오프라인 GPU 실행 시 외부 가중치/API 제약
    offline_hits = _unique_matches(_OFFLINE_DIRECT_PATS, clean[:25000])
    if offline_hits:
        findings.append(Finding(
            code="offline_pretrained",
            level="warn",
            category="environment",
            title="외부 사전학습 모델 또는 외부 API 의존성이 보입니다",
            detail="현재 공용 GPU 실행 환경은 보안상 인터넷이 차단되어 있어, 실행 중 HuggingFace 가중치를 내려받거나 외부 API를 호출하는 실험은 실패할 수 있습니다.",
            suggestion="사전학습 모델 없이 처음부터 학습하는 축소 실험이 가능하다면 '재현 범위'에 명시해 주세요.",
            matched=offline_hits,
        ))

    # 9) 단일 GPU 30분 초과 대형 계산
    compute_hits = _unique_matches(_COMPUTE_PATS, clean[:25000])
    if compute_hits:
        has_scope = bool((scope_text or "").strip())
        findings.append(Finding(
            code="large_compute",
            level="warn",
            category="environment",
            title="단일 GPU(30분)로 전체 재현이 어려운 대규모 실험이 포함되어 있습니다",
            detail="대형 데이터셋이나 다중 GPU 장기 학습은 빠른 실행 모드에서 축소 실행되므로 논문과 같은 최종 정확도를 재현하기 어렵습니다.",
            suggestion=(
                "입력하신 '재현 범위'를 바탕으로 축소 진행됩니다."
                if has_scope
                else "'재현 범위' 칸에 소규모 데이터셋(예: CIFAR-10)이나 핵심 표 1~2개만 지정하면 더 안정적으로 진행됩니다."
            ),
            matched=compute_hits,
        ))

    # 10) Python/PyTorch 기본 스택 외 언어·특수 CUDA 확장
    stack_hits = _unique_matches(_NON_PYTHON_STACK_PATS, clean[:25000])
    if stack_hits:
        findings.append(Finding(
            code="non_python_or_custom_cuda",
            level="warn",
            category="environment",
            title="기본 Python·PyTorch 외 언어·도구 또는 특수 CUDA 확장이 필요해 보입니다",
            detail="현재 GPU 실행 컨테이너는 Python·PyTorch 기준으로 구성되어 있어 C++/Rust/LLVM, 형식 증명기(Lean/Coq), 특수 CUDA 3D/분자동역학 패키지는 오프라인 설치나 빌드가 실패할 수 있습니다.",
            suggestion="순수 Python·PyTorch로 구현 가능한 핵심 알고리즘만 '재현 범위'에 적어 주시면 성공 가능성이 높아집니다.",
            matched=stack_hits,
        ))

    levels = {f.level for f in findings}
    if "bad" in levels:
        status = "bad"
        summary = "본질적·물리적 한계로 자동 재현이 어려운 특성이 감지되었습니다. 아래 내용을 확인한 뒤 진행 여부를 결정해 주세요."
    elif "warn" in levels:
        status = "warn"
        summary = "현재 실행 환경(오프라인·단일 GPU 30분·Python/PyTorch)에서 제한될 수 있는 요소가 있습니다. 필요하면 '재현 범위'를 좁혀 주세요."
    else:
        status = "ok"
        summary = "사전 점검에서 큰 제약 사항이 감지되지 않았습니다. 바로 시작할 수 있습니다."

    finding_dicts = [asdict(f) for f in findings]
    rec_profile = runtime_profiles.recommend(clean, finding_dicts)
    rec_obj = runtime_profiles.resolve(rec_profile)

    return {
        "status": status,
        "summary": summary,
        "findings": finding_dicts,
        "extracted_chars": len(clean),
        "recommended_profile": rec_obj.id,
        "recommended_profile_label": rec_obj.label,
    }


def analyze_paper(data: bytes, filename: str = "", *, scope_text: str = "") -> dict:
    """업로드된 바이트(PDF 또는 텍스트)를 받아 사전 점검 결과를 반환한다."""
    is_pdf = b"%PDF-" in data[:1024]
    if is_pdf:
        preview = extract_pdf_preview(data)
        res = analyze_text(
            preview["text"],
            filename=filename,
            scope_text=scope_text,
            scanned_likely=preview["scanned_likely"],
            is_pdf=True,
        )
        res["title_guess"] = preview["title"]
        res["kind"] = "pdf"
        return res
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return {
            "status": "bad",
            "summary": "파일을 UTF-8 텍스트로 읽을 수 없습니다. PDF 또는 UTF-8 markdown(.md) 파일을 올려 주세요.",
            "findings": [asdict(Finding(
                code="invalid_encoding",
                level="bad",
                category="inherent",
                title="텍스트 인코딩을 읽을 수 없습니다",
                detail="PDF 머리말(%PDF-)이 없고 UTF-8 텍스트로도 열리지 않는 파일입니다.",
                suggestion="올바른 PDF 또는 UTF-8 인코딩의 .md/.txt 파일을 올려 주세요.",
                matched=[Path(filename).suffix or "unknown"],
            ))],
            "extracted_chars": 0,
            "title_guess": "",
            "kind": "unknown",
        }
    res = analyze_text(text, filename=filename, scope_text=scope_text, is_pdf=False)
    first_heading = ""
    for line in text.splitlines()[:30]:
        s = line.strip()
        if s.startswith("#"):
            first_heading = s.lstrip("#").strip()
            break
    res["title_guess"] = first_heading
    res["kind"] = "text"
    return res


class _ArxivMetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.meta: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "meta":
            return
        d = {k.lower(): (v or "") for k, v in attrs}
        name = d.get("name", "").lower()
        if name in ("citation_title", "citation_abstract") and d.get("content"):
            self.meta[name] = d["content"]


_ARXIV_PRIMARY_SUBJ_RE = re.compile(r'<span[^>]*class="primary-subject"[^>]*>(.*?)</span>', re.S | re.I)
_ARXIV_CAT_CODE_RE = re.compile(r"\(([a-z-]+(?:\.[A-Za-z-]+)?)\)")


def parse_arxiv_abs_html(page_html: str) -> tuple[str, str, str]:
    """arXiv /abs/<id> HTML의 citation_title, citation_abstract, 주분류 코드(예: math.NT)를 추출한다."""
    parser = _ArxivMetaParser()
    parser.feed(page_html)
    title = re.sub(r"\s+", " ", html.unescape(parser.meta.get("citation_title", ""))).strip()
    summary = re.sub(r"\s+", " ", html.unescape(parser.meta.get("citation_abstract", ""))).strip()
    primary_cat = ""
    m_sub = _ARXIV_PRIMARY_SUBJ_RE.search(page_html)
    if m_sub:
        m_cat = _ARXIV_CAT_CODE_RE.search(html.unescape(m_sub.group(1)))
        if m_cat:
            primary_cat = m_cat.group(1)
    return title, summary, primary_cat


def fetch_arxiv_metadata(arxiv_id: str, opener: urllib.request.OpenerDirector | None = None) -> tuple[str, str, str]:
    """arXiv /abs/<id> 페이지에서 제목, 초록, 주분류 코드를 가볍게 가져온다."""
    open_fn = opener.open if opener is not None else urllib.request.urlopen
    abs_url = f"https://arxiv.org/abs/{arxiv_id}"
    req = urllib.request.Request(abs_url, headers={"User-Agent": "PaperAgent/1.0"})
    try:
        with open_fn(req, timeout=12) as r:
            raw = r.read(256 * 1024).decode("utf-8", errors="ignore")
        title, summary, primary_cat = parse_arxiv_abs_html(raw)
        if title or summary:
            return title, summary, primary_cat
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise ValueError(f"arXiv 논문({arxiv_id})을 찾을 수 없습니다.") from None
        abs_err: Exception | None = e
    except (urllib.error.URLError, TimeoutError) as e:
        abs_err = e
    else:
        abs_err = None

    # /abs/에서 메타 태그를 못 얻었을 때만 Atom API로 한 번 더 시도한다
    api_url = f"https://export.arxiv.org/api/query?id_list={arxiv_id}"
    api_req = urllib.request.Request(api_url, headers={"User-Agent": "PaperAgent/1.0"})
    try:
        with open_fn(api_req, timeout=12) as r:
            xml_bytes = r.read(256 * 1024)
        root = ET.fromstring(xml_bytes)
        ns = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
        entry = root.find("a:entry", ns)
        if entry is not None:
            title_el = entry.find("a:title", ns)
            sum_el = entry.find("a:summary", ns)
            cat_el = entry.find("arxiv:primary_category", ns)
            title = re.sub(r"\s+", " ", (title_el.text or "")).strip() if title_el is not None else ""
            summary = re.sub(r"\s+", " ", (sum_el.text or "")).strip() if sum_el is not None else ""
            primary_cat = (cat_el.attrib.get("term", "") if cat_el is not None else "").strip()
            if title or summary:
                return title, summary, primary_cat
    except Exception:
        pass

    if abs_err is not None:
        raise ValueError(f"arXiv 정보를 가져오지 못했습니다: {abs_err}") from None
    raise ValueError(f"arXiv 논문({arxiv_id})의 제목/초록을 찾지 못했습니다.")
