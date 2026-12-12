"""Language model requests and retries."""
from __future__ import annotations

import base64
import http.client
import http.cookiejar
import json
import logging
import math
import re
import shutil
import sqlite3
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime
from hikami_glossary import SEARCH_GUIDANCE, SearchTools, prompt_secrets, public_prompt_text, run_with_tools
from pathlib import Path
from streamclip.config import Settings
from typing import Any
from collections.abc import Callable
from streamclip.common import USER_AGENT, _redact_secret


class LLMTransientError(RuntimeError):
    """A model request may be repeated without replaying completed tool calls."""

    def __init__(self, message: str, retry_after: str = ""):
        super().__init__(message)
        self.retry_after = retry_after


def normalize_llm_endpoint(value: str) -> str:
    endpoint = value.strip().rstrip("/")
    try:
        parsed = urllib.parse.urlsplit(endpoint)
        port = parsed.port
        valid = (
            parsed.scheme in {"http", "https"} and parsed.hostname
            and parsed.username is None and parsed.password is None
            and not parsed.query and not parsed.fragment
            and not any(char.isspace() or ord(char) < 32 for char in endpoint)
            and port != 0
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("请填写有效的 AI API 地址，例如 https://api.example.com/v1（不要包含 Key、查询参数或 #）。")
    path = parsed.path
    for suffix in ("/chat/completions", "/models"):
        if path.endswith(suffix):
            path = path[:-len(suffix)].rstrip("/")
            break
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path or "/v1", "", ""))


class LLMClient:
    def __init__(self, settings: Settings, progress: Callable[[str], None] | None = None, *,
                 json_object: bool = False, on_usage: Callable[[str, str, dict], None] | None = None):
        self.settings = settings
        self.json_object = json_object
        self.on_usage = on_usage
        self.progress = progress or (lambda _message: None)
        self._backoff_lock = threading.Lock()
        self._retry_at = 0.0

    def list_models(self) -> list[str]:
        endpoint = normalize_llm_endpoint(self.settings.llm_endpoint)
        api_key = self.settings.llm_api_key.strip()
        if not api_key:
            raise ValueError("请填写 AI API Key。")
        if any(char.isspace() or ord(char) < 32 for char in api_key):
            raise ValueError("AI API Key 不能包含空白或控制字符，请检查粘贴内容。")
        request = urllib.request.Request(endpoint + "/models", headers={"Accept": "application/json", "User-Agent": USER_AGENT})
        # A redirect must never forward the user's Key to another address.
        request.add_unredirected_header("Authorization", f"Bearer {api_key}")
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                if response.geturl().rstrip("/") != request.full_url:
                    raise RuntimeError("AI 接口发生重定向，请填写服务商提供的最终 API 地址（到 /v1）。")
                raw = response.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                raise RuntimeError("模型列表响应过大，请检查 AI API 地址。")
            data = json.loads(raw.decode("utf-8-sig"))
        except urllib.error.HTTPError as exc:
            messages = {
                401: "AI API Key 无效或已失效，请检查 Key（HTTP 401）。",
                403: "没有获取模型列表的权限，请检查 AI API Key（HTTP 403）。",
                404: "找不到模型列表接口，请检查地址是否填写到 /v1（HTTP 404）。",
                429: "请求过于频繁或额度不足，请稍后重试（HTTP 429）。",
            }
            message = messages.get(exc.code, f"获取模型失败，AI 服务返回 HTTP {exc.code}，请稍后重试。")
            exc.close()
            raise RuntimeError(message) from exc
        except TimeoutError as exc:
            raise RuntimeError("连接 AI 接口超时，请检查网络后重试。") from exc
        except urllib.error.URLError as exc:
            message = "连接 AI 接口超时，请稍后重试。" if isinstance(exc.reason, TimeoutError) else "无法连接 AI 接口，请检查地址和网络。"
            raise RuntimeError(message) from exc
        except (OSError, http.client.HTTPException) as exc:
            raise RuntimeError("连接 AI 接口失败，请检查网络后重试。") from exc
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise RuntimeError("AI 接口没有返回有效的模型列表，请确认地址支持 /v1/models。") from exc
        items = data.get("data") if isinstance(data, dict) and not data.get("error") else None
        if not isinstance(items, list):
            raise RuntimeError("AI 接口返回的模型列表格式不正确，请确认地址支持 /v1/models。")
        models = set()
        for item in items:
            model = item.get("id") if isinstance(item, dict) else None
            if isinstance(model, str) and model.strip() and not any(ord(char) < 32 for char in model):
                models.add(model.strip())
        if not models:
            raise RuntimeError("接口已连接，但没有返回可选模型，请确认该 Key 已开通模型权限。")
        return sorted(models, key=lambda model: (model.casefold(), model))

    def chat(self, prompt: str, system: str = "") -> str:
        secrets = prompt_secrets(self.settings)
        prompt, system = public_prompt_text(prompt, secrets), public_prompt_text(system, secrets)
        provider = str(self.settings.llm_provider or "openai").strip().lower()
        if provider in {"cli", "claude-cli", "codex-cli"}:
            command = "claude" if provider in {"cli", "claude-cli"} else "codex"
            executable = shutil.which(command)
            if not executable:
                raise RuntimeError(f"找不到 {command} CLI")
            full_prompt = (system + "\n\n" if system else "") + prompt
            try:
                completed = subprocess.run([executable, "-p", full_prompt], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"{command} CLI 请求超时") from exc
            if completed.returncode != 0:
                raise RuntimeError(f"{command} CLI 请求失败：{completed.stderr[-800:]}")
            return completed.stdout.strip()
        toolkit = SearchTools(self.settings)
        messages = [{"role": "user", "content": prompt}]
        if toolkit.definitions():
            return run_with_tools(
                lambda history, tools: self._generate(history, system + SEARCH_GUIDANCE, tools),
                messages, toolkit, self.settings.mcp_max_tool_rounds, self.progress,
            )
        return str(self._generate(messages, system, []).get("content") or "")

    def vision(self, prompt: str, image_path: Path) -> str:
        if str(self.settings.llm_provider).lower() in {"cli", "claude-cli", "codex-cli"}:
            raise RuntimeError("画面复核需要支持图片的 AI API，请在语音与 AI 中连接模型")
        encoded = base64.b64encode(image_path.read_bytes()).decode("ascii")
        if str(self.settings.llm_provider).lower() in {"anthropic", "claude"}:
            content = [{"type": "text", "text": prompt}, {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": encoded}}]
        else:
            content = [{"type": "text", "text": prompt}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + encoded}}]
        return str(self._generate([{"role": "user", "content": content}], "你是事实严谨的直播视频编辑。", []).get("content") or "")

    def _read_stream(self, response: Any) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "assistant", "content": ""}
        calls: dict[int, dict[str, Any]] = {}
        usage = None
        size, finished = 0, False
        finish_reason = None
        last_progress = time.monotonic()
        started = last_progress
        while True:
            line = response.readline(1_000_001)
            if not line:
                break
            if time.monotonic() - started > 900:
                raise LLMTransientError("AI 流式响应超时")
            size += len(line)
            if size > 4_000_000 or len(line) > 1_000_000:
                raise RuntimeError("AI 流式响应过大")
            if time.monotonic() - last_progress > 10:
                self.progress("AI 正在生成内容…")
                last_progress = time.monotonic()
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if not data:
                continue
            if data == b"[DONE]":
                finished = True
                break
            event = json.loads(data)
            if not isinstance(event, dict):
                raise RuntimeError("AI 流式响应格式异常")
            if event.get("error"):
                raise self._response_error(event["error"], "AI 流式响应返回错误，未采用不完整结果", retry_after=str(getattr(response, "headers", {}).get("Retry-After", "")))
            if isinstance(event.get("usage"), dict):
                usage = event["usage"]
            for choice in event.get("choices") or []:
                if int(choice.get("index", 0)) != 0:
                    continue
                delta = choice.get("delta") or {}
                message["content"] += str(delta.get("content") or "")
                for part in delta.get("tool_calls") or []:
                    index = int(part.get("index", 0))
                    if not 0 <= index < 32:
                        raise RuntimeError("AI 工具调用数量异常")
                    call = calls.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                    if part.get("id"):
                        call["id"] = str(part["id"])
                    for field in ("name", "arguments"):
                        call["function"][field] += str((part.get("function") or {}).get(field) or "")
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
                    finished = True
        if not finished:
            raise LLMTransientError("AI 流式连接中断，未采用不完整结果")
        if calls:
            message["tool_calls"] = [calls[index] for index in sorted(calls)]
        return {"choices": [{"message": message, "finish_reason": finish_reason}], "usage": usage}

    def _response_error(self, error: Any, prefix: str, status: int = 0, retry_after: str = "") -> RuntimeError:
        fields = error if isinstance(error, dict) else {"message": str(error)}
        labels = " ".join(str(fields.get(key) or "") for key in ("code", "type", "status", "message")).lower()
        # Explicit credential/quota/input failures outrank generic server/rate
        # limit labels: another paid request cannot repair these conditions.
        permanent = any(label in labels for label in (
            "insufficient_quota", "billing", "invalid_api_key", "incorrect api key", "invalid api key",
            "authentication", "unauthorized", "permission", "access denied", "forbidden",
            "invalid_request", "invalid request", "context_length", "maximum context", "model_not_found",
            "余额不足", "额度不足", "鉴权失败",
        ))
        transient = status in {408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 529} or any(label in labels for label in (
            "overloaded", "busy", "rate_limit", "rate limit", "too many requests",
            "temporarily unavailable", "service_unavailable", "service unavailable", "server_error", "server error",
            "internal_error", "internal error", "timeout", "timed out", "服务繁忙", "系统繁忙", "限流",
        )) or str(fields.get("code") or fields.get("status") or "") in {"408", "429", "500", "502", "503", "504", "529"}
        detail = _redact_secret(fields.get("message") or fields.get("code") or error, self.settings.llm_api_key)[:300]
        message = f"{prefix}：{detail}"
        if transient and not permanent and status not in {400, 401, 403, 404, 422}:
            return LLMTransientError(message, retry_after)
        return RuntimeError(message)

    def _generate(self, messages: list[dict], system: str, tools: list[dict]) -> dict:
        # Retry only this model turn, never the surrounding tool loop. A new
        # stream parser discards all text/tool fragments from a failed attempt.
        for attempt in range(3):
            while True:
                with self._backoff_lock:
                    remaining = math.ceil(self._retry_at - time.monotonic())
                if remaining <= 0:
                    break
                self.progress(f"AI 服务冷却中，{remaining} 秒后继续请求")
                time.sleep(min(5, remaining))
            try:
                return self._generate_once(messages, system, tools)
            except LLMTransientError as exc:
                try:
                    retry_after = float(exc.retry_after)
                except ValueError:
                    try:
                        retry_after = parsedate_to_datetime(exc.retry_after).timestamp() - time.time()
                    except (ValueError, TypeError, OverflowError):
                        retry_after = 0.0
                delay = min(60, math.ceil(max(10 * 2 ** attempt, retry_after if math.isfinite(retry_after) else 0)))
                if attempt < 2 or exc.retry_after:
                    with self._backoff_lock:
                        self._retry_at = max(self._retry_at, time.monotonic() + delay)
                if attempt == 2:
                    raise RuntimeError(f"AI 临时请求错误，已尝试 3 次仍失败：{exc}") from exc
                self.progress(f"{exc}；{delay} 秒后重试当前请求（第 {attempt + 2}/3 次）")

    def _generate_once(self, messages: list[dict], system: str, tools: list[dict]) -> dict:
        model = self.settings.llm_model.strip()
        if not model:
            raise RuntimeError("未配置 LLM 模型名称")
        anthropic = str(self.settings.llm_provider).lower() in {"anthropic", "claude"}
        key = self.settings.llm_api_key.strip()
        if any(char.isspace() or ord(char) < 32 for char in key):
            raise ValueError("AI API Key 不能包含空白或控制字符。")
        headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
        if anthropic:
            endpoint = self.settings.llm_endpoint.strip().rstrip("/") or "https://api.anthropic.com"
            url = endpoint if endpoint.endswith("/messages") else endpoint + ("/messages" if endpoint.endswith("/v1") else "/v1/messages")
            converted = []
            for message in messages:
                if message["role"] == "tool":
                    item = {"type": "tool_result", "tool_use_id": message["tool_call_id"], "content": message["content"]}
                    if converted and converted[-1]["role"] == "user" and isinstance(converted[-1]["content"], list):
                        converted[-1]["content"].append(item)
                    else:
                        converted.append({"role": "user", "content": [item]})
                elif message.get("tool_calls"):
                    content = [{"type": "text", "text": message["content"]}] if message.get("content") else []
                    content.extend({"type": "tool_use", "id": call["id"], "name": call["function"]["name"], "input": json.loads(call["function"]["arguments"])} for call in message["tool_calls"])
                    converted.append({"role": "assistant", "content": content})
                else:
                    converted.append({"role": message["role"], "content": message["content"]})
            payload = {"model": model, "max_tokens": self.settings.anthropic_max_tokens, "messages": converted}
            if system:
                payload["system"] = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
            if tools:
                payload["tools"] = [{"name": item["function"]["name"], "description": item["function"]["description"], "input_schema": item["function"]["parameters"]} for item in tools]
            headers["anthropic-version"] = "2023-06-01"
        else:
            url = normalize_llm_endpoint(self.settings.llm_endpoint) + "/chat/completions"
            history = ([{"role": "system", "content": system}] if system else []) + messages
            payload = {"model": model, "messages": history, "temperature": 0.2, "stream": True}
            official = urllib.parse.urlsplit(url).hostname == "api.openai.com"
            if official:
                payload["stream_options"] = {"include_usage": True}
            # Proxies and unrecognized models must opt in to this optional parameter.
            known_json = official and re.fullmatch(r"(?:gpt-4o(?:-mini)?|gpt-4\.1(?:-mini|-nano)?|gpt-4-turbo|gpt-3\.5-turbo-(?:1106|0125))(?:-\d{4}-\d{2}-\d{2})?", model)
            if self.json_object and (self.settings.llm_json_mode == "on" or self.settings.llm_json_mode == "auto" and known_json):
                payload["response_format"] = {"type": "json_object"}
            if tools:
                payload["tools"] = tools
        request = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
        if key:
            request.add_unredirected_header("x-api-key" if anthropic else "Authorization", key if anthropic else f"Bearer {key}")
        try:
            # Attaching glossary search tools must not shorten the model's
            # response deadline for a long transcript to 90 seconds.
            with urllib.request.urlopen(request, timeout=900) as response:
                if response.geturl().rstrip("/") != request.full_url.rstrip("/"):
                    raise RuntimeError("AI 接口发生重定向，请填写最终 API 地址。")
                if "text/event-stream" in str(getattr(response, "headers", {}).get("Content-Type", "")).lower():
                    data = self._read_stream(response)
                else:
                    raw = response.read(4_000_001)
                    if len(raw) > 4_000_000:
                        raise RuntimeError("AI 响应过大。")
                    data = json.loads(raw.decode("utf-8-sig"))
                if isinstance(data, dict) and data.get("error"):
                    raise self._response_error(data["error"], "AI 响应返回错误", retry_after=str(getattr(response, "headers", {}).get("Retry-After", "")))
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read(1200).decode("utf-8", errors="replace")
            except (OSError, http.client.HTTPException):
                detail = str(exc.reason)
            finally:
                exc.close()
            try:
                body = json.loads(detail)
                error = body.get("error", body) if isinstance(body, dict) else detail
            except ValueError:
                error = detail
            raise self._response_error(error, f"AI 请求失败 HTTP {exc.code}", exc.code, str(exc.headers.get("Retry-After", "")) if exc.headers else "") from exc
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            if isinstance(exc, ssl.SSLCertVerificationError) or isinstance(getattr(exc, "reason", None), ssl.SSLCertVerificationError):
                raise RuntimeError(f"AI TLS 证书校验失败: {_redact_secret(exc, key)}") from exc
            raise LLMTransientError(f"AI 网络请求失败: {_redact_secret(exc, key)}") from exc
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise RuntimeError("AI 返回格式异常。") from exc
        try:
            if not isinstance(data, dict):
                raise TypeError("response")
            reported = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            details = reported.get("prompt_tokens_details")
            counts = {
                "input_tokens": reported.get("input_tokens" if anthropic else "prompt_tokens"),
                "output_tokens": reported.get("output_tokens" if anthropic else "completion_tokens"),
                "cache_read_tokens": reported.get("cache_read_input_tokens") if anthropic else details.get("cached_tokens") if isinstance(details, dict) else None,
                "cache_write_tokens": reported.get("cache_creation_input_tokens") if anthropic else None,
            }
            usage = {key: value if type(value) is int and 0 <= value < 2**63 else None for key, value in counts.items()}
            provider = "anthropic" if anthropic else "openai"
            logging.info("AI token usage provider=%s model=%s %s", provider, model, usage)
            if self.on_usage:
                try:
                    self.on_usage(provider, model, usage)
                except sqlite3.Error:
                    logging.exception("写入录播 AI 用量失败")
            if anthropic:
                if data.get("stop_reason") == "max_tokens":
                    raise RuntimeError("AI 输出达到长度上限，请调整模型后重试。")
                blocks = data["content"]
                if not isinstance(blocks, list):
                    raise TypeError("content")
                return {
                    "content": "\n".join(str(item["text"]) for item in blocks if item.get("type") == "text"),
                    "tool_calls": [{"id": item["id"], "type": "function", "function": {"name": item["name"], "arguments": json.dumps(item["input"], ensure_ascii=False)}} for item in blocks if item.get("type") == "tool_use"],
                }
            choice = data["choices"][0]
            if choice.get("finish_reason") == "length":
                raise RuntimeError("AI 输出达到长度上限，请调整模型后重试。")
            result = choice["message"]
            if not isinstance(result, dict) or not (isinstance(result.get("content"), str) or isinstance(result.get("tool_calls"), list)):
                raise TypeError("message")
            return result
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError("AI 返回格式异常。") from exc
