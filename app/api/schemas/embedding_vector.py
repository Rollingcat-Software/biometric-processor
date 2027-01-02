"""The one rule for an embedding that a client computed itself."""

import math
from typing import List

# Embeddings are L2-normalised (each value at most 1); raw model output stays far below this.
EMBEDDING_MAX_ABS = 1_000.0


def validate_embedding_vector(values: List[float], dimension: int) -> List[float]:
    """Require the right length and finite values in a sane range.

    The length alone is not enough: 1e39 is a legal JSON number, but as a 32-bit float it
    is infinite, and a similarity computed from infinities is not a number.

    Raises:
        ValueError: when the vector cannot be a real embedding.
    """
    if len(values) != dimension:
        raise ValueError(f"embedding must have exactly {dimension} elements, got {len(values)}")
    if not all(math.isfinite(v) and abs(v) <= EMBEDDING_MAX_ABS for v in values):
        raise ValueError(
            f"embedding values must be finite and between -{EMBEDDING_MAX_ABS:g} "
            f"and {EMBEDDING_MAX_ABS:g}"
        )
    return values
