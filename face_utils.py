"""
Face recognition utilities using InsightFace (ArcFace / ONNX).

Model: buffalo_l (ResNet100 ArcFace + RetinaFace detector)
  - 512-d normed embeddings, cosine similarity matching
  - Handles similar Indian faces, angled photos, low-quality enrollment images
  - det_size=640: larger detection grid for distant / tilted faces

Similarity thresholds for buffalo_l normed embeddings:
  > 0.30  likely same person (low quality / extreme angle)
  > 0.40  confident match  ← default FACE_MATCH_TOLERANCE
  > 0.55  high confidence
  > 0.70  very high confidence
"""

import io
import json
import time
import base64
import logging
import threading

import numpy as np
from PIL import Image

# Register HEIC/HEIF opener so Pillow can decode iPhone photos (.heic/.heif).
try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:
    logging.getLogger(__name__).warning(
        "pillow-heif not installed — HEIC/HEIF iPhone photos will fail encoding."
    )

logger = logging.getLogger(__name__)

# ── InsightFace model singleton (loaded once per process) ──────────────────────
_face_app = None
_face_app_lock       = threading.Lock()
_face_inference_lock = threading.Lock()  # serialises app.get() — ONNX session state is not thread-safe


def _get_face_app():
    global _face_app
    if _face_app is None:
        with _face_app_lock:
            if _face_app is None:
                from insightface.app import FaceAnalysis
                logger.info("Loading InsightFace buffalo_l model...")
                app = FaceAnalysis(
                    name="buffalo_l",
                    root="/app/.insightface",
                    providers=["CPUExecutionProvider"],
                )
                # 320×320 detection grid: lower memory per inference, still accurate
                # for close-up phone selfies. Was 640×640 but caused OOM on 2GB instances.
                app.prepare(ctx_id=0, det_size=(320, 320), det_thresh=0.3)
                _face_app = app
                logger.info("InsightFace buffalo_l model loaded successfully.")
    return _face_app


# ── Student face encoding cache ───────────────────────────────────────────────

class FaceCache:
    """Thread-safe in-memory cache for student face encodings."""

    def __init__(self, ttl: int = 3600):
        self._data = None
        self._timestamp = 0.0
        self._ttl = ttl
        self._lock = threading.Lock()

    def get(self):
        with self._lock:
            if self._data is not None and (time.time() - self._timestamp) < self._ttl:
                return self._data
            return None

    def set(self, data):
        with self._lock:
            self._data = data
            self._timestamp = time.time()
            logger.info(f"Face cache updated: {len(data)} student encodings.")

    def invalidate(self):
        with self._lock:
            self._data = None

    @property
    def age_seconds(self):
        if self._data is None:
            return None
        age = time.time() - self._timestamp
        return age if age < self._ttl else None  # None when TTL already expired

    @property
    def size(self):
        return len(self._data) if self._data is not None else 0


# ── Image helpers ─────────────────────────────────────────────────────────────

def decode_base64_image(b64_string: str) -> np.ndarray:
    """Decode a base64 image (with or without data URI prefix) to RGB numpy array."""
    if "," in b64_string:
        b64_string = b64_string.split(",", 1)[1]
    image_bytes = base64.b64decode(b64_string)
    image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    return np.array(image)


# ── Face encoding ─────────────────────────────────────────────────────────────

def _encode_largest_face(image_array: np.ndarray):
    """
    Internal helper. Returns (embedding, bbox, det_score, error).
    Selects the largest detected face in the frame.
    """
    app = _get_face_app()
    with _face_inference_lock:
        faces = app.get(image_array)

    if not faces:
        return None, None, None, "No face detected in the image."

    largest = max(
        faces,
        key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1])
    )
    embedding = largest.normed_embedding
    if embedding is None:
        return None, None, None, "Face detected but could not generate embedding (try facing the camera directly)."

    det_score = float(getattr(largest, "det_score", 1.0))
    return embedding, largest.bbox, det_score, None


def encode_face_from_array(image_array: np.ndarray):
    """
    Detect and encode the primary face in an RGB numpy array.
    Returns (embedding, None) or (None, error_message).
    """
    embedding, _, _, err = _encode_largest_face(image_array)
    return embedding, err


def encode_face_with_bbox(image_array: np.ndarray):
    """
    Detect and encode the primary face, also returning bbox and det_score.
    Returns (embedding, bbox, det_score, error).
    bbox is needed by liveness_utils.check_liveness().
    det_score is the face detection confidence (0–1).
    """
    return _encode_largest_face(image_array)


def encode_face_from_bytes(image_bytes: bytes):
    """
    Encode a face from raw image bytes (e.g. downloaded from Zoho Creator URL).
    Returns (embedding, det_score, error).

    Auto-corrects EXIF orientation first (handles sideways mobile photos).
    If no face is found at the corrected orientation, tries 90/180/270° rotations
    so a photo uploaded at the wrong angle doesn't silently fail.
    """
    try:
        import warnings
        from PIL import ImageOps
        try:
            # Suppress DecompressionBombWarning — we handle oversized images ourselves
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                image = Image.open(io.BytesIO(image_bytes))
        except Exception:
            # Explicit HEIC/HEIF fallback for iPhone photos (.heic content-type=octet-stream).
            # pillow-heif's opener registration may not fire in all Gunicorn worker configs;
            # calling the API directly is always reliable.
            # iPhone portrait/HDR photos embed depth maps and gain maps as auxiliary
            # images — use primary_image to extract only the main photo and avoid
            # the "Too many auxiliary image references" error from older libheif.
            try:
                import pillow_heif
                heif_file = pillow_heif.open_heif(io.BytesIO(image_bytes), convert_hdr_to_8bit=True)
                primary = heif_file.primary_image if hasattr(heif_file, "primary_image") else heif_file[0]
                image = primary.to_pillow()
                logger.info("HEIC image decoded via pillow_heif direct API")
            except Exception as heic_err:
                raise ValueError(f"Unsupported image format (HEIC fallback also failed: {heic_err})")

        # Cap oversized photos before loading pixels into RAM.
        # A 25MB JPEG can decompress to 171M pixels (~500MB RAM) and cause OOM.
        # draft() tells libjpeg to decode at a reduced scale (JPEG only); thumbnail()
        # is a safety net for PNG/WebP/etc where draft() is a no-op.
        _MAX_DIM = 1920
        _w, _h = image.size
        if max(_w, _h) > _MAX_DIM:
            image.draft('RGB', (_MAX_DIM, _MAX_DIM))
            logger.info(f"Large photo {_w}x{_h} ({len(image_bytes)//1024}KB) — using reduced decode for face encoding")

        # Apply EXIF rotation tag so the pixel data matches the visual orientation
        image = ImageOps.exif_transpose(image)
        image = image.convert("RGB")

        # Final safety cap for non-JPEG formats where draft() is a no-op
        if max(image.size) > _MAX_DIM:
            image.thumbnail((_MAX_DIM, _MAX_DIM), Image.LANCZOS)
            logger.info(f"Downsampled to {image.size[0]}x{image.size[1]} for face encoding")

        embedding, _, det_score, err = _encode_largest_face(np.array(image))
        if embedding is not None:
            return embedding, det_score, err

        # Brute-force remaining rotations for photos with missing/wrong EXIF
        for angle in (90, 180, 270):
            rotated = image.rotate(angle, expand=True)
            embedding, _, det_score, err = _encode_largest_face(np.array(rotated))
            if embedding is not None:
                logger.info(f"Face found after {angle}° rotation — enrollment photo was sideways")
                return embedding, det_score, err

        return None, None, "No face detected in the image."
    except Exception as e:
        return None, None, str(e)


# ── Face matching ─────────────────────────────────────────────────────────────

def find_best_match(
    submitted_embedding: np.ndarray,
    students: list,
    tolerance: float = 0.50,
    min_margin: float = 0.08,
    top_k: int = 2,
):
    """
    Find the best-matching student using cosine similarity.
    InsightFace normed embeddings: dot product = cosine similarity in [-1, 1].

    Each student dict must have "encodings": [np.ndarray, ...] — a list of one
    or more stored embeddings (enrollment photo + verified live captures).

    A student's score is the mean of their `top_k` highest similarities (or of
    all they have, if fewer). Taking only the single best embedding meant every
    extra stored embedding was another chance to cross the tolerance, so one weak
    or wrongly-learned embedding could carry a false match on its own.

    tolerance:  minimum student score to accept as a match.
    min_margin: the winner must beat the best *other* student by at least this
                much; otherwise the face is ambiguous and nothing is returned
                (the user simply retries). Skipped when there is no other student.
    """
    if not students:
        return None, 0.0

    # Build flat list — multiple embeddings per student map back to student index
    all_embeddings = []
    student_indices = []
    for i, student in enumerate(students):
        for emb in student.get("encodings", []):
            all_embeddings.append(emb)
            student_indices.append(i)

    if not all_embeddings:
        return None, 0.0

    matrix = np.array(all_embeddings, dtype=np.float32)           # (total_embs, 512)
    similarities = np.dot(matrix, submitted_embedding.astype(np.float32))  # (total_embs,)

    # Per-student score = mean of that student's top_k similarities
    per_student: dict = {}
    for sim, idx in zip(similarities, student_indices):
        per_student.setdefault(idx, []).append(float(sim))
    k = max(1, int(top_k))
    scores = {
        idx: float(np.mean(sorted(sims, reverse=True)[:k]))
        for idx, sims in per_student.items()
    }

    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    best_student_idx, best_score = ranked[0]
    runner_up_idx, runner_up_score = ranked[1] if len(ranked) > 1 else (None, None)
    margin = (best_score - runner_up_score) if runner_up_score is not None else None

    logger.info(
        f"Best similarity: {best_score:.3f} (tolerance: {tolerance}) "
        f"— student: {students[best_student_idx]['name']} "
        + (f"| runner-up: {runner_up_score:.3f} {students[runner_up_idx]['name']} "
           f"(margin {margin:.3f}, min {min_margin}) " if margin is not None else "")
        + f"({len(all_embeddings)} total embeddings across {len(students)} students)"
    )

    if best_score < tolerance:
        return None, 0.0

    if margin is not None and margin < min_margin:
        logger.warning(
            f"Ambiguous match rejected: {students[best_student_idx]['name']} {best_score:.3f} vs "
            f"{students[runner_up_idx]['name']} {runner_up_score:.3f} (margin {margin:.3f} < {min_margin})"
        )
        return None, 0.0

    # Scale to 0–100% between tolerance and 0.75 (practical upper bound)
    upper = max(0.75, tolerance + 0.10)
    confidence = round(min((best_score - tolerance) / (upper - tolerance) * 100, 99.9), 1)
    return students[best_student_idx], confidence


# ── Embedding serialisation ───────────────────────────────────────────────────

def embedding_to_json(embedding: np.ndarray) -> str:
    """Serialise a 512-d numpy embedding to a compact JSON string for storage."""
    return json.dumps([round(float(v), 6) for v in embedding])


def json_to_embedding(json_str: str) -> np.ndarray:
    """Deserialise a JSON string back to a normalised numpy embedding."""
    arr = np.array(json.loads(json_str), dtype=np.float32)
    norm = np.linalg.norm(arr)
    if norm > 0:
        arr = arr / norm   # re-normalise in case of float rounding
    return arr


# Eagerly load the model at import time so Gunicorn --preload bakes it into the
# master process before forking workers. Workers inherit via OS copy-on-write,
# meaning the model is loaded once (~350 MB) rather than N times per worker.
# Without this, _get_face_app() is lazy and --preload has no effect.
try:
    _get_face_app()
except Exception as _e:
    logger.warning(f"buffalo_l eager pre-load failed at import: {_e} — will retry on first request")
