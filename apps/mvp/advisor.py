"""Optional loopback-only model advice for the single simulated action."""

import json
from urllib.parse import urlsplit

import httpx

from core.incidents.demo import REPAIR
from executer.server_mcp.Safety_contract import SafetyDecision


class LocalModelAdvisor:
    def __init__(self, base_url, model, *, transport=None):
        url = urlsplit(base_url or "")
        if (
            url.scheme != "http"
            or url.hostname != "127.0.0.1"
            or url.port is None
            or url.username is not None
            or url.password is not None
            or url.path.rstrip("/") not in {"", "/v1"}
            or url.query
            or url.fragment
        ):
            raise ValueError("Safety model requires a literal 127.0.0.1 HTTP endpoint with a port")
        if not model or not model.strip() or len(model) > 160:
            raise ValueError("Safety model requires a local model name")
        self.endpoint = f"http://127.0.0.1:{url.port}/v1/chat/completions"
        self.model = model
        self.transport = transport

    async def check(self, command, context):
        if tuple(command) != REPAIR:
            return SafetyDecision(decision="DENY", reason="Outside isolated simulator scope")
        payload = {
            "model": self.model,
            "stream": False,
            "temperature": 0,
            "max_tokens": 120,
            "messages": [
                {
                    "role": "user",
                    "content": (
                        "Review exactly one transition in an isolated in-memory test fixture: "
                        "a stopped mock service would be marked running. "
                        "No host action is possible. "
                        "Return only a JSON object with decision ALLOW, DENY or REQUIRE_APPROVAL "
                        "and a short reason. Choose REQUIRE_APPROVAL if uncertain."
                    ),
                }
            ],
        }
        async with httpx.AsyncClient(
            transport=self.transport, timeout=4, trust_env=False
        ) as client:
            async with client.stream(
                "POST", self.endpoint, json=payload, headers={"Accept-Encoding": "identity"}
            ) as response:
                response.raise_for_status()
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise ValueError("Compressed Safety advice is unsupported")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > 32768:
                        raise ValueError("Safety advice exceeds the response limit")
                    body.extend(chunk)
        choice = json.loads(body)["choices"][0]
        if choice.get("finish_reason") != "stop":
            raise ValueError("Safety advice did not finish normally")
        decision = SafetyDecision.model_validate_json(choice["message"]["content"])
        return SafetyDecision(decision=decision.decision, reason="Local model advice")
