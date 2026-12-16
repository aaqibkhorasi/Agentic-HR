"""Structured JSON logs for the tools and the interceptor.

One line per call with tenant_id, tool and latency_ms, so CloudWatch can
group by tenant. Never logs tokens, queries or results.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

logger = logging.getLogger("agentic_hr")
logger.setLevel(logging.INFO)


def log_event(event: str, **fields: Any) -> None:
    logger.info(json.dumps({"event": event, **fields}, default=str))


def elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def tool_name(context: Any) -> str:
    """The tool name the gateway sent, without its `<target>___` prefix."""
    custom = getattr(getattr(context, "client_context", None), "custom", None) or {}
    name = custom.get("bedrockAgentCoreToolName", "") if isinstance(custom, dict) else ""
    return str(name).split("___", 1)[-1]
