"""A spoof verdict of the model ends as a rejection for everybody who reads it (#225).

Each test runs a consumer with the real `UniFaceLivenessDetector` and the library's own
result handling; only the network output is given (`minifasnet_double`). The verdict is
"fake" with 99% confidence, the case that used to pass as a live person.
"""

from __future__ import annotations

import base64
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import cv2
import numpy as np
import pytest
from fastapi import BackgroundTasks, HTTPException, UploadFile
from starlette.datastructures import Headers

from app.api.routes import enrollment as enrollment_routes
from app.api.routes import liveness as liveness_routes
from app.api.routes import verification as verification_routes
from app.application.use_cases import check_liveness as check_liveness_module
from app.application.use_cases.check_liveness import CheckLivenessUseCase
from app.application.use_cases.enroll_multi_image import EnrollMultiImageUseCase
from app.application.use_cases.live_camera_analysis import LiveCameraAnalysisUseCase
from app.application.use_cases.verify_puzzle import VerifyPuzzleUseCase
from app.domain.entities.face_detection import FaceDetectionResult
from app.domain.entities.liveness_result import LivenessResult
from app.domain.exceptions.liveness_errors import LivenessCheckFailedError
from app.infrastructure.ml.liveness.hybrid_liveness_detector import HybridLivenessDetector
from app.infrastructure.ml.liveness.uniface_liveness_detector import UniFaceLivenessDetector
from tests.unit.minifasnet_double import LIVE, PRINT, REPLAY, always

USER = "11111111-1111-1111-1111-111111111111"


def _detector(winner: int = PRINT, confidence: float = 0.99, model=None) -> UniFaceLivenessDetector:
    detector = UniFaceLivenessDetector(liveness_threshold=70.0)
    detector._model = model or always(winner, confidence)
    return detector


def _picture() -> np.ndarray:
    return np.random.default_rng(1).integers(60, 200, (200, 200, 3), dtype=np.uint8)


@pytest.fixture
def picture_path(tmp_path) -> str:
    path = tmp_path / "face.png"
    cv2.imwrite(str(path), _picture())
    return str(path)


def _face_detector() -> Mock:
    # The other anti-spoof model sees nothing wrong, so only MiniFASNet can object.
    return Mock(
        detect=AsyncMock(
            return_value=FaceDetectionResult(
                found=True,
                bounding_box=(20, 20, 160, 160),
                landmarks=None,
                confidence=0.95,
                antispoof_score=0.99,
                antispoof_label="real",
            )
        )
    )


@pytest.fixture
def use_case(monkeypatch):
    """`CheckLivenessUseCase` around a detector with the given verdict."""
    monkeypatch.setattr(
        check_liveness_module,
        "extract_face_signal_metrics",
        lambda **_: Mock(to_dict=lambda: {}),
    )

    def build(winner: int = PRINT, confidence: float = 0.99) -> CheckLivenessUseCase:
        return CheckLivenessUseCase(
            detector=_face_detector(), liveness_detector=_detector(winner, confidence)
        )

    return build


@pytest.mark.parametrize("policy", ["conservative", "optimistic"])
async def test_check_liveness_WhenModelSaysFake_ShouldReject(
    use_case, picture_path, monkeypatch, policy
):
    monkeypatch.setattr(check_liveness_module.settings, "LIVENESS_VERDICT_POLICY", policy)

    assert (await use_case().execute(picture_path)).is_live is False
    assert (await use_case(LIVE).execute(picture_path)).is_live is True


def _upload(routes, picture_path):
    storage = Mock(save_temp=AsyncMock(return_value=picture_path), cleanup=AsyncMock())
    file = UploadFile(
        io.BytesIO(b"x"), filename="f.png", headers=Headers({"content-type": "image/png"})
    )
    return storage, file, patch.object(routes, "validate_image_file", return_value="png")


async def test_verify_WhenModelSaysFake_ShouldRefuseBeforeMatching(use_case, picture_path):
    matcher = Mock(execute=AsyncMock())
    storage, file, valid_file = _upload(verification_routes, picture_path)

    with valid_file, pytest.raises(HTTPException) as refused:
        await verification_routes.verify_face(
            request=Mock(headers={}),
            background_tasks=BackgroundTasks(),
            user_id=USER,
            file=file,
            tenant_id=None,
            client_embedding=None,
            client_embeddings=None,
            client_model_version=None,
            session_id=None,
            device_platform=None,
            use_case=matcher,
            liveness_use_case=use_case(),
            storage=storage,
            observation_repo=Mock(record=AsyncMock()),
        )

    assert refused.value.status_code == 400
    assert refused.value.detail["error_code"] == "LIVENESS_FAILED"
    assert refused.value.detail["score"] == pytest.approx(1, abs=0.01)
    matcher.execute.assert_not_awaited()


async def test_enroll_WhenModelSaysFake_ShouldStoreNothing(use_case, picture_path, monkeypatch):
    monkeypatch.setattr(enrollment_routes.settings, "ENROLL_LIVENESS_ENABLED", True)
    enroller = Mock(execute=AsyncMock())
    storage, file, valid_file = _upload(enrollment_routes, picture_path)

    with valid_file, pytest.raises(HTTPException) as refused:
        await enrollment_routes.enroll_face(
            request=Mock(headers={}),
            background_tasks=BackgroundTasks(),
            user_id=USER,
            file=file,
            tenant_id=None,
            optimize=False,
            client_embedding=None,
            client_embeddings=None,
            client_model_version=None,
            session_id=None,
            device_platform=None,
            use_case=enroller,
            liveness_use_case=use_case(),
            storage=storage,
            idempotency_store=Mock(),
            observation_repo=Mock(record=AsyncMock()),
            idempotency_key=None,
        )

    assert refused.value.detail["error_code"] == "LIVENESS_FAILED"
    enroller.execute.assert_not_awaited()


async def test_enroll_multi_WhenModelSaysFake_ShouldStoreNothing(
    use_case, picture_path, monkeypatch
):
    monkeypatch.setattr(
        "app.application.use_cases.enroll_multi_image.settings.ENROLL_LIVENESS_ENABLED", True
    )
    repository = Mock(save=AsyncMock())
    extractor = Mock(extract=AsyncMock())
    enroller = EnrollMultiImageUseCase(
        detector=_face_detector(),
        extractor=extractor,
        quality_assessor=Mock(assess=AsyncMock()),
        repository=repository,
        liveness_use_case=use_case(),
    )

    with pytest.raises(LivenessCheckFailedError):
        await enroller.execute(user_id=USER, image_paths=[picture_path] * 3)

    extractor.extract.assert_not_awaited()
    repository.save.assert_not_awaited()


async def test_liveness_route_WhenModelSaysFake_ShouldAnswerNotLive(use_case, picture_path):
    storage, file, valid_file = _upload(liveness_routes, picture_path)

    with valid_file:
        answer = await liveness_routes.check_liveness(
            file=file, use_case=use_case(), storage=storage
        )

    assert answer.is_live is False
    assert answer.score == pytest.approx(1, abs=0.01)


async def test_puzzle_spot_check_WhenModelSaysFake_ShouldFail():
    frame = base64.b64encode(cv2.imencode(".jpg", _picture())[1].tobytes()).decode()

    async def spot_check(winner):
        puzzle = VerifyPuzzleUseCase(
            puzzle_repository=Mock(), spot_check_detector=_detector(winner)
        )
        return await puzzle._run_spot_check([frame] * 3)

    assert await spot_check(REPLAY) == (False, "SPOT_CHECK_FAILED")
    assert await spot_check(LIVE) == (True, "")


def _hybrid(uniface: UniFaceLivenessDetector) -> HybridLivenessDetector:
    """Hybrid detector whose heuristics are fully convinced of a live person."""
    convinced = LivenessResult(
        is_live=True, score=97.0, challenge="enhanced", challenge_completed=True, confidence=0.97
    )
    return HybridLivenessDetector(
        liveness_threshold=70.0,
        enhanced_detector=Mock(check_liveness=AsyncMock(return_value=convinced)),
        uniface_detector=uniface,
    )


@pytest.mark.parametrize("confidence", [0.99, 0.70, 0.51, 0.40])
async def test_hybrid_WhenModelSaysFake_ShouldRejectDespiteHeuristics(confidence):
    """0.40 leaves a score of 60, inside the band that soft accept forgives."""
    result = await _hybrid(_detector(PRINT, confidence)).check_liveness(_picture())

    assert result.is_live is False
    assert result.details["uniface_is_real"] is False


@pytest.mark.parametrize("confidence", [0.99, 0.60])
async def test_hybrid_WhenModelSaysReal_ShouldAcceptIncludingSoftBand(confidence):
    result = await _hybrid(_detector(LIVE, confidence)).check_liveness(_picture())

    assert result.is_live is True


async def test_hybrid_WhenAnswerIsUnreadable_ShouldNotFallBackToHeuristics():
    unreadable = SimpleNamespace(predict=lambda _image, _bbox: {"confidence": 0.99})

    result = await _hybrid(_detector(model=unreadable)).check_liveness(_picture())

    assert result.is_live is False


@pytest.mark.parametrize("confidence", [0.99, 0.35])
async def test_live_analysis_WhenModelSaysFake_ShouldNotBeLiftedByMotionAndPulse(confidence):
    """A replayed video moves and pulses; both signals used to outvote the model."""
    analysis = LiveCameraAnalysisUseCase(
        detector=_face_detector(),
        quality_assessor=Mock(),
        liveness_detector=_detector(REPLAY, confidence),
        temporal_consistency_analyzer=Mock(),
        rppg_analyzer=Mock(
            analyze=Mock(
                return_value={
                    "score": 1.0,
                    "reason": "pulse_detected",
                    "bpm": 70.0,
                    "signal_strength": 1.0,
                    "frame_count": 90,
                }
            )
        ),
    )
    analysis._analyze_temporal_consistency = AsyncMock(
        return_value={
            "score": 1.0,
            "reason": "natural_motion",
            "frame_count": 10,
            "window_size": 10,
            "avg_movement": 1.0,
            "variance": 1.0,
        }
    )

    answer = await analysis._analyze_liveness(_picture())

    assert answer.checks["rppg_pulse_detected"] is True
    assert answer.is_live is False
