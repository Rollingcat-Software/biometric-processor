"""The installed uniface MiniFASNet with everything real except the ONNX weights.

Crop, channel order, softmax and `SpoofingResult` are the library's own code, so a test
built on this double fails when a uniface upgrade changes any of them.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Callable

import numpy as np
from uniface.spoofing import MiniFASNet

# Output classes of the model: only class 1 is a live face.
PRINT, LIVE, REPLAY = 0, 1, 2


def probabilities(winner: int, confidence: float) -> list[float]:
    """Three class probabilities in which `winner` holds `confidence`."""
    result = [(1.0 - confidence) / 2.0] * 3
    result[winner] = confidence
    return result


def minifasnet(probabilities_for: Callable[[np.ndarray], list[float]]) -> MiniFASNet:
    """MiniFASNet V2 whose network answers `probabilities_for(input_tensor)`."""
    model = object.__new__(MiniFASNet)
    model.scale = 2.7
    model.input_size = (80, 80)
    model.input_name = "input"
    model.output_name = "output"
    model.session = SimpleNamespace(
        run=lambda _outputs, feeds: [np.log([probabilities_for(feeds["input"])])]
    )
    return model


def always(winner: int, confidence: float) -> MiniFASNet:
    """MiniFASNet that gives every picture the same verdict."""
    return minifasnet(lambda _tensor: probabilities(winner, confidence))
