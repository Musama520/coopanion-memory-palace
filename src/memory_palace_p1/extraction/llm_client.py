"""零依赖 OpenAI-Compatible JSON LLM 客户端（严格脱敏，零密钥落盘）。"""

from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class LLMClientError(RuntimeError):
    """LLM 调用或配置错误（绝不携带原始密钥）。"""


@dataclass(frozen=True)
class OpenAICompatibleConfig:
    base_url: str
    model: str
    api_key: str
    temperature: float = 0.1
    max_tokens: int = 1500
    timeout_seconds: int = 45

    @classmethod
    def from_env(cls) -> "OpenAICompatibleConfig":
        base_url = os.environ.get("MEMORY_PALACE_BASE_URL", "").strip()
        model = os.environ.get("MEMORY_PALACE_MODEL", "").strip()
        api_key = os.environ.get("MEMORY_PALACE_API_KEY", "").strip()
        if not base_url or not model or not api_key:
            raise LLMClientError(
                "缺少环境变量：请设置 MEMORY_PALACE_BASE_URL、MEMORY_PALACE_MODEL 和 MEMORY_PALACE_API_KEY"
            )
        return cls(base_url=base_url, model=model, api_key=api_key)

    @classmethod
    def from_json_file(cls, path: str | Path) -> "OpenAICompatibleConfig":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise LLMClientError("模型配置文件必须为 JSON 对象")
        base_url = str(raw.get("base_url", "")).strip()
        model = str(raw.get("model", "")).strip()
        api_key = str(raw.get("api_key", "")).strip()
        if not api_key and raw.get("api_key_env"):
            api_key = os.environ.get(str(raw["api_key_env"]), "").strip()
        if not base_url or not model or not api_key:
            raise LLMClientError("模型配置缺少 base_url、model 或有效 api_key")
        opts = raw.get("request_options") or {}
        return cls(
            base_url=base_url,
            model=model,
            api_key=api_key,
            temperature=float(opts.get("temperature", 0.1)),
            max_tokens=int(opts.get("max_tokens", 1500)),
            timeout_seconds=int(opts.get("timeout_seconds", 45)),
        )


class OpenAICompatibleLLMClient:
    """OpenAI-Compatible `/chat/completions` JSON 客户端。"""

    def __init__(self, config: OpenAICompatibleConfig, trace_dir: Path | None = None):
        parsed = urllib.parse.urlsplit(config.base_url)
        if parsed.username or parsed.password or not parsed.hostname:
            raise LLMClientError("MODEL_ENDPOINT_INVALID")
        if parsed.scheme != "https" and not (
            parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1")
        ):
            raise LLMClientError("仅允许 https 或本机回环 http 模型端点")
        self.config = config
        self.endpoint = config.base_url.rstrip("/") + "/chat/completions"
        self.trace_dir = Path(trace_dir) if trace_dir is not None else None

    def complete_json(self, system_prompt: str, user_payload: dict[str, Any], call_id: str) -> dict[str, Any]:
        payload_text = json.dumps(user_payload, ensure_ascii=False, sort_keys=True)
        request_body = {
            "model": self.config.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": payload_text},
            ],
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
            "response_format": {"type": "json_object"},
        }
        encoded = json.dumps(request_body, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
        }
        started = time.monotonic()
        try:
            req = urllib.request.Request(self.endpoint, data=encoded, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=self.config.timeout_seconds) as resp:
                raw_bytes = resp.read(262_145)
                if len(raw_bytes) > 262_144:
                    raise LLMClientError("MODEL_RESPONSE_TOO_LARGE")
                body = json.loads(raw_bytes.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise LLMClientError(f"MODEL_HTTP_{exc.code}: {exc.reason}") from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise LLMClientError(f"MODEL_TRANSPORT_ERROR: {type(exc).__name__}") from None

        try:
            content = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise LLMClientError("MODEL_RESPONSE_INVALID") from None
        if not isinstance(content, str):
            raise LLMClientError("MODEL_RESPONSE_INVALID")

        cleaned = content.strip()
        if cleaned.startswith("```"):
            lines = cleaned.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            cleaned = "\n".join(lines).strip()

        try:
            parsed_json = json.loads(cleaned)
        except ValueError:
            raise LLMClientError("MODEL_JSON_INVALID") from None
        if not isinstance(parsed_json, dict):
            raise LLMClientError("MODEL_JSON_OBJECT_REQUIRED")

        if self.trace_dir is not None:
            self.trace_dir.mkdir(parents=True, exist_ok=True)
            req_hash = hashlib.sha256(encoded).hexdigest()[:16]
            trace_file = self.trace_dir / f"{call_id}_{req_hash}.json"
            # 严格脱敏：绝不写入 api_key 或 Authorization 请求头
            trace_data = {
                "call_id": call_id,
                "endpoint": self.endpoint,
                "model": self.config.model,
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "usage": body.get("usage"),
                "response": parsed_json,
            }
            trace_file.write_text(json.dumps(trace_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        return parsed_json
