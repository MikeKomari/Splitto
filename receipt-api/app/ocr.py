"""Pure ONNX Runtime PP-OCRv6_small OCR engine (zero PaddlePaddle)."""

from __future__ import annotations

import ctypes
import gc
import os
import threading
from pathlib import Path
from typing import Any
from unittest.mock import patch

import cv2
import numpy as np

MAX_IMAGE_SIDE = 1600


def _load_malloc_trim() -> Any:
    try:
        return ctypes.CDLL("libc.so.6").malloc_trim
    except (OSError, AttributeError):
        return None


_MALLOC_TRIM = _load_malloc_trim()


class ImageDecodeError(ValueError):
    """Raised when uploaded bytes cannot be decoded as an image."""


def decode_image(image_bytes: bytes) -> np.ndarray:
    """Decode JPEG/PNG/WebP bytes (cv2 applies EXIF orientation automatically) and cap resolution."""
    if not image_bytes:
        raise ImageDecodeError("Uploaded image file is empty.")

    img = cv2.imdecode(np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None or img.size == 0:
        raise ImageDecodeError("Invalid or unsupported image file.")

    h, w = img.shape[:2]
    longest = max(h, w)
    if longest > MAX_IMAGE_SIDE:
        scale = MAX_IMAGE_SIDE / float(longest)
        img = cv2.resize(img, (max(1, round(w * scale)), max(1, round(h * scale))), interpolation=cv2.INTER_AREA)
    return img


def encode_jpeg_for_vision(image_bytes: bytes, quality: int = 85) -> bytes:
    """EXIF-orient and downscale uploaded image bytes to compact JPEG for vision LLM fallback."""
    bgr = decode_image(image_bytes)
    ok, enc = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    if not ok:
        raise ImageDecodeError("Failed to encode image as JPEG.")
    return enc.tobytes()


def _order_quad(pts: np.ndarray) -> np.ndarray:
    """Order 4 quad corners clockwise from top-left: [tl, tr, br, bl]."""
    s = pts.sum(axis=1)
    d = pts[:, 1] - pts[:, 0]
    return np.array([pts[s.argmin()], pts[d.argmin()], pts[s.argmax()], pts[d.argmax()]], dtype=np.float32)


def rotate_boxes(boxes: np.ndarray, img_shape: tuple[int, int], rot_code: int) -> np.ndarray:
    """Rotate (N, 4, 2) quad coordinates to match cv2.rotate(img, rot_code)."""
    h, w = img_shape
    x, y = boxes[..., 0], boxes[..., 1]
    if rot_code == cv2.ROTATE_90_COUNTERCLOCKWISE:
        out = np.stack([y, (w - 1) - x], axis=-1)
    elif rot_code == cv2.ROTATE_90_CLOCKWISE:
        out = np.stack([(h - 1) - y, x], axis=-1)
    elif rot_code == cv2.ROTATE_180:
        out = np.stack([(w - 1) - x, (h - 1) - y], axis=-1)
    else:
        return boxes
    return np.array([_order_quad(q) for q in out], dtype=np.float32)


def _pick_90_rotation(engine: Any, bgr: np.ndarray, boxes: np.ndarray, vert_idx: np.ndarray, heights: np.ndarray) -> int:
    """Pick 90° CCW vs 90° CW using the 3 longest vertical text strips."""
    h, w = bgr.shape[:2]
    top = vert_idx[np.argsort(heights[vert_idx])[::-1][:3]]
    crops = []
    for idx in top:
        q = boxes[idx]
        x0, y0 = max(0, int(q[:, 0].min())), max(0, int(q[:, 1].min()))
        x1, y1 = min(w, int(q[:, 0].max())), min(h, int(q[:, 1].max()))
        if x1 > x0 and y1 > y0:
            crops.append(bgr[y0:y1, x0:x1])
    if not crops:
        return cv2.ROTATE_90_COUNTERCLOCKWISE

    _, ccw_scores = engine.recognize([cv2.rotate(c, cv2.ROTATE_90_COUNTERCLOCKWISE) for c in crops])
    ccw_mean = sum(ccw_scores) / len(ccw_scores) if ccw_scores else 0.0
    if ccw_mean >= 0.85:
        return cv2.ROTATE_90_COUNTERCLOCKWISE

    _, cw_scores = engine.recognize([cv2.rotate(c, cv2.ROTATE_90_CLOCKWISE) for c in crops])
    cw_mean = sum(cw_scores) / len(cw_scores) if cw_scores else 0.0
    return cv2.ROTATE_90_CLOCKWISE if cw_mean > ccw_mean else cv2.ROTATE_90_COUNTERCLOCKWISE


def _recognize_boxes(
    engine: Any, bgr: np.ndarray, boxes: np.ndarray, crop_by_polys: Any, sort_quad_boxes: Any
) -> tuple[list[dict[str, Any]], float]:
    sorted_boxes = sort_quad_boxes(boxes)
    valid_boxes, valid_crops = [], []
    for box, crop in zip(sorted_boxes, crop_by_polys(bgr, sorted_boxes)):
        if crop is not None:
            valid_boxes.append(box)
            valid_crops.append(crop)
    if not valid_crops:
        return [], 0.0
    texts, scores = engine.recognize(valid_crops)
    results = [
        {"text": t.strip(), "box": [[float(p[0]), float(p[1])] for p in box.tolist()]}
        for t, box in zip(texts, valid_boxes)
        if t and t.strip()
    ]
    return results, (float(sum(scores) / len(scores)) if scores else 0.0)


class OcrEngine:
    def __init__(self, engine: Any, crop_by_polys: Any, sort_quad_boxes: Any) -> None:
        self._engine = engine
        self._crop_by_polys = crop_by_polys
        self._sort_quad_boxes = sort_quad_boxes
        self._lock = threading.Lock()

    def __call__(self, image_bytes: bytes) -> list[dict[str, Any]]:
        bgr = decode_image(image_bytes)
        with self._lock:
            try:
                boxes, _ = self._engine.detect(bgr)
                if len(boxes) == 0:
                    return []

                widths = boxes[..., 0].max(axis=1) - boxes[..., 0].min(axis=1)
                heights = boxes[..., 1].max(axis=1) - boxes[..., 1].min(axis=1)
                vert_idx = np.where(heights > 1.3 * widths)[0]
                horiz_idx = np.where(widths > 1.3 * heights)[0]

                # Sideways/horizontal receipt: rotate image & boxes to upright without re-running detect.
                if len(vert_idx) > len(horiz_idx):
                    rot = _pick_90_rotation(self._engine, bgr, boxes, vert_idx, heights)
                    boxes = rotate_boxes(boxes, bgr.shape[:2], rot)
                    bgr = cv2.rotate(bgr, rot)
                    results, _ = _recognize_boxes(self._engine, bgr, boxes, self._crop_by_polys, self._sort_quad_boxes)
                    return results

                results, mean_score = _recognize_boxes(
                    self._engine, bgr, boxes, self._crop_by_polys, self._sort_quad_boxes
                )
                # Upside-down (180°) portrait receipt fallback: only runs when recognition confidence is low.
                if results and mean_score < 0.75:
                    boxes_180 = rotate_boxes(boxes, bgr.shape[:2], cv2.ROTATE_180)
                    res_180, score_180 = _recognize_boxes(
                        self._engine,
                        cv2.rotate(bgr, cv2.ROTATE_180),
                        boxes_180,
                        self._crop_by_polys,
                        self._sort_quad_boxes,
                    )
                    if score_180 > mean_score:
                        return res_180
                return results
            finally:
                # Return peak OCR scratch buffers to the OS to stay within 512 MB containers.
                if _MALLOC_TRIM is not None:
                    gc.collect()
                    _MALLOC_TRIM(0)

    def close(self) -> None:
        close_fn = getattr(self._engine, "close", None)
        if callable(close_fn):
            close_fn()


def load_ocr_engine() -> OcrEngine:
    """Load baked PP-OCRv6_small ONNX weights via ppocrv6-onnx-naf (CPU-only)."""
    model_dir = Path(os.getenv("OCR_MODEL_DIR", "/models/ocr"))
    det = model_dir / "det" / "inference.onnx"
    rec = model_dir / "rec" / "inference.onnx"
    char_dict = model_dir / "rec_char_dict.txt"
    for p in (det, rec, char_dict):
        if not p.is_file():
            raise FileNotFoundError(f"Missing baked OCR asset: {p}")

    import onnxruntime as ort
    from ppocrv6_onnx import PPOCRv6Onnx, crop_by_polys, sort_quad_boxes

    # Disable ORT's sticky CPU arena and cap threads so the container stays under 512 MB RAM.
    opts = ort.SessionOptions()
    opts.enable_cpu_mem_arena = False
    opts.enable_mem_pattern = False
    opts.intra_op_num_threads = max(1, int(os.getenv("OMP_NUM_THREADS", "1")))
    opts.inter_op_num_threads = 1

    orig_session = ort.InferenceSession
    with patch.object(ort, "InferenceSession", lambda *a, **kw: orig_session(*a, sess_options=opts, **kw)):
        engine = PPOCRv6Onnx(str(det), str(rec), str(char_dict), rec_batch_size=2, prefer_accelerator=False)
    return OcrEngine(engine, crop_by_polys, sort_quad_boxes)
