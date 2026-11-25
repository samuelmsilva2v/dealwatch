"""Mock Claude client for --dry-run and tests: returns API-shaped responses, costs nothing."""

from __future__ import annotations

import json
from types import SimpleNamespace


def _usage(inp: int, out: int, searches: int = 0):
    return SimpleNamespace(
        input_tokens=inp,
        output_tokens=out,
        cache_creation_input_tokens=0,
        cache_read_input_tokens=0,
        server_tool_use=SimpleNamespace(web_search_requests=searches),
    )


class _Messages:
    def __init__(self, owner: FakeAnthropic, kind: str):
        self.owner = owner
        self.kind = kind

    async def create(self, **kwargs):
        self.owner.requests.append((self.kind, kwargs))
        data = self.owner.next.get(self.kind)
        if data is None:
            raise AssertionError(f"unexpected paid {self.kind} call for this message")
        model = kwargs["model"]
        if self.kind == "triage":
            block = SimpleNamespace(type="text", text=json.dumps(data))
            return SimpleNamespace(
                content=[block], stop_reason="end_turn", model=model, usage=_usage(900, 150)
            )
        block = SimpleNamespace(type="tool_use", id="toolu_fake", name="submit_verdict", input=data)
        return SimpleNamespace(
            content=[block], stop_reason="tool_use", model=model, usage=_usage(6000, 700, 3)
        )


class FakeAnthropic:
    """Set `.next = {"triage": {...}, "judge": {...}}` before each message."""

    def __init__(self):
        self.next: dict = {}
        self.requests: list[tuple[str, dict]] = []
        self.messages = _Messages(self, "triage")
        self.beta = SimpleNamespace(messages=_Messages(self, "judge"))
