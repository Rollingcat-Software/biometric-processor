"""The real MiniFASNet weights on known pictures (issue #225).

Pictures of faces do not belong in a public repository, so this runs only where somebody
has some. `LIVENESS_FRAMES_DIR` points at a folder with `live/` and `spoof/`, each holding
face crops as the face detector cuts them; `UNIFACE_CACHE_DIR` at the model cache.
"""

from __future__ import annotations

import os
from pathlib import Path

import cv2
import pytest

from app.infrastructure.ml.liveness.uniface_liveness_detector import UniFaceLivenessDetector

_FOLDER = os.environ.get("LIVENESS_FRAMES_DIR")

pytestmark = pytest.mark.skipif(
    not _FOLDER, reason="set LIVENESS_FRAMES_DIR to a folder with live/ and spoof/ face crops"
)


@pytest.mark.parametrize("kind", ["live", "spoof"])
async def test_known_frames_WhenJudgedByTheRealModel_ShouldGetTheirOwnLabel(kind):
    frames = [p for p in sorted(Path(_FOLDER, kind).iterdir()) if p.is_file()]
    assert frames, f"no {kind} frame in {_FOLDER}"
    detector = UniFaceLivenessDetector(liveness_threshold=70.0)

    verdicts = {p.name: await detector.check_liveness(cv2.imread(str(p))) for p in frames}

    wrong = {
        name: round(result.score, 1)
        for name, result in verdicts.items()
        if result.is_live is not (kind == "live") or result.details.get("indeterminate")
    }
    assert not wrong
