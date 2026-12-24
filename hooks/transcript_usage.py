"""Read what a subagent actually used from its Claude Code transcript.

Used by track_tools.sh when an Agent tool call finishes. Standard library only,
because hooks run with whatever python3 is on the machine.
"""

from __future__ import annotations

import json
import os
import re


def subagent_transcript(event: dict) -> str | None:
    """Path of the finished subagent's own transcript, or None if there isn't one.

    A PostToolUse event's ``transcript_path`` is the *parent* conversation, so it is
    only used to locate the subagent's file. Falling back to it would charge the
    whole parent conversation to the subagent's ticket.
    """
    path = event.get("agent_transcript_path")
    if not path:
        result = event.get("tool_response")
        parent = event.get("transcript_path") or ""
        if not isinstance(result, dict) or not parent.endswith(".jsonl"):
            return None
        # A background agent has only just started: its usage isn't known yet.
        if result.get("status") == "async_launched":
            return None
        agent_id = str(result.get("agentId") or "")
        if not re.fullmatch(r"[\w-]+", agent_id):
            return None
        path = os.path.join(parent[: -len(".jsonl")], "subagents", f"agent-{agent_id}.jsonl")
    return path if os.path.isfile(path) else None


def _count(value) -> int:
    return value if isinstance(value, int) and value > 0 else 0


def read_requests(path: str) -> list[dict]:
    """One entry per API request in the transcript, in the shape the board expects.

    Claude Code writes one line per content block and repeats the request's usage on
    each, so lines are de-duplicated by message ID.
    """
    requests: dict[str, dict] = {}
    with open(path, encoding="utf-8", errors="replace") as f:
        for number, line in enumerate(f):
            try:
                message = json.loads(line).get("message")
                usage = message.get("usage")
                model = message.get("model")
            except (ValueError, AttributeError):
                continue
            # "<synthetic>" marks text Claude Code wrote itself, without an API call.
            if not isinstance(usage, dict) or model == "<synthetic>":
                continue
            cache_write = _count(usage.get("cache_creation_input_tokens"))
            by_ttl = usage.get("cache_creation")
            one_hour = _count(by_ttl.get("ephemeral_1h_input_tokens")) if isinstance(by_ttl, dict) else 0
            requests[message.get("id") or f"line-{number}"] = {
                "model": model,
                "speed": usage.get("speed"),
                "input_tokens": _count(usage.get("input_tokens")),
                "output_tokens": _count(usage.get("output_tokens")),
                "cache_read_tokens": _count(usage.get("cache_read_input_tokens")),
                "cache_write_tokens": cache_write,
                "cache_write_1h_tokens": min(one_hour, cache_write),
            }
    return list(requests.values())


def usage_for_event(event: dict) -> list[dict]:
    """Requests made by the subagent this hook event is about; empty if unknown."""
    path = subagent_transcript(event)
    return read_requests(path) if path else []
