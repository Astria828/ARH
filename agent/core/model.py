from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from langchain_openai import ChatOpenAI
from openai import APIConnectionError, APIStatusError, APITimeoutError, DefaultAsyncHttpxClient, DefaultHttpxClient
from pydantic import SecretStr

SOCKS_DEPENDENCY_MESSAGE = "模型服务使用 SOCKS 代理，但当前 Python 环境缺少 socksio。请安装项目依赖或检查代理设置。"


@dataclass(frozen=True)
class ModelContext:
    """Immutable configuration and in-memory credential for one accepted run."""

    profile_id: str
    name: str
    provider: str
    protocol: str
    base_url: str
    model: str
    capabilities: Mapping[str, bool]
    request_options: Mapping[str, Any]
    api_key: SecretStr | None = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "capabilities", MappingProxyType(dict(self.capabilities)))
        object.__setattr__(self, "request_options", MappingProxyType(dict(self.request_options)))

    def snapshot(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "name": self.name,
            "provider": self.provider,
            "protocol": self.protocol,
            "base_url": self.base_url,
            "model": self.model,
            "capabilities": dict(self.capabilities),
            "request_options": dict(self.request_options),
        }


def _strip_authorization(request) -> None:
    request.headers.pop("Authorization", None)


async def _strip_async_authorization(request) -> None:
    _strip_authorization(request)


def make_main_model(context: ModelContext) -> ChatOpenAI:
    return _make_model(context, streaming=True)


def _make_model(
    context: ModelContext,
    *,
    streaming: bool,
    token_limit: int | None = None,
    timeout_limit: float | None = None,
) -> ChatOpenAI:
    options = context.request_options
    max_tokens = options.get("max_tokens")
    if token_limit is not None:
        max_tokens = min(max_tokens or token_limit, token_limit)
    timeout = options.get("timeout_s", 60)
    if timeout_limit is not None:
        timeout = min(timeout, timeout_limit)

    # The SDK requires a non-empty value. For unauthenticated endpoints HTTPX
    # strips the placeholder before transport and no environment key is used.
    http_options = {"follow_redirects": False, "timeout": timeout}
    if context.api_key is None:
        sync_options = {**http_options, "event_hooks": {"request": [_strip_authorization]}}
        async_options = {**http_options, "event_hooks": {"request": [_strip_async_authorization]}}
    else:
        sync_options = async_options = http_options
    return ChatOpenAI(
        model=context.model,
        base_url=context.base_url,
        api_key=context.api_key or SecretStr("arh-unauthenticated"),
        temperature=options.get("temperature"),
        max_tokens=max_tokens,
        timeout=timeout,
        max_retries=0,
        streaming=streaming,
        stream_usage=False,
        use_responses_api=False,
        openai_proxy=None,
        http_client=DefaultHttpxClient(**sync_options),
        http_async_client=DefaultAsyncHttpxClient(**async_options),
    )


_PROBE_TOOL = {
    "type": "function",
    "function": {
        "name": "arh_connection_check",
        "description": "Confirm the connection test. This function has no external effects.",
        "parameters": {"type": "object", "properties": {}},
    },
}


def probe_model(context: ModelContext) -> dict[str, dict[str, Any]]:
    """Check three protocol capabilities with synthetic messages and no tool execution."""
    try:
        model = _make_model(context, streaming=True, token_limit=128, timeout_limit=10)
    except Exception as exc:
        message = (
            SOCKS_DEPENDENCY_MESSAGE if isinstance(exc, ImportError) and "socksio" in str(exc).lower()
            else "无法初始化模型客户端，请检查地址和模型配置。"
        )
        return {
            kind: {"ok": False, "message": message}
            for kind in ("text", "streaming", "tools")
        }

    prompt = "Reply with the word OK."
    try:
        return {
            "text": _check_probe(lambda: bool(model.invoke(prompt, stream=False).text.strip()), "该模型未返回文本。"),
            "streaming": _check_probe(lambda: _has_streaming_text(model, prompt), "该模型未返回流式文本。"),
            "tools": _check_probe(lambda: _has_tool_call(model), "该模型未返回有效的工具调用。"),
        }
    finally:
        if model.http_client is not None:
            model.http_client.close()


def _has_streaming_text(model: ChatOpenAI, prompt: str) -> bool:
    seen_text = False
    with closing(model.stream(prompt, stream=True)) as chunks:
        for chunk in chunks:
            seen_text = bool(chunk.text.strip()) or seen_text
    return seen_text


def _has_tool_call(model: ChatOpenAI) -> bool:
    response = None
    with closing(model.bind_tools([_PROBE_TOOL]).stream(
        "Call the arh_connection_check function with no arguments.", stream=True,
    )) as chunks:
        for chunk in chunks:
            response = chunk if response is None else response + chunk
    return response is not None and any(
        call["name"] == "arh_connection_check" and call["args"] == {} for call in response.tool_calls
    )


def _check_probe(operation, missing: str) -> dict[str, Any]:
    try:
        return {"ok": True} if operation() else {"ok": False, "message": missing}
    except APITimeoutError:
        message = "模型服务请求超时。"
    except APIConnectionError:
        message = "无法连接模型服务，请检查 Base URL 和网络。"
    except APIStatusError as exc:
        if exc.status_code in (401, 403):
            message = "模型服务拒绝访问，请检查 API Key 和模型权限。"
        elif getattr(exc, "code", None) in ("model_not_found", "invalid_model"):
            message = "模型服务找不到该模型，请检查模型名。"
        elif exc.status_code == 404:
            message = "找不到模型或 Chat Completions 接口，请检查模型名和 Base URL。"
        elif exc.status_code == 429:
            message = "模型服务限制请求，请检查配额或稍后重试。"
        elif exc.status_code in (400, 422):
            message = "模型服务拒绝该请求，请检查请求参数及模型是否支持此能力。"
        else:
            message = f"模型服务返回 HTTP {exc.status_code}。"
    except Exception:
        message = "模型响应格式不符合 Chat Completions 协议。"
    # Provider errors can quote request credentials or full response bodies.
    return {"ok": False, "message": message}
