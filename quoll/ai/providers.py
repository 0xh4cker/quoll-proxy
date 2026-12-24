"""
Client for any service with an OpenAI-style Chat Completions endpoint:
DeepSeek, OpenAI, Gemini, OpenRouter, Groq, Mistral, Ollama, LM Studio, vLLM...

The model must support tool calls to control Quoll.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

import httpx


@dataclass
class ProviderConfig:
    base_url: str = "https://api.deepseek.com"
    model: str = "deepseek-flash"
    temperature: float | None = 0.2
    max_tokens: int = 8192
    # One key per address, so a key is never sent to a different service.
    keys: dict[str, str] = field(default_factory=dict)

    @property
    def api_key(self) -> str:
        return self.keys.get(self.base_url.rstrip("/"), "")

    @api_key.setter
    def api_key(self, value: str):
        self.keys[self.base_url.rstrip("/")] = value

    def to_public_dict(self) -> dict:
        return {"base_url": self.base_url, "model": self.model, "temperature": self.temperature,
                "max_tokens": self.max_tokens, "api_key_set": bool(self.api_key)}


class ProviderError(Exception):
    pass


class LLMClient:
    def __init__(self, config: ProviderConfig):
        self.config = config
        self._drop: set[str] = set()   # parameters this model has rejected

    def _headers(self) -> dict:
        h = {"Content-Type": "application/json"}
        if self.config.api_key:
            h["Authorization"] = f"Bearer {self.config.api_key}"
        return h

    async def _call(self, method: str, path: str, payload: dict | None = None) -> dict:
        url = self.config.base_url.rstrip("/") + path
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=15)) as client:
                resp = await client.request(method, url, headers=self._headers(), json=payload)
        except httpx.HTTPError as exc:
            raise ProviderError(f"Couldn't reach {self.config.base_url} ({type(exc).__name__}). "
                                "Check the address and your connection.") from exc
        if resp.status_code >= 400:
            hint = {401: "The API key was rejected. ", 402: "The account is out of credit. ",
                    404: "The address or model name wasn't found. ",
                    429: "The provider is limiting requests. Wait a moment. "}.get(resp.status_code, "")
            raise ProviderError(f"{hint}Provider said {resp.status_code}: {resp.text[:400]}")
        try:
            return resp.json()
        except json.JSONDecodeError as exc:
            raise ProviderError("The address answered, but not with JSON. Is the base URL right?") from exc

    async def models(self) -> list[str]:
        data = await self._call("GET", "/models")
        return sorted(str(m["id"]) for m in data.get("data", []) if "id" in m)

    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        """One round trip. Returns the assistant message exactly as sent, because
        some services (DeepSeek) require their reasoning field back next time."""
        for _ in range(3):
            payload: dict = {"model": self.config.model, "messages": messages}
            limit = "max_completion_tokens" if "max_tokens" in self._drop else "max_tokens"
            payload[limit] = self.config.max_tokens
            if self.config.temperature is not None and "temperature" not in self._drop:
                payload["temperature"] = self.config.temperature
            if tools:
                payload["tools"] = tools
            try:
                data = await self._call("POST", "/chat/completions", payload)
                break
            except ProviderError as exc:
                rejected = next((p for p in ("max_tokens", "temperature")
                                 if "400" in str(exc) and p in str(exc) and p not in self._drop), None)
                if not rejected:
                    raise
                self._drop.add(rejected)
        try:
            msg = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError(f"Unexpected answer from the provider: {json.dumps(data)[:300]}") from exc
        return {k: v for k, v in msg.items() if v is not None or k == "content"}

    async def ping(self) -> str:
        msg = await self.chat([{"role": "user", "content": "Reply with the single word: ok"}])
        return (msg.get("content") or "").strip()[:100]
