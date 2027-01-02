# Changelog - Biometric Processor

## [Unreleased]

### 2027-01-02 - `/verify` states what it checked about a live person

- `VerificationResponse.liveness` = `{checked, is_live, backend}`. `POST /verify` sets it on
  every 200 answer; `POST /verify-embedding` leaves it null, because without a picture nothing
  was checked. `checked` is false when the anti-spoof model is missing (policy `fail_open`)
  or gave no answer and the hybrid backend decided without it;
  `is_live` is false when a block was suppressed with `ANTISPOOF_BLOCK_ENFORCE=false`.
- identity-core-api accepts a picture for an enforced tenant only with both true. Additive
  field, no behaviour change for other callers. Deploy this before enforcing a tenant.

### 2027-01-02 - Only its owner can change a puzzle session

- `PuzzleSessionManager` compares the owner (`user_id` + `tenant_id`) before it changes any
  state. A verdict request for another owner still answers `verified:false`, and no longer
  consumes the owner's session.
- `POST /liveness/puzzle-session/{session_id}/challenge` accepts optional `user_id` and
  `tenant_id`. If either is sent, both must match the owner; otherwise the answer is the 404 of
  an unknown session and no attempt is counted. Without them the endpoint behaves as before, so
  this service and identity-core-api can be deployed in either order. Submissions are checked
  only once identity-core-api sends both fields; until then each unchecked submission is logged
  as a warning.

### 2026-11-09 - `alembic upgrade head` builds the schema on an empty database (#189)

- `models.py`: `FaceEmbeddingModel.metadata` and `APIKeyModel.metadata` are now the attribute
  `meta` mapped to a column named `metadata` (the name is reserved by SQLAlchemy Declarative,
  so importing the models, and with it every alembic command, failed). `api_keys.metadata`
  exists in the migrated schema; `face_embeddings` has no `metadata` column (model drift, below).
- `alembic/env.py` no longer imports the models and sets `target_metadata = None`:
  autogenerate is disabled. The models do not describe the migrated schema
  (`FaceEmbeddingModel` differs from `face_embeddings`; `voice_enrollments`,
  `client_embedding_observations` and `biometric_data` have no model), so
  `alembic revision --autogenerate` proposed dropping live tables. It and `alembic check`
  now stop with "does not provide a MetaData object". Write revisions by hand.
- 0001: the four `postgresql.ENUM(...)` columns pass the type as `name=`; the positional
  argument is an enum value, so the types had no name and `proctor_sessions` failed.
- New revision `0002a_embedding_tables` between 0002 and 0003 creates `face_embeddings` and
  `voice_enrollments` (`IF NOT EXISTS`) in the shape the pgvector repositories use. No
  revision created them before, so 0003 and 0005 failed on an empty database. A database
  already at 0003 or later never runs it. An existing table is kept only when it already
  has every column 0002a creates; otherwise (for example `face_embeddings` from
  `scripts/init-db.sql`) the upgrade stops with an error naming the missing columns. Its
  downgrade drops the two tables only while both are empty and refuses while either stores
  an enrollment.
- 0004 widens `alembic_version.version_num` to `VARCHAR(64)` before its own 34-character
  revision id is stamped into the default `VARCHAR(32)` column.
- CI: new `Alembic Migrations (empty DB)` job (pgvector pg17) runs `upgrade head`, a
  `downgrade base` / `upgrade head` round trip, and
  `tests/integration/persistence/test_alembic_empty_database.py`, which drives the face,
  voice and client-observation repositories through the migrated schema, plus
  `test_alembic_existing_database.py` (pre-existing tables, guarded downgrade, autogenerate
  refusal) in scratch databases. The CI path filters now include `alembic.ini` and
  `requirements*.lock`. The integration
  job now builds its schema with `alembic upgrade head` instead of a hand-written copy.
- `PgVectorEmbeddingRepository.find_created_at` used `pytz`, which is not installed (pandas 3
  dropped it), so it logged an error and returned `None` for every user and the aged-template
  threshold in `VerifyFaceUseCase` never applied. It now uses `datetime.timezone.utc`. Found by
  the new repository test against the migrated schema. Effect today: only enrollments older
  than `VERIFICATION_THRESHOLD_AGED_YEARS` (default 2) get `VERIFICATION_THRESHOLD_AGED`.
- Not changed: the proctoring tables from 0001 still differ from what
  `PostgresSessionRepository` / `PostgresIncidentRepository` write. Both are unused while
  `PROCTOR_STORAGE_TYPE=memory` and `PROCTORING_ROUTER_ENABLED=false` (the defaults).

### 2026-11-09 - Challenge draws come from the OS CSPRNG behind a random source port

- New port `app/domain/interfaces/random_source.py` (`IRandomSource`: choice, sample,
  randint, shuffle) and adapter `app/infrastructure/security/random_source.py`;
  `csprng_random_source()` draws from `secrets.SystemRandom`. The container exposes one
  `get_random_source()` singleton and injects it everywhere.
- Every challenge draw now goes through it instead of the module-level `random`
  functions (Mersenne Twister, predictable from observed output): Puzzle session
  challenges, order and finger targets (`PuzzleSessionManager`), the legacy puzzle
  generator, active-liveness order and flash colour, gesture order, finger and math
  targets, and shape templates. Draw semantics are unchanged (same calls, same ranges).
- Tests inject a seeded source; a fixed-seed chi-square smoke test checks the session
  sampler is uniform over ordered pairs, first position and finger targets. A fitness test
  fails if `app/api`, `app/application` or `app/domain` imports `random` or uses
  `numpy.random`.

### 2026-11-04 - Deploys pulled by the mordecai deployer; Hetzner deploy workflow removed

- Removed `.github/workflows/deploy-hetzner.yml`. It deployed over SSH to the
  decommissioned Hetzner box or waited for a self-hosted runner that a public repository
  must not have. Production on mordecai is now deployed by the FIVUCSAS pull deployer
  (`infra/deployer/`), which ships the newest `main` commit with a green `CI Pipeline` push
  run and rolls back on a failed health check. CI is unchanged.

### 2026-11-02 — Puzzle verdict `trace_digest` for the attested puzzle binding (opt-in field)

- New `app/application/services/puzzle_trace_digest.py`: canonical SHA-256 digest of each
  ACCEPTED v2 trace (`FPT1` encoding) and of the session (`FPS1`, accepted challenges in
  issued order). Stored per challenge on a successful v2 SUBMIT.
- Verdict request gains `include_trace_digest` (default false); on a passing v2 session the
  response then carries `trace_digest`. Without the field the response is byte-identical.
  identity-core-api requests it only for attested bindings
  (identity-core-api `docs/ATTESTED_PUZZLE_BINDING.md`).
- `PuzzleSessionManager.verdict_with_trace_digest` (the existing `verdict_with_details` /
  `verdict` keep their return shapes). Golden vector shared with client-apps.

### 2026-11-01 — Puzzle contract v2: security-review fixes (flag OFF, `PUZZLE_TRACE_V2_ENABLED`)

- **S1 store hygiene:** `purge_expired` now runs (amortised, ≤ every 30 s) on create and
  submit (both contracts; not observable, still 404); v2 only: ≤5 open sessions per
  (tenant,user) (oldest evicted); per-challenge face windows stored as float32 landmarks and only when
  CREATE did not send `require_identity_binding: false` (new optional CREATE field).
- **S5 version handshake:** verdict response adds `binding_checked: true` only when a
  required binding check ran and passed on a v2 session; omitted otherwise
  (`response_model_exclude_none`), so v1 / no-binding responses are unchanged.
  New `PuzzleSessionManager.verdict_with_details`; `verdict()` keeps its 2-tuple.
- **N4:** v2 CREATE filters `light`, `shape_trace`, `hold_position` out of the allow-list
  (unsatisfiable under v2); none left → 400.
- **S3:** comment at the SUBMIT route + manager: `verify_trace` is synchronous on purpose;
  moving it off the loop needs a per-session lock. No functional change.
- **B1 wording:** "split-capture binding" renamed to "binding-frame consistency check" in
  comments/docs; it only checks the client-declared frame against the client's own trace,
  a modified client can pass it, and real binding needs server-observed image data or
  attested capture. Wire fields unchanged.
- Thresholds/metric definitions untouched (B2: separate calibration on real video).

### 2026-11-01 — Puzzle session contract v2: server-side landmark-trace re-scoring (flag OFF)

- **Gap closed (behind `PUZZLE_TRACE_V2_ENABLED`, default false):** the auth-path puzzle
  SUBMIT accepted one client-computed scalar per challenge and only thresholded it, so a
  modified client could forge a pass; order, duration and difficulty were not enforced.
- New `app/application/services/puzzle_trace_verifier.py`: recomputes EAR/MAR/brow/head
  pose (face) and finger count/wave/flip/hold/tap/pinch/peek (hand) from a submitted
  landmark trace, enforces per-action temporal shape, duration floors/ceiling, timestamp
  sanity and anti-synthesis plausibility, then applies the unchanged
  `score_action_metrics` thresholds. Hand detectors reused via the new
  `ActiveGestureLivenessManager.evaluate_trace`.
- `PuzzleSessionManager` v2: scalar-only submissions rejected, issued order enforced,
  3 attempts per challenge then the session is burned, trace span bounded by the
  server-observed elapsed time, difficulty enforced (count floor + hold frames),
  optional `binding_frame` consistency check at the verdict (see the review-fix entry
  above for its limits). Clock injectable for tests.
- Schemas/routes: `trace` on SUBMIT, `require_identity_binding` + `binding_frame` on
  VERDICT, `trace_contract` + `trace_face_indices` on CREATE. v1 unchanged when OFF.
- Tests: 82 new (`tests/unit/application/services/test_puzzle_trace_verifier.py`,
  `test_puzzle_session_v2.py`) using realistic traces generated from the MediaPipe
  canonical face model (`puzzle_trace_factory.py`).

### 2026-11-01 — Early paper drafts moved out of this repository

- The three early manuscript drafts `docs/FIVUCSAS_Biometric_Processor_Paper{,_v2,_v3}.docx`
  were moved to the team's private publication repository and withdrawn from use. Their
  evaluation sections reported results (e.g. OULU-NPU and internal-corpus figures) that are not
  backed by any experiment, dataset or result file in the FIVUCSAS repositories. The verified
  evaluation lives in `spoof-detector/paper/` and the publication program. No code change.

### 2026-05-30 — Multi-image enroll liveness + eMRTD NFC passive authentication

- **P0: liveness on `/enroll/multi` (fail-closed).** `/enroll/multi` previously ran
  NO liveness while single `/enroll` did — a photo/screen replay could be enrolled
  via the multi-image path. The multi-image use case (`enroll_multi_image.py`) now
  runs the SAME `CheckLivenessUseCase` (UniFace MiniFASNet passive + DeepFace
  anti-spoof veto) on EVERY frame BEFORE extracting/fusing its embedding; one
  non-live frame rejects the whole enrollment (`LivenessCheckFailedError` → 400).
  Gated by the existing `ENROLL_LIVENESS_ENABLED` (default ON); injected via
  `get_enroll_multi_image_use_case()`. CPU-only. New unit tests prove spoof-reject,
  live-accept, first-frame short-circuit, and the disabled-flag escape hatch.
- **P0: eMRTD NFC passive authentication (`POST /nfc/verify-authenticity`).** New
  CPU-only endpoint implementing ICAO 9303 Part 11 passive auth: verifies DG hashes
  against the SOD's LDS Security Object, the SOD CMS signature against the embedded
  Document Signer cert, and the DS→CSCA chain. Fail-closed authoritative verdict
  (`is_authentic`, `reason_code`, `ds_subject`, `csca_matched`, `dg_hash_results`,
  …). Pure Python crypto (`asn1crypto` + `cryptography`) — no GPU, no ML. Domain
  logic in `app/domain/services/emrtd_passive_auth.py`. Operator-provisioned CSCA
  trust store at `NFC_CSCA_TRUST_DIR` (default `app/core/csca_trust_store/`); empty
  store ⇒ `NO_TRUST_STORE`/`is_authentic=false`. Consumed by identity-core-api
  `NfcDocumentAuthHandler`. New unit tests (service + route) build a self-signed
  CSCA/DS/SOD fixture and cover happy-path, DG-mismatch, bad-signature, untrusted-DS,
  empty-store, and ECDSA-DS. Adds `asn1crypto==1.5.1` to the lock (pure-Python,
  digest-pinned build otherwise unchanged).

### 2026-05-30 — Canonical reproducible build restored + honest-green CI (P0-2b, P2-2)

- **P0-2b (PR #125, DEPLOYED)** — canonical from-scratch `Dockerfile` build RESTORED:
  both `FROM` lines pinned by digest (`python:3.12-slim@sha256:090ba77e…`) and the
  known-good lock applied as pip `-c` constraints, so the previously-segfaulting
  UniFace MiniFASNet ONNX preload now boots CLEAN under the prod
  `read_only`+`cap_drop:ALL` runtime (HTTP 200, 0 restarts). `Dockerfile.liveness-overlay`
  is demoted to a fallback. See CLAUDE.md "Canonical reproducible build RESTORED".
- **P2-2 (PR #124–#129)** — CI is honestly green (647 unit pass): removed all
  `--ignore` / `continue-on-error` masking; lazy DeepFace import lets `app.main`
  import without TensorFlow; the genuinely-stack-dependent integration files are
  env-gated (`RUN_FULL_STACK_INTEGRATION` / `RUN_PROCTORING_INTEGRATION`) rather
  than hidden. All five CI jobs green.

### Docs — 2026-05-28 (freshness audit)
- Corrected stale config defaults (`VERIFICATION_THRESHOLD` 0.6 → 0.45, `LIVENESS_MODE` code default vs prod override documented)
- Added missing env vars (`FIVUCSAS_EMBEDDING_KEY`, `ANTISPOOF_BLOCK_ENFORCE`) to README and DOCKER_SETUP
- Marked GPU-only models/backends (`ArcFace`, `VGG-Face`, `GhostFaceNet`, `retinaface`, `yolo*`) with `ALLOW_HEAVY_ML=true` requirement
- Fixed Quick Start demo script name (`demo_local.py` → `demo_local_fast.py`)
- Fixed API auth header (`Authorization: Bearer` → `X-API-Key`) in API_DOCUMENTATION
- Corrected Python version references from 3.11 to 3.12
- Fixed route module count in CLAUDE.md (17 → 27 files / 26 route modules)
- Removed MobileFaceNet attribution from client-embedding description in CLAUDE.md
- Corrected CLAUDE.md route references: removed non-existent `document.py` / `video_interview.py`, removed `TODO.md` reference
- Closed voice roadmap items (fully shipped: /voice/enroll|verify|search|delete, Resemblyzer 256-dim)
- Added anti-spoof algorithm provenance note to ARCHITECTURE.md
- Migrated DOCKER_SETUP.md to `docker compose` v2 syntax; added prod usage section
- Documented undocumented endpoints in README (flash-challenge, nfc, proctoring, liveness-puzzle, verification sub-paths, admin, health probes, metrics)
- Updated copyright year 2025 → 2026

## [2026-05-12] ML review — anti-spoof enforcement + EAR + verify hardening

### Security / Fixes (PR #102)
- **Anti-spoof block enforcement**: `ANTISPOOF_BLOCK_ENFORCE` (default `true`) — assembler "block" verdicts and EAR closed-eye signals now return HTTP 403 (was advisory-only).
- **EAR veto** (`ANTISPOOF_EAR_VETO_ENABLED`, default `false`): single-frame Eye Aspect Ratio closed-eye detection on `/verify`; fails-soft when `face_landmarker.task` asset is absent.
- **Aged-threshold inversion fix**: `VERIFICATION_THRESHOLD_AGED` default corrected from 0.38 to 0.55 (under `distance < threshold`, a lower aged threshold made aged users stricter — the opposite of intent).
- **SHA-256 model pin**: model file integrity checked at startup.
- **Verify-challenge endpoint** added to liveness puzzle router.

## [2026-05-11] Paper P0 + blink cache + anti-spoof wiring

### Features / Fixes
- EAR/blink cache wired from `spoof-detector` package (paper P0, PR #89/#88).
- Anti-spoof flags (`ANTISPOOF_*`) wired through to the assembler (PR #89).
- `spoof-detector` bumped to v0.2.1; `git` added to Dockerfile so pip can fetch the git dep (PR #90).
- NFC MRZ route exposed at `/api/v1/nfc/mrz` (PR #95).
- Real occlusion detection + liveness contradiction policy (PR #94).
- CI green-up: stale test repair across 7 commits (PR #99 + follow-ups).

## [2026-05-07] Embedding encryption-at-rest + P0 session

### Security
- Embedding Fernet encryption-at-rest activated: `pgvector_embedding_repository` now reads/writes ciphertext column with `EmbeddingCipher.from_env()` (PR #73). `FIVUCSAS_EMBEDDING_KEY` is a hard boot requirement from this point.
- `FIVUCSAS_EMBEDDING_KEY` wired through to runtime container in `docker-compose.prod.yml` (PR #78).
- Live-camera analysis fail-closed when liveness detector unavailable (PR #74).
- Anti-replay counts corrupt frames as failures (PR #76).
- Liveness verdict policy + 413 i18n (PR #77).

### Docs — 2026-04-26 (iOS / macOS scope dropped — no-op for this repo)
- Parent FIVUCSAS scope updated 2026-04-26 to permanently drop iOS / iPadOS / macOS (no Apple hardware available). This repo's `README.md`, `ROADMAP.md`, and `CHANGELOG.md` had no forward-looking iOS/macOS content; macOS-as-developer-environment install instructions for Redis and PostgreSQL in `README.md` are unaffected. No code or config changes required.

## [2026-04-19] Audit remediation

Remediation for findings from `docs/audits/AUDIT_2026-04-19.md` (Audit 2 — ML
security). No container rebuild, no commits in this changeset.

### Security
- **ML-C1** (already landed earlier this session) — face + voice pgvector
  `find_similar`/`delete` now require a non-null `tenant_id`; `/search` route
  rejects cross-tenant queries at the SQL layer.
- **ML-H2** — `PIL.Image.MAX_IMAGE_PIXELS = 50_000_000` set at app init to
  block decompression-bomb uploads.
- **ML-H3** — API-key comparison uses `hmac.compare_digest` in `app/main.py`
  and `simple_api_key_middleware.py` (constant-time comparison).
- **ML-H4** — Voice replay-detection skeleton added
  (`app/infrastructure/ml/voice/replay_detector.py`). Spectral-fingerprint
  cosine-similarity check against a per-user Redis LRU cache; structured
  `voice_replay_suspect` log + Prometheus counter. Log-only, gated by
  `VOICE_REPLAY_DETECTION_ENABLED=false` by default.
- **ML-M1** — DeepFace model integrity verification after
  `DeepFace.build_model(...)` — SHA256 of the Facenet512 weight file is
  compared against `settings.DEEPFACE_FACENET512_SHA256`. Empty pinned hash
  logs a warning but does not raise (deploy safety). Mismatch raises
  `RuntimeError("DeepFace model integrity check failed")` to halt startup.
- **ML-M3** — Liveness-step temp-JPEG cleanup in `verification_pipeline.py`
  now uses `try/finally` around `liveness_uc.execute()` so the file cannot
  leak on exception.
- **ML-M4** — Batch endpoints (`/batch/enroll`, `/batch/verify`) are gated
  by a module-level `asyncio.Semaphore(settings.BATCH_MAX_CONCURRENT)` to
  bound in-flight concurrency (default 4).
- **ML-M5** — `find_similar` on face and voice repositories clamps caller-
  supplied `threshold` and `limit` against server-side caps
  (`FIND_SIMILAR_FACE_MAX_THRESHOLD=0.8`,
  `FIND_SIMILAR_VOICE_MAX_THRESHOLD=0.7`, `FIND_SIMILAR_MAX_LIMIT=50`) and
  logs a warning when clamping occurs.

### Config
- New settings in `app/core/config.py`:
  `DEEPFACE_FACENET512_SHA256`, `FIND_SIMILAR_FACE_MAX_THRESHOLD`,
  `FIND_SIMILAR_VOICE_MAX_THRESHOLD`, `FIND_SIMILAR_MAX_LIMIT`,
  `VOICE_REPLAY_DETECTION_ENABLED`, `VOICE_REPLAY_CACHE_SIZE`,
  `VOICE_REPLAY_SIMILARITY_THRESHOLD`.
- `BATCH_MAX_CONCURRENT` default lowered from 5 to 4 to match the
  semaphore guard and the audit recommendation.

### Tests
- `tests/unit/infrastructure/test_voice_replay_detector.py` —
  same-fingerprint-twice flagged; feature-flag-off is a no-op; different
  audio not flagged.

### P1.2 / ML-H1 follow-up
- `requirements-lock.txt` left annotated with a `REGENERATE-ME` preamble.
  Full regeneration punted — see report and GitHub issue #47.

## [Unreleased] - 2026-03-07

### Added
- CLAUDE.md with project context, known issues, and biometric modality status
- ROADMAP.md with phased biometric expansion plan
- Biometric modality integration gap analysis in TODO.md (6 new items: BIO-1 through BIO-6)

### Documented
- Biometric modality status matrix: Face fully working, Fingerprint/Voice are stubs, Iris not implemented
- Fingerprint/Voice stubs cause identity-core-api auth handlers to always fail at runtime
- Only 5 of 20+ endpoint groups are consumed by other services
- Strategic decision needed on unused feature endpoints

### Previous
- Cross-module integration audit (March 2026): 18 issues identified
- Face biometrics fully operational (enroll, verify, search, liveness, quality)
