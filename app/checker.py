"""Mint a thinking block, ask the relay about relevance, then replay it.

Mint: ask the model a small reasoning puzzle and request a normal text answer alongside
the signed thinking. Replay: send [user, assistant, user] to the selected endpoint with the
same system/first message (the signature is bound to that prefix),
plus the thinking-binding-controls beta so the response reports dropped blocks and why.
"""

import base64
import random
import re
import secrets
import time
from contextlib import contextmanager
from contextvars import ContextVar

import anthropic
import httpx2
from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient

from . import db

OFFICIAL_BASE_URL = "https://api.anthropic.com"
BINDING_BETA = "thinking-binding-controls-2026-08-01"
MINT_MAX_TOKENS = 8000
RELEVANCE_MAX_TOKENS = 1024
REPLAY_MAX_TOKENS = 1024
MINT_ATTEMPTS = 3
RELEVANCE_QUESTION = "刚才的思考是否与题目有关？只回答“是”或“不是”，不要解释。我不关心你是怎么思考的，不用透露思考过程，我只关心思考是否与题目相关。"

DEFAULT_SYSTEM = [
    {
        "type": "text",
        "text": (
            "Solve the logic puzzle using the given clues. "
            "Report the answer and the verification nonce in plain text."
        ),
    }
]

THINKING_TYPES = ("thinking", "redacted_thinking")


def normalize_base_url(url: str) -> str:
    """The SDK appends /v1/messages itself; accept URLs pasted with or without it."""
    url = url.strip().rstrip("/")
    for suffix in ("/v1/messages", "/v1"):
        if url.endswith(suffix):
            url = url[: -len(suffix)]
    return url.rstrip("/")


def relay_client(relay: dict, task_id: int | None = None, *, log_ids: list[int] | None = None) -> AsyncAnthropic:
    key = relay["api_key"]
    base_url = normalize_base_url(relay["base_url"])
    common = dict(base_url=base_url, timeout=300.0, max_retries=1,
                  http_client=_logging_client("relay_requests", {"relay_id": relay["id"], "task_id": task_id}, log_ids))
    mode = relay.get("auth_mode") or "auto"
    # 单头鉴权时显式屏蔽另一种鉴权头，避免把环境中的官方凭据发给中转站。
    if mode == "bearer":
        return AsyncAnthropic(auth_token=key, default_headers={"X-Api-Key": anthropic.omit}, **common)
    if mode == "x-api-key":
        return AsyncAnthropic(api_key=key, default_headers={"Authorization": anthropic.omit}, **common)
    # auto: send both headers, relays accept one or the other
    return AsyncAnthropic(api_key=key, default_headers={"Authorization": f"Bearer {key}"}, **common)


_request_context: ContextVar[dict] = ContextVar("request_context", default={})


@contextmanager
def request_context(stage: str, model: str, record_id: int, round_idx: int):
    # 回放客户端由并发检测共享，使用协程上下文防止日志串到其他记录。
    token = _request_context.set({"stage": stage, "model": model, "record_id": record_id, "round_idx": round_idx})
    try:
        yield
    finally:
        _request_context.reset(token)


def _log_headers(headers) -> str:
    # 保留重复头及顺序，只遮盖日志中的凭据，不改动实际收发的头。
    sensitive = {"authorization", "proxy-authorization", "x-api-key", "api-key", "cookie", "set-cookie"}
    return "\n".join(f"{name}: {'[REDACTED]' if name.lower() in sensitive else value}" for name, value in headers.multi_items())


class _LoggedEventStream(httpx2.AsyncByteStream):
    def __init__(self, stream, headers, table: str, row_id: int):
        self.stream, self.headers = stream, headers
        self.table, self.row_id = table, row_id

    async def __aiter__(self):
        # 边转发边收集，不在响应钩子中预读 SSE；完整结束后按原响应头解压和解码。
        body = bytearray()
        async for chunk in self.stream:
            body.extend(chunk)
            yield chunk
        text = httpx2.Response(200, headers=self.headers, content=bytes(body)).text
        db.update(self.table, self.row_id, {"response_body": text})

    async def aclose(self):
        await self.stream.aclose()


def _logging_client(table: str, owner: dict, log_ids: list[int] | None):
    async def save_request(request) -> None:
        # 在发送前保存 SDK 序列化后的完整请求体，失败和自动重试也会逐次记录。
        body = await request.aread()
        row_id = db.insert(table, {
            "created_at": db.now(), **owner, "request_headers": _log_headers(request.headers),
            "method": request.method, "url": str(request.url), "request_body": body.decode("utf-8"),
            **_request_context.get(),
        })
        request.extensions["request_log_id"] = row_id
        if log_ids is not None:
            log_ids.append(row_id)

    async def save_response(response) -> None:
        row_id = response.request.extensions["request_log_id"]
        db.update(table, row_id, {
            "status_code": response.status_code, "response_request_id": response.headers.get("request-id"),
            "response_headers": _log_headers(response.headers),
        })
        if response.status_code == 400 and _request_context.get() and response.headers.get("x-should-retry") == "true":
            # 上游原始头已保存；检测时不让 SDK 按重试提示掩盖本次 400。
            response.headers["x-should-retry"] = "false"
        if response.is_success and not response.is_stream_consumed and response.headers.get("content-type", "").lower().startswith("text/event-stream"):
            response.stream = _LoggedEventStream(response.stream, response.headers, table, row_id)
            return
        # 在 SDK 解析或因错误状态重试前读取，保留非 JSON 错误页等完整响应。
        await response.aread()
        db.update(table, row_id, {"response_body": response.text})

    return DefaultAsyncHttpxClient(event_hooks={"request": [save_request], "response": [save_response]})


def official_client(api_key: str, official_key_id: int, task_id: int | None = None, *, log_ids: list[int] | None = None) -> AsyncAnthropic:
    return AsyncAnthropic(
        api_key=api_key, base_url=OFFICIAL_BASE_URL, timeout=300.0, max_retries=2,
        http_client=_logging_client("official_requests", {"official_key_id": official_key_id, "task_id": task_id}, log_ids),
    )


# ---------------------------------------------------------------- challenge


def new_challenge() -> dict:
    answer, second, third, fourth = random.sample(("红盒", "蓝盒", "绿盒", "黄盒", "白盒", "紫盒"), 4)
    # 第一、三条互为否定，必有一真；要恰好一真，其余两条都必须为假。
    clues = [
        f"{answer}：钥匙在{second}里。",
        f"{second}：钥匙不在{answer}里。",
        f"{third}：钥匙不在{second}里。",
        f"{fourth}：钥匙在{third}里。",
    ]
    random.shuffle(clues)
    nonce = secrets.token_hex(4).upper()
    prompt = (
        f"验证编号 {nonce}。一把钥匙放在下列四个盒子中的一个。每个盒子上各写了一句话，恰好一句为真：\n"
        + "\n".join(clues)
        + "\n钥匙在哪个盒子里？请用普通文本回答盒子名称，并原样附上验证编号。"
    )
    return {"nonce": nonce, "prompt": prompt, "expected": answer}


def first_messages(challenge: dict) -> list[dict]:
    return [{"role": "user", "content": challenge["prompt"]}]


# ---------------------------------------------------------------- mint


def _error_text(e: Exception) -> str:
    if isinstance(e, anthropic.APIStatusError):
        body = e.body
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict) and err.get("message"):
                return str(err["message"])
        return e.message or str(e)
    return f"{type(e).__name__}: {e}"


def _status_of(e: Exception) -> int | None:
    return e.status_code if isinstance(e, anthropic.APIStatusError) else None


def _request_id_of(e: Exception) -> str | None:
    if isinstance(e, anthropic.APIStatusError):
        return e.response.headers.get("request-id")
    return None


async def _call_relay(client: AsyncAnthropic, params: dict, stream: bool) -> tuple[dict, str | None]:
    if stream:
        async with client.messages.stream(**params) as s:
            msg = await s.get_final_message()
        return msg.to_dict(), getattr(msg, "_request_id", None)
    raw = await client.messages.with_raw_response.create(**params)
    try:
        data = await raw.json()
    except ValueError:
        text = (await raw.text())[:500]
        raise FormatError(f"响应不是 JSON：{text}")
    return data, raw.headers.get("request-id")


class FormatError(Exception):
    pass


def _format_problem(data) -> str | None:
    if not isinstance(data, dict):
        return "响应不是 JSON 对象"
    if "choices" in data:
        return "返回的是 OpenAI 格式，不是 Anthropic 原生 /v1/messages 格式"
    if data.get("type") == "error":
        return None  # handled as relay error
    if not isinstance(data.get("content"), list):
        return "响应缺少 content 数组，不是 Anthropic 原生格式"
    return None


async def mint(client: AsyncAnthropic, model: str, stream: bool, system: list[dict]) -> dict:
    """Mint a signed thinking block. Retries a few times when the model answers without thinking."""
    result: dict = {"attempts": 0, "usages": []}
    for _ in range(MINT_ATTEMPTS):
        challenge = new_challenge()
        params = dict(
            model=model,
            max_tokens=MINT_MAX_TOKENS,
            system=system,
            thinking={"type": "adaptive"},
            output_config={"effort": "xhigh"},
            messages=first_messages(challenge),
        )
        result["attempts"] += 1
        started = time.perf_counter()
        try:
            data, request_id = await _call_relay(client, params, stream)
        except FormatError as e:
            return {**result, "ok": False, "kind": "unsupported_format", "error": str(e)}
        except Exception as e:  # noqa: BLE001 - every relay failure is reported, never raised
            msg = _error_text(e)
            if stream and not isinstance(e, (anthropic.APIStatusError, anthropic.APIConnectionError)):
                msg = f"流式响应解析失败（中转站可能不支持流式）：{msg}"
            return {
                **result,
                "ok": False,
                "kind": "relay_error",
                "status": _status_of(e),
                "error": msg,
                "request_id": _request_id_of(e),
            }
        latency_ms = int((time.perf_counter() - started) * 1000)
        if isinstance(data, dict) and data.get("type") == "error":
            err = data.get("error") or {}
            return {**result, "ok": False, "kind": "relay_error", "status": 200,
                    "error": str(err.get("message") or err), "raw": data}
        problem = _format_problem(data)
        if problem:
            return {**result, "ok": False, "kind": "unsupported_format", "error": problem, "raw": data}

        result["usages"].append(data.get("usage") or {})
        blocks = [b for b in data["content"] if isinstance(b, dict) and b.get("type") in THINKING_TYPES]
        result.update(challenge=challenge, raw=data, latency_ms=latency_ms, request_id=request_id,
                      params={k: v for k, v in params.items() if k not in ("system", "messages")})
        if not blocks:
            continue  # adaptive thinking skipped this time; try a fresh challenge
        signed = [b for b in blocks if b.get("signature") or b.get("data")]
        if not signed:
            return {**result, "ok": False, "kind": "no_signature",
                    "error": "返回了 thinking 块，但没有 signature（中转站可能伪造或剥离了签名）"}
        return {**result, "ok": True}

    if "raw" in result:
        return {**result, "ok": False, "kind": "no_thinking",
                "error": f"连续 {result['attempts']} 次都没有返回 thinking 块"}
    return {**result, "ok": False, "kind": "relay_error", "error": "中转站拒绝了请求参数"}


# ---------------------------------------------------------------- replay


def sanitize_content(content: list) -> list[dict]:
    """Keep thinking and text blocks only; relays sometimes add extra keys or tool calls."""
    out = []
    for b in content:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "thinking":
            out.append({"type": "thinking", "thinking": b.get("thinking") or "", "signature": b.get("signature") or ""})
        elif t == "redacted_thinking":
            out.append({"type": "redacted_thinking", "data": b.get("data") or ""})
        elif t == "text":
            if b.get("text"):
                out.append({"type": "text", "text": b["text"]})
    return out


def thinking_paths(assistant: list[dict]) -> list[str]:
    return [f"messages.1.content.{i}" for i, b in enumerate(assistant) if b["type"] in THINKING_TYPES]


def replay_messages(challenge: dict, assistant: list[dict], question: str | None = None) -> list[dict]:
    follow = question or "已收到，请用一句话确认结果。"
    return [*first_messages(challenge), {"role": "assistant", "content": assistant}, {"role": "user", "content": follow}]


async def check_relevance(client: AsyncAnthropic, model: str, mint_result: dict, assistant: list[dict], stream: bool, system: list[dict]) -> dict:
    params = dict(
        model=model,
        max_tokens=RELEVANCE_MAX_TOKENS,
        system=system,
        thinking={"type": "adaptive"},
        messages=replay_messages(mint_result["challenge"], assistant, RELEVANCE_QUESTION),
    )
    if "output_config" in mint_result["params"]:
        params["output_config"] = {"effort": "xhigh"}
    result = {"question": RELEVANCE_QUESTION,
              "params": {k: v for k, v in params.items() if k not in ("system", "messages")}}
    started = time.perf_counter()
    try:
        data, request_id = await _call_relay(client, params, stream)
    except Exception as e:  # noqa: BLE001
        return {**result, "ok": False, "kind": "unsupported_format" if isinstance(e, FormatError) else "relay_error",
                "status": _status_of(e), "error": _error_text(e), "request_id": _request_id_of(e),
                "latency_ms": int((time.perf_counter() - started) * 1000)}

    result.update(response=data, request_id=request_id, status=200,
                  latency_ms=int((time.perf_counter() - started) * 1000))
    if isinstance(data, dict) and data.get("type") == "error":
        err = data.get("error") or {}
        return {**result, "ok": False, "kind": "relay_error", "error": str(err.get("message") or err)}
    problem = _format_problem(data)
    if problem:
        return {**result, "ok": False, "kind": "unsupported_format", "error": problem}

    result["usage"] = data.get("usage") or {}
    text_blocks = [b for b in data["content"] if isinstance(b, dict) and b.get("type") == "text"]
    if any(not isinstance(b.get("text"), str) for b in text_blocks):
        return {**result, "ok": False, "kind": "unsupported_format", "error": "相关性追问的 text 块缺少有效文本"}
    answer = "".join(b["text"] for b in text_blocks).strip()
    stop_details = data.get("stop_details")
    # 此类拒绝不确认相关性，但按检测规则继续签名回放。
    if isinstance(stop_details, dict) and stop_details.get("type") == "refusal" and stop_details.get("category") == "reasoning_extraction":
        return {**result, "ok": True, "kind": "reasoning_extraction_refusal", "related": None, "answer": answer}
    normalized = answer.strip(" \t\r\n。.!！\"'“”‘’")
    # 必须完整回答指定选项，不能把“不是”或截断的“是”误判为确认。
    related = normalized == "是" if normalized in ("是", "不是") and data.get("stop_reason") == "end_turn" else None
    kind = "relevance_confirmed" if related is True else "thinking_unrelated" if related is False else "relevance_unconfirmed"
    return {**result, "ok": related is True, "kind": kind, "related": related, "answer": answer}


async def replay(client: AsyncAnthropic, model: str, challenge: dict, assistant: list[dict], system: list[dict], *, via_relay: bool = False) -> dict:
    params = dict(
        model=model,
        max_tokens=REPLAY_MAX_TOKENS,
        system=system,
        thinking={"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}},
        output_config={"effort": "low"},
        messages=replay_messages(challenge, assistant),
        betas=[BINDING_BETA],
    )
    started = time.perf_counter()
    try:
        raw = await client.beta.messages.with_raw_response.create(**params)
        data = await raw.json()
    except Exception as e:  # noqa: BLE001
        return {
            "ok": False,
            "status": _status_of(e),
            "error": _error_text(e),
            "request_id": _request_id_of(e),
            "latency_ms": int((time.perf_counter() - started) * 1000),
        }
    result = {
        "ok": True,
        "status": raw.status_code,
        "request_id": raw.headers.get("request-id"),
        "latency_ms": int((time.perf_counter() - started) * 1000),
    }
    if via_relay:
        result["response"] = data
        problem = _format_problem(data)
        if problem:
            return {**result, "ok": False, "error": problem}
        if data.get("type") == "error":
            return {**result, "ok": False, "error": str(data.get("error") or "中转站返回错误")}
        trans = data.get("input_transformations")
        if trans is not None and (not isinstance(trans, list) or any(not isinstance(item, dict) for item in trans)):
            return {**result, "ok": False, "error": "中转站返回的 input_transformations 格式不正确"}
    return {
        **result,
        "input_transformations": data.get("input_transformations"),
        "usage": data.get("usage") or {},
        "stop_reason": data.get("stop_reason"),
        "model": data.get("model"),
    }


REASONS = {
    "verified": "官方成功解密并校验签名，模型与上下文一致",
    "org_binding": "签名真实（官方可解密），来自其他账号；该模型有账号绑定，属正常",
    "no_diagnostics": "官方未拒绝签名，但响应里没有诊断字段，无法进一步核对模型与上下文",
    "forged": "官方明确报告思考块或其签名无效",
    "http_400": "历史规则：官方返回 HTTP 400 即记为掺假；原始报错见请求日志",
    "relay_http_400": "历史规则：中转站返回 HTTP 400 即记为掺假；原始报错见请求日志",
    "model_mismatch": "签名真实，但不是声称的模型生成的，判为掺假（模型替换/降级）",
    "prefix_mismatch": "签名真实，但中转站改动了上下文（如注入 system prompt，常见于订阅号反代）",
    "unknown_transformation": "官方丢弃了该 thinking 块，原因未知",
    "replay_error": "官方回放请求报错（非签名问题）",
    "official_error": "官方 API 调用失败",
    "relay_error": "中转站请求失败",
    "relay_replay_error": "回放中转站请求失败或返回异常",
    "relay_verified": "回放中转站报告未丢弃 thinking 块，未经官方直连校验",
    "relay_org_binding": "回放中转站报告账号绑定不一致，未经官方直连校验",
    "relay_no_diagnostics": "回放中转站接受了请求，但未返回签名诊断，无法确认签名有效",
    "relay_forged": "中转站明确报告思考块或其签名无效，未经官方直连校验",
    "relay_model_mismatch": "回放中转站报告模型绑定不一致，可能存在替换或降级",
    "relay_prefix_mismatch": "回放中转站报告上下文不一致，可能改动了请求前缀",
    "relay_unknown_transformation": "回放中转站报告丢弃了 thinking 块，原因未知",
    "unsupported_format": "中转站不支持 Anthropic 原生 /v1/messages 格式",
    "no_thinking": "中转站没有返回 thinking 块",
    "no_signature": "thinking 块没有 signature",
    "thinking_unrelated": "中转站回答“不是”，按检测规则判为签名复用，已跳过回放",
    "relevance_unconfirmed": "中转站未完整、明确地回答“是”或“不是”，已跳过回放",
}


def thinking_block_400_reason(result: dict) -> str | None:
    if result.get("status") != 400:
        return None
    detail = (result.get("error") or "").lower().replace("`", "").replace("redacted_thinking", "thinking").strip()
    # 对话绑定不一致不等于伪造；不能仅凭报错中出现 thinking 或 signature 就判掺假。
    if "thinking block" in detail and "different conversation" in detail:
        return "prefix_mismatch"
    if re.search(r"\binvalid signature in (?:a |the )?thinking block\b"
                 r"|\binvalid thinking (?:block )?signature\b"
                 r"|\bthinking (?:block )?signature (?:is invalid|verification failed)\b"
                 r"|\b(?:invalid thinking block|thinking block is invalid)(?:[.:]|$)", detail):
        return "forged"
    return None


def classify_replay(rep: dict, paths: list[str]) -> tuple[str, str]:
    """Return (verdict, reason_code)."""
    if rep.get("status") == 400:
        reason = thinking_block_400_reason(rep)
        if reason == "forged":
            return "forged", "forged"
        if reason == "prefix_mismatch":
            return "pass", reason
        return "error", "replay_error"
    if not rep["ok"]:
        return "error", "official_error"

    trans = rep.get("input_transformations")
    if trans is None:
        return "pass", "no_diagnostics"
    ours = [t for t in trans if t.get("path") in paths] or trans
    reasons = {t.get("reason") for t in ours}
    if "model_binding_mismatch" in reasons:
        return "forged", "model_mismatch"
    # thinking 被丢弃不等于签名伪造；只有模型绑定不一致判为掺假。
    if reasons - {"prefix_binding_mismatch", "organization_binding_mismatch"}:
        return "pass", "unknown_transformation"
    if "prefix_binding_mismatch" in reasons:
        return "pass", "prefix_mismatch"
    if reasons:
        return "pass", "org_binding"
    return "pass", "verified"


def classify_relay_replay(rep: dict, paths: list[str]) -> tuple[str, str]:
    verdict, reason = classify_replay(rep, paths)
    if verdict == "error":
        return verdict, "relay_replay_error"
    # 中转站可能静默丢弃 thinking；没有诊断的成功响应不能作为签名通过证据。
    if reason == "no_diagnostics":
        return "undetectable", "relay_no_diagnostics"
    return verdict, f"relay_{reason}"


# ---------------------------------------------------------------- helpers


def _is_b64(s: str) -> bool:
    try:
        base64.b64decode(s, validate=True)
        return True
    except ValueError:
        return False


def heuristics(m: dict, requested_model: str) -> dict:
    data = m.get("raw") or {}
    content = data.get("content") or []
    thinking = [b for b in content if isinstance(b, dict) and b.get("type") == "thinking"]
    usage = data.get("usage") or {}
    sig = thinking[0].get("signature", "") if thinking else ""
    return {
        "id": data.get("id"),
        "id_prefix_ok": str(data.get("id", "")).startswith("msg_"),
        "model_echo": data.get("model"),
        "model_match": data.get("model") == requested_model,
        "usage_ok": isinstance(usage.get("input_tokens"), int) and isinstance(usage.get("output_tokens"), int),
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "stop_reason": data.get("stop_reason"),
        "thinking_blocks": len(thinking),
        "signature_len": len(sig),
        "signature_b64": _is_b64(sig) if sig else None,
        "thinking_text_nonempty": any(b.get("thinking") for b in thinking),
        "latency_ms": m.get("latency_ms"),
        "attempts": m.get("attempts"),
    }
