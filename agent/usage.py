"""Token metering and the daily budget now live in tools.shared.usage.

This module is the same module under its old name, so the agent's imports (and any
patch of its attributes) keep working.
"""

from __future__ import annotations

import sys

from tools.shared import usage as _usage
from tools.shared.usage import *  # noqa: F403

sys.modules[__name__] = _usage
