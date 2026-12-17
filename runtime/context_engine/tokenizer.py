"""Deterministic token estimation for context compilation and budget accounting."""

from __future__ import annotations

import math


def estimate_tokens(text: str, chars_per_token: float = 3.8) -> int:
    """Estimate tokens deterministically for any emitted text block.

    Empty strings cost 0 tokens. Non-empty strings cost at least 1 token.
    Uses math.ceil so budgets are conservative rather than under-counting.
    """
    if not text:
        return 0
    return max(1, math.ceil(len(text) / chars_per_token))
