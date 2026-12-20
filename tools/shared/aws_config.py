"""Client settings for tool calls to Bedrock and S3 Vectors.

A throttle or a slow call is retried a few times, then fails fast so the tool's
`guarded` path can reply honestly inside the gateway's time limit.
"""

from __future__ import annotations

from typing import Final

from botocore.config import Config

TOOL_CLIENT_CONFIG: Final = Config(
    retries={"mode": "standard", "total_max_attempts": 3},
    connect_timeout=3,
    read_timeout=8,
)
