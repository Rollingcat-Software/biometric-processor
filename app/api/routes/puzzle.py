"""Liveness puzzle API routes.

This module provides endpoints for the liveness puzzle challenge-response system:
- POST /liveness/generate-puzzle: Generate a new liveness puzzle
- POST /liveness/verify: Verify puzzle completion
- POST /liveness/verify-challenge: Single-challenge structural validation (web training surface)
"""

import logging
import time
from functools import lru_cache
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Header

from app.api.schemas.puzzle import (
    GeneratePuzzleRequest,
    GeneratePuzzleResponse,
    PuzzleStep,
    VerifyPuzzleRequest,
    VerifyPuzzleResponse,
)
from app.api.schemas.active_liveness import ChallengeType
from app.api.schemas.puzzle_session import (
    IssuedChallenge,
    PuzzleSessionChallengeRequest,
    PuzzleSessionChallengeResponse,
    PuzzleSessionCreateRequest,
    PuzzleSessionCreateResponse,
    PuzzleSessionVerdictRequest,
    PuzzleSessionVerdictResponse,
)
from app.api.schemas.single_challenge import (
    VerifyChallengeRequest,
    VerifyChallengeResponse,
)
from app.application.services.puzzle_session_manager import (
    FACE_TRACE_INDICES,
    PuzzleSessionManager,
)
from app.application.use_cases.generate_puzzle import GeneratePuzzleUseCase
from app.application.use_cases.verify_puzzle import VerifyPuzzleUseCase
from app.core.container import (
    get_generate_puzzle_use_case,
    get_random_source,
    get_verify_puzzle_use_case,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/liveness", tags=["Liveness Puzzle"])


# ---------------------------------------------------------------------------
# Process-wide puzzle session store (CV-1).
#
# The auth puzzle session is intentionally in-process + ephemeral (like the
# other liveness sessions). A single ``PuzzleSessionManager`` is shared across
# all three routes via this lru_cache singleton so a session created on the
# CREATE route is visible to the SUBMIT + VERDICT routes in the same process.
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def get_puzzle_session_manager() -> PuzzleSessionManager:
    """Return the process-wide puzzle session manager (singleton).

    ``PUZZLE_TRACE_V2_ENABLED`` (default OFF) switches the session to contract
    v2: per-challenge landmark traces re-scored server-side instead of one
    client-computed scalar.
    """
    from app.core.config import settings

    return PuzzleSessionManager(
        trace_v2_enabled=bool(getattr(settings, "PUZZLE_TRACE_V2_ENABLED", False)),
        random_source=get_random_source(),
    )


@router.post(
    "/generate-puzzle",
    response_model=GeneratePuzzleResponse,
    summary="Generate a liveness puzzle",
    description="""
Generate a new liveness puzzle with randomized challenge steps.

The puzzle contains a sequence of actions the user must perform
(blink, smile, turn head, etc.) within a time limit.

**Difficulty Levels:**
- `easy`: 2-3 steps, 7 seconds per step
- `standard`: 3-4 steps, 5 seconds per step
- `hard`: 4-5 steps, 4 seconds per step

**Response includes:**
- Unique puzzle ID (required for verification)
- Ordered list of challenge steps
- Detection thresholds for client-side processing
- Expiration timestamp

**Flow:**
1. Client calls this endpoint to get a puzzle
2. Client displays challenges and captures user actions
3. Client calls /verify with collected evidence
    """,
    responses={
        200: {
            "description": "Puzzle generated successfully",
            "content": {
                "application/json": {
                    "example": {
                        "puzzle_id": "550e8400-e29b-41d4-a716-446655440000",
                        "steps": [
                            {"action": "blink", "duration_seconds": 5.0, "order": 0},
                            {"action": "smile", "duration_seconds": 5.0, "order": 1},
                            {"action": "turn_left", "duration_seconds": 5.0, "order": 2},
                        ],
                        "timeout_seconds": 60,
                        "expires_at": "2024-12-28T12:00:00Z",
                        "thresholds": {
                            "ear_threshold": 0.21,
                            "mar_threshold": 0.4,
                        },
                    }
                }
            },
        },
        400: {"description": "Invalid request parameters"},
        500: {"description": "Internal server error"},
    },
)
async def generate_puzzle(
    request: GeneratePuzzleRequest,
    x_tenant_id: Optional[str] = Header(default=None, alias="X-Tenant-ID"),
    use_case: GeneratePuzzleUseCase = Depends(get_generate_puzzle_use_case),
) -> GeneratePuzzleResponse:
    """Generate a new liveness puzzle.

    Args:
        request: Puzzle generation parameters
        x_tenant_id: Optional tenant identifier from header
        use_case: Injected use case

    Returns:
        Generated puzzle with steps and thresholds
    """
    start_time = time.time()

    try:
        # Use tenant from header if not in request
        tenant_id = request.tenant_id or x_tenant_id

        puzzle = await use_case.execute(
            tenant_id=tenant_id,
            user_id=request.user_id,
            difficulty=request.difficulty.value,
            min_steps=request.min_steps,
            max_steps=request.max_steps,
            timeout_seconds=request.timeout_seconds,
        )

        processing_time = (time.time() - start_time) * 1000

        logger.info(
            f"Generated puzzle {puzzle.puzzle_id} in {processing_time:.1f}ms"
        )

        return GeneratePuzzleResponse(
            puzzle_id=puzzle.puzzle_id,
            steps=[
                PuzzleStep(
                    action=step.action,
                    duration_seconds=step.duration_seconds,
                    order=step.order,
                )
                for step in puzzle.steps
            ],
            timeout_seconds=request.timeout_seconds,
            expires_at=puzzle.expires_at,
            thresholds=use_case.get_thresholds(),
        )

    except ValueError as e:
        logger.warning(f"Invalid puzzle request: {e}")
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error generating puzzle: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail="Failed to generate puzzle. Please try again.",
        )


@router.post(
    "/verify",
    response_model=VerifyPuzzleResponse,
    summary="Verify puzzle completion",
    description="""
Verify that a liveness puzzle was completed successfully.

The client submits evidence for each step including:
- Action performed
- Start and end timestamps
- Detection confidence
- Optional metrics (EAR, MAR values)

**Validation includes:**
- Puzzle existence and expiration
- Step sequence matches puzzle
- Timestamp monotonicity (anti-replay)
- Minimum confidence per step
- Overall score threshold

**Response includes:**
- Success/failure status
- Liveness confirmation
- Reason codes for failures
- Overall liveness score (0-100)
    """,
    responses={
        200: {
            "description": "Verification completed",
            "content": {
                "application/json": {
                    "examples": {
                        "success": {
                            "summary": "Successful verification",
                            "value": {
                                "success": True,
                                "liveness_confirmed": True,
                                "steps_completed": 3,
                                "total_steps": 3,
                                "completion_time_seconds": 12.5,
                                "reason_codes": [],
                                "overall_score": 85.2,
                                "message": "Liveness verified successfully",
                            },
                        },
                        "failed": {
                            "summary": "Failed verification",
                            "value": {
                                "success": False,
                                "liveness_confirmed": False,
                                "steps_completed": 2,
                                "total_steps": 3,
                                "completion_time_seconds": 15.0,
                                "reason_codes": ["STEP_2_LOW_CONFIDENCE"],
                                "overall_score": 45.0,
                                "message": "Liveness check failed",
                            },
                        },
                    }
                }
            },
        },
        400: {"description": "Invalid request"},
        404: {"description": "Puzzle not found"},
        500: {"description": "Internal server error"},
    },
)
async def verify_puzzle(
    request: VerifyPuzzleRequest,
    use_case: VerifyPuzzleUseCase = Depends(get_verify_puzzle_use_case),
) -> VerifyPuzzleResponse:
    """Verify liveness puzzle completion.

    Args:
        request: Verification request with step evidence
        use_case: Injected use case

    Returns:
        Verification result with liveness status
    """
    start_time = time.time()

    try:
        result = await use_case.execute(
            puzzle_id=request.puzzle_id,
            results=[r.model_dump() for r in request.results],
            final_frame=request.final_frame,
            spot_frames=request.spot_frames,
            client_meta=request.client_meta.model_dump() if request.client_meta else None,
        )

        processing_time = (time.time() - start_time) * 1000

        # Generate message
        if result.liveness_confirmed:
            message = "Liveness verified successfully"
        elif "PUZZLE_NOT_FOUND" in result.reason_codes:
            message = "Puzzle not found or expired"
        elif "PUZZLE_EXPIRED" in result.reason_codes:
            message = "Puzzle has expired"
        elif "PUZZLE_ALREADY_COMPLETED" in result.reason_codes:
            message = "Puzzle was already completed"
        else:
            message = "Liveness check failed"

        logger.info(
            f"Verified puzzle {request.puzzle_id} in {processing_time:.1f}ms: "
            f"success={result.success}, score={result.overall_score:.1f}"
        )

        return VerifyPuzzleResponse(
            success=result.success,
            liveness_confirmed=result.liveness_confirmed,
            steps_completed=result.steps_completed,
            total_steps=result.total_steps,
            completion_time_seconds=result.completion_time_seconds,
            reason_codes=result.reason_codes,
            overall_score=result.overall_score,
            message=message,
        )

    except Exception as e:
        logger.error(f"Error verifying puzzle: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail="Failed to verify puzzle. Please try again.",
        )


# ---------------------------------------------------------------------------
# Bug 4 (2026-05-12) — single-challenge server validation for the web
# biometric-puzzles training surface.
# ---------------------------------------------------------------------------
#
# Before this endpoint, ``FacePuzzle.tsx`` and ``HandGesturePuzzle.tsx``
# detected gestures client-side and called ``onSuccess()`` directly. A
# malicious user could mock the component out and "pass" any challenge.
# This endpoint adds a server round-trip the web layer waits on, so
# ``onSuccess`` is only invoked when the backend confirms the structural
# checks below.
#
# Scope: structural validation only (action enum, timestamp monotonicity,
# duration sanity, confidence floor). Heavier server-side detection
# (re-running MediaPipe on uploaded frames) belongs to the multi-step
# ``/liveness/verify`` flow used by enrollment. The training surface is
# explicitly lightweight.


# Minimum challenge duration (seconds). A real human gesture takes at
# least ~120 ms even for the fastest blinks; bot scripts firing the
# endpoint immediately are caught here.
_MIN_CHALLENGE_DURATION_S = 0.12

# Maximum challenge duration (seconds). Anything beyond 60 s is a stale
# session or a replay; reject.
_MAX_CHALLENGE_DURATION_S = 60.0

# Minimum detection confidence the client must report. Below this the
# server treats the submission as "no detection" regardless of the local
# verdict. The floor is conservative (matches the engine's typical
# detected-pass threshold of 0.5).
_MIN_CHALLENGE_CONFIDENCE = 0.5

# ---------------------------------------------------------------------------
# Per-action metric thresholds for the 8 new face challenges.
#
# The web client sends an optional ``metrics`` dict alongside each submission.
# For face actions that report a primary metric, the server applies a
# plausibility gate: if the metric is present AND its value is implausibly
# weak (indicating the gesture was not actually performed), the submission is
# rejected with an action-specific reason_code.
#
# The metric gate is OPTIONAL — absent metrics are not penalised (the client
# may omit them for back-compat). The gate only fires when the client does
# supply the metric.
#
# Thresholds and their derivation:
#
#   EAR-based (CLOSE_LEFT_EYE / CLOSE_RIGHT_EYE):
#     Mirrors active_liveness_manager.py ``blink_threshold=0.21``.  A closed
#     single eye has EAR ≤ 0.21; anything above that is "eye open".
#     Metric key: ``ear``  (float, 0..1, lower = more closed).
#
#   Pitch-based (LOOK_UP / LOOK_DOWN):
#     live_session_baseline_calibrator.py treats |pitch| > 10° as
#     non-neutral. We require |pitch| ≥ 10° for a confirmed look gesture.
#     LOOK_UP = negative pitch (face tilts up, landmark y decreases in
#     image coords); LOOK_DOWN = positive pitch.
#     Metric key: ``pitch``  (float, degrees; positive = down).
#
#   Brow-raise-based (RAISE_LEFT_BROW / RAISE_RIGHT_BROW):
#     Mirrors active_liveness_manager.py ``eyebrow_threshold=0.08``
#     (brow–eye vertical distance in normalised coords).
#     Metric key: ``brow_raise``  (float, 0..1+, higher = more raised).
#
#   Oscillation-based (NOD / SHAKE_HEAD):
#     A real nod/shake requires at least 2 direction reversals (1 full
#     cycle = forward+back).  The client counts reversals and sends
#     ``oscillation_count``.  Floor = 2 (conservative: matches the
#     wave-gesture minimum in the gesture manager).
#     Metric key: ``oscillation_count``  (int ≥ 0).
# ---------------------------------------------------------------------------

# EAR ≤ this → eye is closed enough to confirm the gesture.
_EYE_CLOSE_EAR_MAX: float = 0.21

# |pitch| ≥ this (degrees) → head is tilted enough to confirm look gesture.
_HEAD_PITCH_MIN_DEG: float = 10.0

# Brow-raise metric ≥ this → brow raise confirmed.
# Mirrors eyebrow_threshold from ActiveLivenessManager (0.08 normalised units).
_BROW_RAISE_MIN: float = 0.08

# Minimum oscillation cycles for nod / shake.
_OSCILLATION_MIN: int = 2


def _check_action_metrics(
    request: VerifyChallengeRequest,
    duration_s: float,
) -> Optional[VerifyChallengeResponse]:
    """Return a rejection response if action-specific metrics fail plausibility.

    Returns ``None`` when the submission passes (or metrics are absent).
    The gate is only active for the 8 new face challenges; all other actions
    fall through unchanged.
    """
    action = request.action
    metrics = request.metrics

    if action == ChallengeType.CLOSE_LEFT_EYE:
        ear = metrics.get("ear")
        if ear is not None and float(ear) > _EYE_CLOSE_EAR_MAX:
            logger.info(
                "verify-challenge rejected: eye_not_closed action=%s ear=%.3f threshold=%.2f",
                action.value,
                ear,
                _EYE_CLOSE_EAR_MAX,
            )
            return VerifyChallengeResponse(
                verified=False,
                action=action,
                duration_seconds=duration_s,
                reason_code="EYE_NOT_CLOSED",
                message="Left eye EAR above the closed-eye threshold.",
            )

    elif action == ChallengeType.CLOSE_RIGHT_EYE:
        ear = metrics.get("ear")
        if ear is not None and float(ear) > _EYE_CLOSE_EAR_MAX:
            logger.info(
                "verify-challenge rejected: eye_not_closed action=%s ear=%.3f threshold=%.2f",
                action.value,
                ear,
                _EYE_CLOSE_EAR_MAX,
            )
            return VerifyChallengeResponse(
                verified=False,
                action=action,
                duration_seconds=duration_s,
                reason_code="EYE_NOT_CLOSED",
                message="Right eye EAR above the closed-eye threshold.",
            )

    elif action == ChallengeType.LOOK_UP:
        pitch = metrics.get("pitch")
        if pitch is not None and float(pitch) > -_HEAD_PITCH_MIN_DEG:
            logger.info(
                "verify-challenge rejected: insufficient_pitch action=%s pitch=%.1f min=%.1f",
                action.value,
                pitch,
                -_HEAD_PITCH_MIN_DEG,
            )
            return VerifyChallengeResponse(
                verified=False,
                action=action,
                duration_seconds=duration_s,
                reason_code="INSUFFICIENT_HEAD_PITCH",
                message="Head pitch does not confirm a look-up gesture.",
            )

    elif action == ChallengeType.LOOK_DOWN:
        pitch = metrics.get("pitch")
        if pitch is not None and float(pitch) < _HEAD_PITCH_MIN_DEG:
            logger.info(
                "verify-challenge rejected: insufficient_pitch action=%s pitch=%.1f min=%.1f",
                action.value,
                pitch,
                _HEAD_PITCH_MIN_DEG,
            )
            return VerifyChallengeResponse(
                verified=False,
                action=action,
                duration_seconds=duration_s,
                reason_code="INSUFFICIENT_HEAD_PITCH",
                message="Head pitch does not confirm a look-down gesture.",
            )

    elif action in (ChallengeType.RAISE_LEFT_BROW, ChallengeType.RAISE_RIGHT_BROW):
        brow_raise = metrics.get("brow_raise")
        if brow_raise is not None and float(brow_raise) < _BROW_RAISE_MIN:
            logger.info(
                "verify-challenge rejected: brow_not_raised action=%s brow_raise=%.3f min=%.3f",
                action.value,
                brow_raise,
                _BROW_RAISE_MIN,
            )
            return VerifyChallengeResponse(
                verified=False,
                action=action,
                duration_seconds=duration_s,
                reason_code="BROW_NOT_RAISED",
                message="Brow-raise metric below the acceptance threshold.",
            )

    elif action in (ChallengeType.NOD, ChallengeType.SHAKE_HEAD):
        osc = metrics.get("oscillation_count")
        if osc is not None and int(osc) < _OSCILLATION_MIN:
            logger.info(
                "verify-challenge rejected: insufficient_oscillation action=%s osc=%d min=%d",
                action.value,
                int(osc),
                _OSCILLATION_MIN,
            )
            return VerifyChallengeResponse(
                verified=False,
                action=action,
                duration_seconds=duration_s,
                reason_code="INSUFFICIENT_OSCILLATION",
                message="Head oscillation count below the minimum for this gesture.",
            )

    return None


@router.post(
    "/verify-challenge",
    response_model=VerifyChallengeResponse,
    summary="Verify a single liveness challenge (web training surface)",
    description=(
        "Lightweight server validation for the biometric-puzzles training "
        "surface. Accepts one completed challenge, runs structural checks "
        "(action enum, timestamp monotonicity, duration sanity, confidence "
        "floor) and returns a verdict. The web layer must wait on this "
        "before resolving its onSuccess()."
    ),
    responses={
        200: {"description": "Verdict returned (success=true|false)"},
        400: {"description": "Malformed request"},
    },
)
async def verify_challenge(
    request: VerifyChallengeRequest,
) -> VerifyChallengeResponse:
    """Server validation for a single training puzzle challenge."""
    duration_s = max(
        0.0, (request.end_timestamp_ms - request.start_timestamp_ms) / 1000.0
    )

    # 1. Timestamps must be monotonic (end >= start).
    if request.end_timestamp_ms < request.start_timestamp_ms:
        logger.info(
            "verify-challenge rejected: timestamps out of order action=%s",
            request.action.value,
        )
        return VerifyChallengeResponse(
            verified=False,
            action=request.action,
            duration_seconds=duration_s,
            reason_code="TIMESTAMPS_OUT_OF_ORDER",
            message="Challenge timestamps are not monotonic.",
        )

    # 2. Duration in sane bounds.
    if duration_s < _MIN_CHALLENGE_DURATION_S:
        logger.info(
            "verify-challenge rejected: duration_too_short action=%s duration=%.3fs",
            request.action.value,
            duration_s,
        )
        return VerifyChallengeResponse(
            verified=False,
            action=request.action,
            duration_seconds=duration_s,
            reason_code="DURATION_TOO_SHORT",
            message="Challenge duration is implausibly short.",
        )
    if duration_s > _MAX_CHALLENGE_DURATION_S:
        logger.info(
            "verify-challenge rejected: duration_too_long action=%s duration=%.1fs",
            request.action.value,
            duration_s,
        )
        return VerifyChallengeResponse(
            verified=False,
            action=request.action,
            duration_seconds=duration_s,
            reason_code="DURATION_TOO_LONG",
            message="Challenge duration exceeds the allowed window.",
        )

    # 3. Confidence floor.
    if request.confidence < _MIN_CHALLENGE_CONFIDENCE:
        logger.info(
            "verify-challenge rejected: confidence_below_floor action=%s conf=%.2f",
            request.action.value,
            request.confidence,
        )
        return VerifyChallengeResponse(
            verified=False,
            action=request.action,
            duration_seconds=duration_s,
            reason_code="CONFIDENCE_BELOW_FLOOR",
            message="Detection confidence is below the acceptance floor.",
        )

    # 4. Action-specific metric plausibility gate (new face challenges).
    metric_rejection = _check_action_metrics(request, duration_s)
    if metric_rejection is not None:
        return metric_rejection

    logger.info(
        "verify-challenge accepted: action=%s tenant=%s user=%s "
        "duration=%.2fs confidence=%.2f",
        request.action.value,
        request.tenant_id,
        request.user_id,
        duration_s,
        request.confidence,
    )
    return VerifyChallengeResponse(
        verified=True,
        action=request.action,
        duration_seconds=duration_s,
        reason_code=None,
        message="Challenge verified.",
    )


# ---------------------------------------------------------------------------
# CV-1 (2026-06-12) — server-issued, single-use, anti-replay puzzle SESSION.
#
# Replaces the stateless ``/verify-challenge`` trust model for the AUTH path.
# Additive: ``/verify-challenge`` stays as the (stateless) training surface.
#
# bio has no public route — identity-core-api proxies these with X-API-Key.
# Contract: docs/superpowers/plans/2026-06-12-puzzle-session-convergence.md.
# Session semantics live in PuzzleSessionManager (server-randomized challenges,
# unguessable token_urlsafe id, 5-minute TTL, single-use consume on verdict,
# owner-bound to user_id+tenant_id). The session spans BOTH the 14 face and
# 9 hand challenge types; per-challenge scoring is the shared metric scorer.
# ---------------------------------------------------------------------------


@router.post(
    "/puzzle-session",
    response_model=PuzzleSessionCreateResponse,
    summary="Create a server-issued puzzle session (auth path)",
    description=(
        "Randomly selects `count` challenges from `allowed_challenge_types` "
        "(server-randomized per attempt), creates a single-use, short-TTL "
        "session bound to user_id+tenant_id, and returns an opaque session_id "
        "plus the issued challenges. The session spans both face and hand "
        "challenge types."
    ),
    responses={
        200: {"description": "Session created."},
        400: {"description": "Invalid request (empty allowed types / bad count)."},
    },
)
async def create_puzzle_session(
    request: PuzzleSessionCreateRequest,
    manager: PuzzleSessionManager = Depends(get_puzzle_session_manager),
) -> PuzzleSessionCreateResponse:
    """Create a server-randomized, single-use puzzle session."""
    try:
        session = manager.create_session(
            user_id=request.user_id,
            tenant_id=request.tenant_id,
            allowed_challenge_types=list(request.allowed_challenge_types),
            count=request.count,
            difficulty=request.difficulty,
            require_identity_binding=request.require_identity_binding,
        )
    except ValueError as exc:
        logger.warning("create_puzzle_session rejected: %s", exc)
        raise HTTPException(status_code=400, detail=str(exc))

    return PuzzleSessionCreateResponse(
        session_id=session.session_id,
        challenges=[
            IssuedChallenge(
                action=c.action,
                params=(c.params or None),
            )
            for c in session.challenges
        ],
        trace_contract=session.trace_contract,
        trace_face_indices=(
            list(FACE_TRACE_INDICES) if session.trace_contract == "v2" else None
        ),
    )


@router.post(
    "/puzzle-session/{session_id}/challenge",
    response_model=PuzzleSessionChallengeResponse,
    summary="Submit one challenge's traces to a puzzle session (per-challenge UX)",
    description=(
        "Scores the submitted traces against an ISSUED, not-yet-completed "
        "challenge in the session. Metric is REQUIRED on this path "
        "(absent/empty metrics → verified=false, METRIC_REQUIRED). On success "
        "the challenge is marked complete. This is per-challenge UX feedback, "
        "NOT the auth gate (that is /verdict). user_id and tenant_id are required "
        "(422 without them) and must both match the session owner; otherwise "
        "404 and no change."
    ),
    responses={
        200: {"description": "Per-challenge verdict returned."},
        404: {"description": "Unknown or expired session, or not the owner's."},
        # No 422 entry: FastAPI documents it with its schema, an entry here
        # would replace that.
    },
)
async def submit_puzzle_challenge(
    session_id: str,
    request: PuzzleSessionChallengeRequest,
    manager: PuzzleSessionManager = Depends(get_puzzle_session_manager),
) -> PuzzleSessionChallengeResponse:
    """Score one challenge against the issued session."""
    # S3: under contract v2 submit_challenge runs verify_trace SYNCHRONOUSLY on
    # the event loop, intentionally. The trace is bounded (<=200 frames, numpy)
    # and the synchronous call makes each session's read-check-mutate (order,
    # attempt cap, elapsed-time check, completion) atomic without a lock. Moving
    # it off the loop (run_in_threadpool / an executor) REQUIRES adding a
    # per-session lock first, or concurrent submits for one session could race
    # past the attempt / order / elapsed checks.
    verified, reason_code = manager.submit_challenge(
        session_id,
        action=request.action,
        metrics=request.metrics,
        start_timestamp_ms=request.start_timestamp_ms,
        end_timestamp_ms=request.end_timestamp_ms,
        confidence=request.confidence,
        trace=request.trace.model_dump() if request.trace is not None else None,
        user_id=request.user_id,
        tenant_id=request.tenant_id,
    )

    # Unknown / expired session → 404 (the session id is opaque + ephemeral).
    if reason_code in ("SESSION_NOT_FOUND", "SESSION_EXPIRED", "SESSION_CONSUMED"):
        raise HTTPException(status_code=404, detail=reason_code)

    return PuzzleSessionChallengeResponse(
        verified=verified,
        action=request.action,
        reason_code=reason_code,
    )


@router.post(
    "/puzzle-session/{session_id}/verdict",
    response_model=PuzzleSessionVerdictResponse,
    summary="Consume a puzzle session and return the authoritative verdict",
    description=(
        "The AUTH GATE. Returns verified=true iff ALL issued challenges were "
        "validated AND the session owner matches user_id+tenant_id AND the "
        "session is not expired AND not already consumed. The owner's call "
        "CONSUMES the session (single-use); a call for another owner leaves it "
        "unchanged. Anything else → verified=false; unknown/expired → 404."
    ),
    responses={
        200: {"description": "Verdict returned; consumed if the owner asked."},
        404: {"description": "Unknown or expired session."},
    },
    # binding_checked is omitted unless it is true, and trace_digest unless it
    # was requested, so the flag-OFF (v1) and no-binding responses stay
    # byte-identical: {"verified": ...}.
    response_model_exclude_none=True,
)
async def puzzle_session_verdict(
    session_id: str,
    request: PuzzleSessionVerdictRequest,
    manager: PuzzleSessionManager = Depends(get_puzzle_session_manager),
) -> PuzzleSessionVerdictResponse:
    """Return the authoritative verdict; the owner's call consumes the session."""
    result, trace_digest = manager.verdict_with_trace_digest(
        session_id,
        user_id=request.user_id,
        tenant_id=request.tenant_id,
        require_identity_binding=request.require_identity_binding,
        binding_frame=(
            request.binding_frame.model_dump() if request.binding_frame is not None else None
        ),
    )

    # Unknown / expired session → 404 (an already-consumed id is also gone).
    if result.reason_code in ("SESSION_NOT_FOUND", "SESSION_EXPIRED"):
        raise HTTPException(status_code=404, detail=result.reason_code)

    return PuzzleSessionVerdictResponse(
        verified=result.verified,
        binding_checked=True if result.binding_checked else None,
        # Attested binding: only on explicit request (flag-OFF / web wire unchanged).
        trace_digest=trace_digest if (request.include_trace_digest and result.verified) else None,
    )
