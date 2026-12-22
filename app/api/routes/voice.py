"""Voice biometric endpoints -- enrollment, verification, deletion.

Uses Resemblyzer for 256-dimensional speaker embeddings with a centroid-based
storage pattern (same as face enrollment). Audio from the browser arrives as
base64-encoded WebM (Opus codec) and is converted to 16 kHz mono WAV for the
embedding model.

CPU-bound embedding extraction is offloaded to the shared thread pool via
``run_in_executor`` so the FastAPI event loop is never blocked.

Integration:
    Called by identity-core-api BiometricServiceAdapter via JSON:
        POST /voice/enroll  {"user_id": "...", "voice_data": "<base64>"}
        POST /voice/verify  {"user_id": "...", "voice_data": "<base64>"}
        DELETE /voice/{user_id}
"""

import logging
import math
from typing import List, Optional

import numpy as np
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, field_validator

from app.api.schemas.biometric_response import BiometricResponse as _SharedBiometricResponse
from app.api.schemas.embedding_vector import validate_embedding_vector
from app.core.container import (
    get_speaker_embedder,
    get_thread_pool,
    get_voice_replay_detector,
    get_voice_repository,
)
from app.core.validation import validate_user_id
from app.infrastructure.ml.voice.replay_detector import compute_spectral_fingerprint
from app.infrastructure.ml.voice.speaker_embedder import compute_voice_quality_score

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Voice"])

# Accept threshold for 1:1 voice verification (cosine *similarity* >= this).
# Shared by the audio ``/voice/verify`` and the precomputed-embedding
# ``/voice/verify-embedding`` paths so both apply the IDENTICAL decision — the
# only difference between the two is WHERE the probe embedding is produced
# (server-side ``embed_utterance`` vs client-side, flag-gated).
VERIFY_THRESHOLD = 0.65


def _l2_normalize(vec: np.ndarray) -> np.ndarray:
    """Return ``vec`` scaled to unit L2 norm (zero-norm vectors pass through).

    P1-10: the default enroll path persists the centroid as ``AVG(embedding)``
    (see ``PgVectorVoiceRepository.save``). Averaging unit-norm speaker
    embeddings yields a vector whose norm is **< 1** and shrinks as more
    (slightly divergent) enrollments are accumulated. A raw ``np.dot`` against
    such a centroid is therefore NOT a cosine similarity — it under-reports
    proportionally to ``||centroid||``, so genuine users get false-rejected as
    their enrollment count grows (≈0.71 @2 → ≈0.47 @5 enrollments). Normalising
    both operands to unit length before the dot product makes the result a true
    cosine similarity that is invariant to the number of enrollments, without
    touching the accept threshold.
    """
    norm = float(np.linalg.norm(vec))
    if norm == 0.0:
        return vec
    return vec / norm


async def _match_probe_against_enrollment(
    user_id: str, probe_embedding: np.ndarray
) -> "BiometricResponse":
    """Run the shared pgvector cosine compare + decision for a probe embedding.

    This is the EXACT tail both ``/voice/verify`` (server-embedded probe) and
    ``/voice/verify-embedding`` (client-supplied probe) run AFTER a 256-d probe
    embedding exists: load the enrolled centroid, L2-normalize both operands,
    cosine-compare, threshold at :data:`VERIFY_THRESHOLD`. Centralising it
    guarantees the two paths can never drift in their match semantics.
    """
    repo = get_voice_repository()
    enrolled_embedding = await repo.find_by_user_id(user_id)

    if enrolled_embedding is None:
        return BiometricResponse(
            success=False,
            verified=False,
            message="No voice enrollment found for this user",
            user_id=user_id,
            confidence=0.0,
        )

    # Cosine similarity. P1-10: the stored centroid (default enroll path) is
    # AVG(embedding) and is NOT unit-norm, so a raw dot product decays with
    # enrollment count. L2-normalize BOTH operands so the result is a true
    # cosine similarity regardless of how many samples were enrolled.
    unit_probe = _l2_normalize(probe_embedding)
    unit_centroid = _l2_normalize(enrolled_embedding)
    similarity = float(np.dot(unit_probe, unit_centroid))
    if math.isfinite(similarity):
        similarity = max(0.0, min(1.0, similarity))
    else:
        # min(1.0, nan) is 1.0: without this a probe that overflows is a perfect match.
        logger.warning(f"Voice similarity is not a number, refusing the probe: user_id={user_id}")
        similarity = 0.0

    verified = similarity >= VERIFY_THRESHOLD

    logger.info(
        f"Voice verification: user_id={user_id}, "
        f"similarity={similarity:.4f}, threshold={VERIFY_THRESHOLD}, "
        f"verified={verified}"
    )

    return BiometricResponse(
        success=True,
        verified=verified,
        confidence=round(similarity, 4),
        message="Voice verified successfully" if verified else "Voice verification failed",
        user_id=user_id,
    )


# -- Request / Response schemas ------------------------------------------------


class VoiceRequest(BaseModel):
    user_id: str = Field(..., max_length=255)
    voice_data: str = Field(..., max_length=50_000_000)  # ~37MB decoded max
    # Re-enroll & optimize: when True (and the user already has a voiceprint),
    # the new sample is fused into the existing centroid instead of a plain
    # append/average. Optional + default False, so the normal enroll JSON body
    # is unchanged and older callers keep working.
    optimize: bool = Field(False)


# Resemblyzer GE2E speaker-embedding dimensionality. The precomputed-embedding
# routes accept EXACTLY this many floats (mirrors the 256-dim pgvector column
# and ``speaker_embedder.VOICE_EMBEDDING_DIM``). A wrong length is HTTP 422.
VOICE_EMBEDDING_DIMENSION = 256


class VoiceEmbeddingRequest(BaseModel):
    """Request body for the precomputed-voice-embedding routes (client-side).

    The client (browser/device) has ALREADY computed the 256-d Resemblyzer
    speaker embedding locally — the raw audio never leaves the device — and
    submits the raw vector. The server SKIPS the audio decode + VAD +
    Resemblyzer forward pass and runs ONLY the same pgvector cosine compare /
    centroid storage the audio routes run AFTER ``embed_utterance``.

    SECURITY: like the FACE ``/verify-embedding`` route, this path receives no
    audio so NO liveness / replay-attack check is (or can be) performed here.
    A matched embedding only proves "this vector matches the template", not "a
    live person spoke now"; the Identity Core layer MUST pair it with a liveness
    factor before trusting it as a login factor.
    """

    user_id: str = Field(..., max_length=255)
    embedding: List[float] = Field(
        ...,
        description=(
            f"Precomputed {VOICE_EMBEDDING_DIMENSION}-d Resemblyzer speaker "
            "embedding, computed client-side."
        ),
    )

    @field_validator("embedding")
    @classmethod
    def _validate_embedding(cls, value: List[float]) -> List[float]:
        return validate_embedding_vector(value, VOICE_EMBEDDING_DIMENSION)


class VoiceEnrollEmbeddingRequest(VoiceEmbeddingRequest):
    """Request body for ``POST /voice/enroll-embedding`` (client-side embedding).

    Adds the ``optimize`` re-enroll fusion flag (same semantics as
    :class:`VoiceRequest`) on top of the shared length-validated embedding body.
    """

    optimize: bool = Field(False)


class BiometricResponse(_SharedBiometricResponse):
    """Voice-specific biometric response with modality default."""
    modality: str = "voice"


# -- Helpers -------------------------------------------------------------------


async def _extract_voice_embedding(voice_data: str) -> np.ndarray:
    """Extract speaker embedding off the event loop via thread pool."""
    embedder = get_speaker_embedder()
    pool = get_thread_pool()
    return await pool.run_blocking(embedder.extract_embedding_from_base64, voice_data)


async def _compute_replay_fingerprint(voice_data: str) -> np.ndarray:
    """Decode audio and compute the replay spectral fingerprint off the loop."""
    embedder = get_speaker_embedder()
    pool = get_thread_pool()
    samples = await pool.run_blocking(embedder.decode_samples_from_base64, voice_data)
    return await pool.run_blocking(compute_spectral_fingerprint, samples)


async def _compute_voice_quality(voice_data: str) -> float:
    """Decode audio and compute the 0..100 voice quality score off the loop.

    Best-effort: any decode/analysis failure falls back to a neutral 50.0 so a
    quality hiccup never blocks an otherwise-successful enrollment.
    """
    embedder = get_speaker_embedder()
    pool = get_thread_pool()
    try:
        samples = await pool.run_blocking(embedder.decode_samples_from_base64, voice_data)
        return await pool.run_blocking(compute_voice_quality_score, samples)
    except Exception as e:  # noqa: BLE001 — quality scoring must never break enroll
        logger.warning(f"Voice quality scoring skipped (error): {e}")
        return 50.0


async def _run_replay_check(
    voice_data: str,
    user_id: str,
    tenant_id: Optional[str] = None,
) -> bool:
    """Run the voice replay-attack detector (ML-H4).

    Mirrors how the face verify path runs its anti-spoof check: the detector is
    invoked on the verification/search path, is gated by the
    ``VOICE_REPLAY_DETECTION_ENABLED`` config flag (default off), and is
    **advisory + log-only** — a replay suspicion is logged and metered but does
    not block the request. Any failure here must never break voice auth, so all
    errors are swallowed and treated as "not a replay".

    Returns:
        True if the sample is a suspected replay, False otherwise (including
        when detection is disabled or the detector errors out).
    """
    detector = get_voice_replay_detector()
    if not detector.enabled:
        return False
    try:
        fingerprint = await _compute_replay_fingerprint(voice_data)
        return await detector.check_and_record(
            user_id=user_id,
            fingerprint=fingerprint,
            tenant_id=tenant_id,
        )
    except Exception as e:  # noqa: BLE001 — replay check is non-blocking
        logger.warning(f"Voice replay check skipped (error): {e}")
        return False


# -- POST /voice/enroll --------------------------------------------------------


@router.post("/voice/enroll", response_model=BiometricResponse)
async def enroll_voice(request: VoiceRequest) -> BiometricResponse:
    """Enroll a user's voice biometric.

    Accepts base64-encoded audio, extracts a 256-dim speaker embedding via
    Resemblyzer, stores it as an INDIVIDUAL enrollment row, and recomputes
    the CENTROID.  Re-enrolling the same user adds a new sample and updates
    the centroid (idempotent accumulation).
    """
    try:
        user_id = validate_user_id(request.user_id)

        voice_data = request.voice_data.strip()
        if not voice_data:
            raise HTTPException(status_code=400, detail="voice_data is required")

        logger.info(f"Voice enrollment request: user_id={user_id}")

        # Extract speaker embedding (CPU-bound -- offloaded to thread pool)
        embedding = await _extract_voice_embedding(voice_data)

        # Real signal-quality metric (0..100), CPU-only, computed from the
        # decoded audio (duration / loudness / SNR). Replaces the old hardcoded
        # placeholder so the admin Enrollments table + downstream gates see a
        # real number (P1-3).
        quality_score = await _compute_voice_quality(voice_data)

        # Store in database (async I/O -- safe on event loop). The DB column is
        # 0..1, so rescale the 0..100 metric.
        repo = get_voice_repository()
        await repo.save(
            user_id=user_id,
            embedding=embedding,
            quality_score=round(quality_score / 100.0, 4),
            fuse_with_existing=request.optimize,
        )

        logger.info(
            f"Voice enrolled: user_id={user_id}, dim={len(embedding)}, "
            f"quality={quality_score:.1f}, optimize={request.optimize}"
        )

        return BiometricResponse(
            success=True,
            message="Voice enrolled successfully",
            user_id=user_id,
            embedding_dimension=len(embedding),
            # 0..100 — identity-core-api rescales to 0..1 for user_enrollments.
            quality_score=round(quality_score, 2),
        )

    except ValueError as e:
        logger.warning(f"Voice enrollment validation error: {e}")
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Voice enrollment failed: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail="Voice enrollment failed. Please try again.",
        )


# -- POST /voice/verify -------------------------------------------------------


@router.post("/voice/verify", response_model=BiometricResponse)
async def verify_voice(request: VoiceRequest) -> BiometricResponse:
    """Verify a user's voice against their enrolled centroid.

    Returns cosine similarity as confidence. Threshold is
    :data:`VERIFY_THRESHOLD` (0.65).
    """
    try:
        user_id = validate_user_id(request.user_id)

        voice_data = request.voice_data.strip()
        if not voice_data:
            raise HTTPException(status_code=400, detail="voice_data is required")

        logger.info(f"Voice verification request: user_id={user_id}")

        # ML-H4: voice replay-attack detection (advisory + log-only, gated by
        # VOICE_REPLAY_DETECTION_ENABLED). Mirrors the face verify path running
        # its anti-spoof check. Never blocks verification today.
        await _run_replay_check(voice_data, user_id=user_id)

        # Extract speaker embedding from probe audio (CPU-bound), then run the
        # shared cosine compare + decision (identical to /voice/verify-embedding).
        probe_embedding = await _extract_voice_embedding(voice_data)
        return await _match_probe_against_enrollment(user_id, probe_embedding)

    except ValueError as e:
        logger.warning(f"Voice verification validation error: {e}")
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Voice verification failed: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail="Voice verification failed. Please try again.",
        )


# -- POST /voice/verify-embedding ---------------------------------------------


@router.post("/voice/verify-embedding", response_model=BiometricResponse)
async def verify_voice_embedding(request: VoiceEmbeddingRequest) -> BiometricResponse:
    """Verify a user from a PRECOMPUTED 256-d speaker embedding (client-side).

    The client (browser/device) computed the Resemblyzer speaker embedding
    locally — the raw audio never leaves the device — and submits only the
    256-vector. This endpoint runs the SAME pgvector cosine compare + threshold
    decision as the audio ``/voice/verify`` path (via
    :func:`_match_probe_against_enrollment`), but SKIPS the audio decode, VAD,
    quality scoring, replay check and the server-side Resemblyzer forward pass —
    the client already produced the embedding. The schema validates the length
    to exactly 256 (HTTP 422 otherwise).

    SECURITY — NO REPLAY/LIVENESS CHECK HERE: this path receives no audio, so
    the spectral-fingerprint replay detector (which needs the decoded samples)
    cannot run, and there is no live-capture proof. It therefore REQUIRES a
    paired liveness factor enforced at the Identity Core layer before the result
    is trusted as a login factor. On its own a matched embedding only proves
    "this vector matches the template", not "a live person spoke now". Gated by
    Identity Core ``app.auth.client-side-voice-embedding`` (default OFF); the
    audio ``/voice/verify`` path is unchanged and remains the default + fallback.
    """
    try:
        user_id = validate_user_id(request.user_id)

        logger.info(
            "verify-embedding (voice) request (no audio, liveness enforced "
            f"upstream): user_id={user_id}"
        )

        probe_embedding = np.asarray(request.embedding, dtype=np.float32)
        return await _match_probe_against_enrollment(user_id, probe_embedding)

    except ValueError as e:
        logger.warning(f"Voice embedding verification validation error: {e}")
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Voice embedding verification failed: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail="Voice verification failed. Please try again.",
        )


# -- POST /voice/enroll-embedding ---------------------------------------------


@router.post("/voice/enroll-embedding", response_model=BiometricResponse)
async def enroll_voice_embedding(
    request: VoiceEnrollEmbeddingRequest,
) -> BiometricResponse:
    """Enroll a user from a PRECOMPUTED 256-d speaker embedding (client-side).

    The client computed the Resemblyzer speaker embedding locally — the raw
    audio never leaves the device — and submits only the 256-vector. This
    endpoint stores it via the SAME centroid path the audio ``/voice/enroll``
    uses AFTER ``embed_utterance`` (``PgVectorVoiceRepository.save`` →
    INDIVIDUAL row + recomputed CENTROID, encrypt-at-rest), but SKIPS the audio
    decode, VAD, quality scoring and the server-side Resemblyzer forward pass.
    The schema validates the length to exactly 256 (HTTP 422 otherwise).

    Because there is no decoded audio there is no signal-quality metric to
    compute, so the stored ``quality_score`` is a neutral 0.5 (the client gated
    capture quality before computing the embedding). ``optimize=True`` takes the
    same re-enroll fusion path as the audio route.

    SECURITY: like ``/voice/verify-embedding``, no audio means no liveness /
    replay check here; the Identity Core layer MUST pair it with a liveness
    factor. Gated by ``app.auth.client-side-voice-embedding`` (default OFF).
    """
    try:
        user_id = validate_user_id(request.user_id)

        logger.info(
            "enroll-embedding (voice) request (no audio, liveness enforced "
            f"upstream): user_id={user_id}, optimize={request.optimize}"
        )

        embedding = np.asarray(request.embedding, dtype=np.float32)

        # Reuse the EXACT centroid storage tail of the audio enroll path. There
        # is no decoded audio to score, so persist at a neutral 0.5 quality
        # (DB column is 0..1; the audio path rescales its 0..100 metric to this).
        repo = get_voice_repository()
        await repo.save(
            user_id=user_id,
            embedding=embedding,
            quality_score=0.5,
            fuse_with_existing=request.optimize,
        )

        logger.info(
            f"Voice enrolled (precomputed embedding): user_id={user_id}, "
            f"dim={len(embedding)}, optimize={request.optimize}"
        )

        return BiometricResponse(
            success=True,
            message="Voice enrolled successfully (precomputed embedding)",
            user_id=user_id,
            embedding_dimension=len(embedding),
            # 0..100 — identity-core-api rescales to 0..1 for user_enrollments.
            quality_score=50.0,
        )

    except ValueError as e:
        logger.warning(f"Voice embedding enrollment validation error: {e}")
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Voice embedding enrollment failed: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail="Voice enrollment failed. Please try again.",
        )


# -- POST /voice/search -------------------------------------------------------


class VoiceSearchRequest(BaseModel):
    voice_data: str = Field(..., max_length=50_000_000)  # base64-encoded audio
    # F10: tenant scoping for 1:N voice identification. Mirrors the face
    # /search ``tenant_id`` parameter ("defense-in-depth isolation"). When
    # supplied the query is scoped to the tenant at the SQL layer so a voice
    # sample can never match enrollments belonging to OTHER tenants. Optional
    # for backward compatibility with callers that have not yet been updated to
    # forward it (see PR notes re: identity-core-api BiometricServiceAdapter).
    tenant_id: Optional[str] = Field(None, max_length=255)


@router.post("/voice/search")
async def search_voice(request: VoiceSearchRequest):
    """Search for a speaker in enrolled database (1:N identification)."""
    SEARCH_THRESHOLD = 0.6

    try:
        voice_data = request.voice_data.strip()
        if not voice_data:
            raise HTTPException(status_code=400, detail="voice_data is required")

        tenant_id = request.tenant_id
        logger.info(f"Voice search request: tenant_id={tenant_id}")

        # CPU-bound extraction offloaded to thread pool
        probe_embedding = await _extract_voice_embedding(voice_data)

        # ML-H4: voice replay-attack detection on the search path (advisory +
        # log-only, gated by VOICE_REPLAY_DETECTION_ENABLED). 1:N search has no
        # claimed user_id, so we key the per-sample fingerprint cache by tenant.
        await _run_replay_check(
            voice_data,
            user_id=f"search:{tenant_id or 'global'}",
            tenant_id=tenant_id,
        )

        # F10: scope the 1:N search to the requesting tenant. The repository
        # adds an ``AND tenant_id = $N`` predicate when tenant_id is provided
        # (same as the face repository), preventing cross-tenant matches.
        repo = get_voice_repository()
        matches = await repo.find_similar(
            probe_embedding,
            threshold=SEARCH_THRESHOLD,
            tenant_id=tenant_id,
        )

        logger.info(f"Voice search complete: {len(matches)} matches")

        return {
            "matches": [
                {"user_id": m[0], "similarity": round(1.0 - m[1], 4)}
                for m in matches
            ],
            "total_matches": len(matches),
        }

    except ValueError as e:
        logger.warning(f"Voice search validation error: {e}")
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Voice search failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Voice search failed. Please try again.")


# -- GET /voice/{user_id}/exists ----------------------------------------------


class ExistsResponse(BaseModel):
    """Lightweight enrollment-existence probe response.

    Returned by ``GET /voice/{user_id}/exists`` (and the symmetric face route).
    Used by identity-core-api's ``EnrollmentHealthService`` to learn whether a
    user REALLY has a voiceprint, instead of FAKING VOICE/FACE as always-enrolled
    (which routed un-enrolled users into a voice step that could never pass —
    login triage F2/F7).
    """

    user_id: str
    exists: bool


@router.get("/voice/{user_id}/exists", response_model=ExistsResponse)
async def voice_exists(user_id: str) -> ExistsResponse:
    """Return whether the user has a live (non-deleted) voice enrollment.

    CHEAP existence probe — it never runs inference or decrypts a vector; it
    issues a single ``SELECT EXISTS(...)`` against ``voice_enrollments``. Scoped
    by ``user_id`` only, matching the ``/voice/verify`` path (voice verify is not
    tenant-scoped). Any enrollment row (CENTROID or INDIVIDUAL) counts.
    """
    try:
        user_id = validate_user_id(user_id)
        repo = get_voice_repository()
        present = await repo.exists(user_id)
        logger.info(f"Voice enrollment existence probe: user_id={user_id}, exists={present}")
        return ExistsResponse(user_id=user_id, exists=present)
    except ValueError as e:
        logger.warning(f"Voice existence validation error: {e}")
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Voice existence check failed: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail="Voice enrollment existence check failed. Please try again.",
        )


# -- DELETE /voice/{user_id} ---------------------------------------------------


@router.delete("/voice/{user_id}", response_model=BiometricResponse)
async def delete_voice(user_id: str) -> BiometricResponse:
    """Soft-delete all voice enrollments for a user."""
    try:
        user_id = validate_user_id(user_id)

        logger.info(f"Voice deletion request: user_id={user_id}")

        repo = get_voice_repository()
        deleted = await repo.delete_by_user_id(user_id)

        if not deleted:
            return BiometricResponse(
                success=True,
                message="No voice enrollment found to delete",
                user_id=user_id,
            )

        logger.info(f"Voice data deleted: user_id={user_id}")

        return BiometricResponse(
            success=True,
            message="Voice data deleted successfully",
            user_id=user_id,
        )

    except ValueError as e:
        logger.warning(f"Voice deletion validation error: {e}")
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Voice deletion failed: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail="Voice deletion failed. Please try again.",
        )
