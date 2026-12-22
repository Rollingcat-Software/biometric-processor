"""What `UniFaceLivenessDetector` makes of the model's answer (issue #225).

uniface reports the confidence of the winning class. The detector used to compare that
number with the threshold whichever class had won, so a picture the model called fake
with 99% confidence passed as a live person.
"""

from __future__ import annotations

from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from uniface.spoofing import MiniFASNet
from uniface.types import SpoofingResult

from app.infrastructure.ml.liveness.uniface_liveness_detector import UniFaceLivenessDetector
from tests.unit.minifasnet_double import LIVE, PRINT, REPLAY, always, minifasnet, probabilities


def _picture() -> np.ndarray:
    """Smooth BGR gradient, different in every channel and at every edge."""
    across = np.linspace(0, 255, 160, dtype=np.uint8)
    down = np.linspace(0, 255, 200, dtype=np.uint8)
    blue = np.tile(across, (200, 1))
    red = np.tile(down[:, None], (1, 160))
    return np.dstack([blue, np.full_like(blue, 40), red])


async def _check(model, threshold: float = 70.0, image: np.ndarray | None = None):
    detector = UniFaceLivenessDetector(liveness_threshold=threshold)
    detector._model = model
    return await detector.check_liveness(_picture() if image is None else image)


def _answers(result) -> SimpleNamespace:
    return SimpleNamespace(predict=lambda _image, _bbox: result)


@pytest.mark.parametrize("attack", [PRINT, REPLAY])
@pytest.mark.parametrize("confidence", [0.70, 0.85, 0.99])
async def test_confident_spoof_WhenModelSaysFake_ShouldBeRejected(attack, confidence):
    result = await _check(always(attack, confidence))

    assert result.is_live is False
    assert result.score == pytest.approx(100 * (1 - confidence), abs=0.01)
    assert result.confidence == pytest.approx(1 - confidence, abs=1e-4)
    assert result.details["is_real"] is False


async def test_confident_live_WhenModelSaysReal_ShouldBeAccepted():
    result = await _check(always(LIVE, 0.99))

    assert result.is_live is True
    assert result.score == pytest.approx(99, abs=0.01)
    assert result.details["is_real"] is True


@pytest.mark.parametrize(
    ("is_real", "confidence", "score", "is_live"),
    [
        (True, 0.70, 70.0, True),
        (True, 0.69, 69.0, False),
        (True, 0.51, 51.0, False),
        (False, 0.51, 49.0, False),
        (False, 0.30, 70.0, False),
        (True, 1.0, 100.0, True),
        (False, 1.0, 0.0, False),
        (np.bool_(False), np.float32(0.99), 1.0, False),
    ],
)
async def test_threshold_WhenResultIsBorderline_ShouldFollowLiveProbability(
    is_real, confidence, score, is_live
):
    result = await _check(_answers(SpoofingResult(is_real=is_real, confidence=confidence)))

    assert result.score == pytest.approx(score, abs=1e-4)
    assert result.is_live is is_live


async def test_weak_spoof_WhenThresholdIsLow_ShouldStillBeRejected():
    """Three classes: fake can win with 40%, which leaves a score of 60."""
    result = await _check(always(PRINT, 0.40), threshold=50.0)

    assert result.score == pytest.approx(60, abs=0.01)
    assert result.is_live is False


@pytest.mark.parametrize(
    "answer",
    [
        None,
        [],
        0.99,
        (1, 0.99),
        ["real", 0.99],
        {"score": 0.99},
        {"label": "real", "confidence": 0.99},
        [SpoofingResult(is_real=True, confidence=0.99)],
        SimpleNamespace(score=0.99),
        SimpleNamespace(confidence=0.99),
        SimpleNamespace(is_real=True),
        SimpleNamespace(is_real=None, confidence=0.99),
        SimpleNamespace(is_real="fake", confidence=0.99),
        SimpleNamespace(is_real=1, confidence=0.99),
        SimpleNamespace(is_real=True, confidence=None),
        SimpleNamespace(is_real=True, confidence="0.99"),
        SimpleNamespace(is_real=True, confidence=True),
        SimpleNamespace(is_real=True, confidence=float("nan")),
        SimpleNamespace(is_real=True, confidence=99.0),
        SimpleNamespace(is_real=False, confidence=-0.5),
    ],
    ids=repr,
)
async def test_unknown_format_WhenFieldsAreMissingOrWrong_ShouldFailClosed(answer):
    result = await _check(_answers(answer), threshold=0.0)

    assert result.is_live is False
    assert result.score == 0.0
    assert result.details["fallback_reason"] == "unknown_result_format"
    # `indeterminate` would let the hybrid detector decide without the model.
    assert "indeterminate" not in result.details


async def test_colour_order_WhenPictureIsBgr_ShouldReachTheModelUnchanged():
    """The network judges a blue picture live and a red one fake.

    Swapped channels turn one into the other, and the verdict with it.
    """

    def blue_is_live(tensor: np.ndarray) -> list[float]:
        blue, red = tensor[0, 0].mean(), tensor[0, 2].mean()
        return probabilities(LIVE if blue > red else PRINT, 0.95)

    model = minifasnet(blue_is_live)
    blue_bgr = np.zeros((120, 120, 3), np.uint8)
    blue_bgr[..., 0] = 230

    assert (await _check(model, image=blue_bgr)).is_live is True
    assert (await _check(model, image=blue_bgr[..., ::-1].copy())).is_live is False


async def test_face_box_WhenPictureIsAFaceCrop_ShouldShowTheModelAllOfIt():
    seen = []

    def remember(tensor: np.ndarray) -> list[float]:
        seen.append(tensor)
        return probabilities(LIVE, 0.95)

    picture = _picture()
    await _check(minifasnet(remember), image=picture)

    # uniface leaves out at most one pixel row and column when the box is the picture.
    whole = cv2.resize(picture, (80, 80)).astype(np.float32).transpose(2, 0, 1)
    assert seen[0].shape == (1, 3, 80, 80)
    assert np.abs(seen[0][0] - whole).max() <= 4


def test_uniface_contract_WhenInstalledVersionChanges_ShouldStillWantBgr():
    """Trips on an upgrade that changes the input the detector relies on."""
    assert "image: Input image in BGR format" in MiniFASNet.predict.__doc__

    blue_bgr = np.zeros((100, 100, 3), np.uint8)
    blue_bgr[..., 0] = 200
    tensor = always(LIVE, 0.9).preprocess(blue_bgr, [0, 0, 100, 100])
    assert tensor[0, :, 0, 0].tolist() == [200.0, 0.0, 0.0]
