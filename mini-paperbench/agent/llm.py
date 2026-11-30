"""에이전트용 LLM 호출: 호출 수 상한, 기록(calls.jsonl), 재시도.

이어진 user 메시지는 보내기 전에 하나로 합친다. claude-bridge는 user 메시지가 여럿이면 대화 기록으로 바꿔 보내면서
system 프롬프트 끝에 안내문을 붙인다. 그러면 user 메시지가 하나인 호출과 system이 달라져 프롬프트 캐시를 같이 못 쓴다.
"""
import json
import os
import time
from pathlib import Path

from dotenv import load_dotenv
from openai import APIConnectionError, APITimeoutError, InternalServerError, OpenAI, RateLimitError
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

load_dotenv()

MAX_CALLS = 50  # run 하나의 호출 수 상한 (재시작해도 누적)


class CallLimitExceeded(RuntimeError):
    pass


def merge_user_messages(messages: list[dict]) -> list[dict]:
    """바로 이어진 user 메시지(글자만 있는 것)를 빈 줄로 이어 하나로 만든다. 다른 메시지는 그대로 둔다."""
    out: list[dict] = []
    for m in messages:
        if (out and m.get("role") == "user" and out[-1].get("role") == "user"
                and isinstance(m.get("content"), str) and isinstance(out[-1].get("content"), str)):
            out[-1] = {"role": "user", "content": f"{out[-1]['content']}\n\n{m['content']}"}
        else:
            out.append(m)
    return out


class LLM:
    def __init__(self, run_dir: Path):
        # 재시도는 tenacity만 맡는다(SDK 자체 재시도 2회가 겹치지 않게 끈다).
        # 제한 시간은 claude-bridge(BRIDGE_TIMEOUT_SECONDS=600)보다 길게 둬서 브리지가 먼저 답하게 한다.
        self.client = OpenAI(base_url=os.environ["LLM_BASE_URL"], api_key=os.environ["LLM_API_KEY"],
                             timeout=float(os.environ.get("LLM_CLIENT_TIMEOUT", "700")), max_retries=0)
        self.model = os.environ["LLM_MODEL"]
        self.log_path = run_dir / "calls.jsonl"

    def calls_so_far(self) -> int:
        return sum(1 for _ in self.log_path.open()) if self.log_path.exists() else 0

    @retry(
        retry=retry_if_exception_type((RateLimitError, APIConnectionError, APITimeoutError, InternalServerError)),
        wait=wait_exponential(multiplier=2, max=60),
        stop=stop_after_attempt(6),
        reraise=True,
    )
    def _create(self, **kwargs):
        return self.client.chat.completions.create(model=self.model, **kwargs)

    def chat(self, step: str, messages: list[dict], **kwargs) -> str:
        if self.calls_so_far() >= MAX_CALLS:
            raise CallLimitExceeded(f"call limit {MAX_CALLS} reached")
        t = time.time()
        resp = self._create(messages=merge_user_messages(messages), **kwargs)
        u = resp.usage
        details = getattr(u, "prompt_tokens_details", None)
        record = {
            "step": step,
            "input_tokens": u.prompt_tokens,
            "output_tokens": u.completion_tokens,
            "cached_tokens": (getattr(details, "cached_tokens", 0) or 0) if details else 0,
            "sec": round(time.time() - t, 2),
            "finish_reason": resp.choices[0].finish_reason,
        }
        with self.log_path.open("a") as f:
            f.write(json.dumps(record) + "\n")
        return resp.choices[0].message.content or ""
