"""``POST /verify`` states what it checked about a live person.

identity-core-api signs a person of an enforced tenant in only when the answer says
``liveness.checked`` and ``liveness.is_live``. A match alone must never look like a
proof. The route coroutine is driven directly, as in ``test_face_exists_route.py``.
"""

import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import BackgroundTasks, HTTPException, UploadFile
from starlette.datastructures import Headers

from app.api.schemas.verification import EmbeddingVerifyRequest
from app.domain.entities.liveness_result import LivenessResult
from app.infrastructure.ml.liveness.hybrid_liveness_detector import HybridLivenessDetector
from tests.unit.api.test_face_exists_route import verification_routes as routes

USER = "11111111-1111-1111-1111-111111111111"
MATCH = SimpleNamespace(verified=True, confidence=0.9, distance=0.1, threshold=0.4)


def _live(is_live=True, **details):
    return LivenessResult(
        is_live=is_live, score=92.0, challenge="none", challenge_completed=True,
        confidence=0.91, details=details,
    )


async def _verify(liveness, block_reason=None, block_enforced=True):
    storage = Mock(save_temp=AsyncMock(return_value="face.jpg"), cleanup=AsyncMock())
    with patch.object(routes, "validate_image_file", return_value="jpeg"), \
            patch.object(routes, "_evaluate_antispoof_pipeline_safe", return_value=None), \
            patch.object(routes, "_evaluate_ear_liveness_safe", return_value=None), \
            patch.object(routes, "_merge_block_verdict", return_value=block_reason), \
            patch.object(routes.settings, "ANTISPOOF_BLOCK_ENFORCE", block_enforced):
        return await routes.verify_face(
            request=Mock(headers={}),
            background_tasks=BackgroundTasks(),
            user_id=USER,
            file=UploadFile(io.BytesIO(b"x"), filename="f.jpg",
                            headers=Headers({"content-type": "image/jpeg"})),
            tenant_id=None, client_embedding=None, client_embeddings=None,
            client_model_version=None, session_id=None, device_platform=None,
            use_case=Mock(execute=AsyncMock(return_value=MATCH)),
            liveness_use_case=Mock(execute=AsyncMock(return_value=liveness)),
            storage=storage,
            observation_repo=Mock(record=AsyncMock()),
        )


@pytest.mark.asyncio
async def test_a_checked_picture_is_stated_as_live():
    answer = await _verify(_live())

    assert answer.verified is True
    assert answer.liveness.checked is True
    assert answer.liveness.is_live is True
    assert answer.liveness.backend == routes.settings.get_liveness_backend()


@pytest.mark.asyncio
async def test_a_missing_antispoof_model_is_stated_as_not_checked():
    answer = await _verify(_live(antispoof_model_missing=True))

    assert answer.liveness.checked is False


@pytest.mark.asyncio
async def test_a_decision_without_the_model_is_stated_as_not_checked():
    """Runs the real hybrid detector, so a renamed detail key fails here."""
    convinced = Mock(check_liveness=AsyncMock(return_value=_live()))
    silent = Mock(check_liveness=AsyncMock(return_value=_live(is_live=False, indeterminate=True)))
    result = await HybridLivenessDetector(
        liveness_threshold=70.0, enhanced_detector=convinced, uniface_detector=silent
    ).check_liveness(Mock())

    answer = await _verify(result)

    assert answer.verified is True
    assert answer.liveness.checked is False


@pytest.mark.asyncio
async def test_a_suppressed_block_is_not_a_proof():
    answer = await _verify(_live(), block_reason="assembler_block", block_enforced=False)

    assert answer.verified is True
    assert answer.liveness.is_live is False


@pytest.mark.asyncio
async def test_a_picture_that_is_not_live_is_refused_before_matching():
    with pytest.raises(HTTPException) as refused:
        await _verify(_live(is_live=False))

    assert refused.value.detail["error_code"] == "LIVENESS_FAILED"


@pytest.mark.asyncio
async def test_an_embedding_match_never_claims_a_live_person():
    answer = await routes.verify_embedding(
        EmbeddingVerifyRequest(user_id=USER, tenant_id=None, embedding=[0.1] * 512),
        use_case=Mock(match_embedding=AsyncMock(return_value=MATCH)),
    )

    assert answer.verified is True
    assert answer.liveness is None
