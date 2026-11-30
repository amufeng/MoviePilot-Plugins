"""Optional face detection for cover cropping (YuNet via onnxruntime).

The mainstream JAV scrapers (JavSP, MDC, MetaTube) all position their
poster crop with a face detector so a fixed crop never slices through
an actress's face; this module gives the plugin the same ability
without a heavy dependency: the YuNet model file (~230 KB) ships in
``assets/`` next to this module and runs on the onnxruntime build
MoviePilot already carries. Detection is strictly best-effort — any
problem (runtime missing, model missing, inference error) disables
the detector for a cooldown and callers fall back to the fixed crop,
so a broken detector can never break scraping.

Preprocessing spec (review S-16, verified end-to-end 2026-11-30):
the 2023mar YuNet export takes the raw 0-255 pixel blob — the model
normalizes internally (opencv_zoo's reference demo feeds
``blobFromImage`` with scalefactor 1.0 and no mean subtraction).
Feeding this module's RGB blob on the SSIS-308 jacket (800x438)
returns the actress's face as fragment boxes at 0.90+ confidence —
the fragment-union behavior the poster pipeline is built around;
a channel-swapped blob scores equivalently, so channel order is
not material for this model.
"""

import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

_MODEL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "assets", "face_detection_yunet_2023mar.onnx")
_INPUT = 640
_MAX_IMAGE_PIXELS = 50_000_000
_STRIDES = (8, 16, 32)
_EXPECTED_OUTPUTS = {f"{kind}_{stride}" for stride in _STRIDES
                     for kind in ("cls", "obj", "bbox")}
# Review S-10: a failed session creation used to latch off for the
# whole process lifetime, silently. Failures now cool down and retry,
# and the first failure is logged.
_RETRY_COOLDOWN = 300.0

_session = None
_failed_at = 0.0
_session_lock = threading.Lock()
_failure_logged = False


def _get_session():
    global _session, _failed_at, _failure_logged
    if _session is not None:
        return _session
    if _failed_at and time.monotonic() - _failed_at < _RETRY_COOLDOWN:
        return None
    with _session_lock:
        if _session is not None:
            return _session
        if _failed_at and time.monotonic() - _failed_at < _RETRY_COOLDOWN:
            return None
        try:
            import onnxruntime as ort

            if not os.path.isfile(_MODEL_PATH):
                raise RuntimeError("YuNet model file missing")
            session = ort.InferenceSession(_MODEL_PATH,
                                           providers=["CPUExecutionProvider"])
            output_names = {o.name for o in session.get_outputs()}
            if not _EXPECTED_OUTPUTS.issubset(output_names):
                raise RuntimeError(
                    "YuNet model output names do not match the expected "
                    f"spec: {sorted(output_names)}")
            _session = session
            _failed_at = 0.0
        except Exception as exc:
            _failed_at = time.monotonic()
            if not _failure_logged:
                _failure_logged = True
                logger.warning("浣熊 人脸检测不可用（%s），海报改走固定裁切，"
                               "%d 秒后重试", exc, int(_RETRY_COOLDOWN))
            return None
    return _session


def _nms(boxes, scores, iou_threshold=0.3):
    import numpy as np

    if len(boxes) == 0:
        return []
    x1, y1 = boxes[:, 0], boxes[:, 1]
    x2, y2 = boxes[:, 0] + boxes[:, 2], boxes[:, 1] + boxes[:, 3]
    areas = boxes[:, 2] * boxes[:, 3]
    order = scores.argsort()[::-1]
    keep = []
    while len(order) > 0:
        i = int(order[0])
        keep.append(i)
        if len(order) == 1:
            break
        rest = order[1:]
        xx1 = np.maximum(x1[i], x1[rest])
        yy1 = np.maximum(y1[i], y1[rest])
        xx2 = np.minimum(x2[i], x2[rest])
        yy2 = np.minimum(y2[i], y2[rest])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        iou = inter / (areas[i] + areas[rest] - inter + 1e-9)
        order = rest[iou <= iou_threshold]
    return keep


def detect_faces(data, conf_threshold=0.7):
    """Detect faces in image bytes.

    Returns a list of ``(x, y, w, h, score)`` boxes in the image's own
    pixel coordinates, best score first; an empty list when detection
    ran and found nothing; ``None`` when the detector is unavailable
    (callers must treat that as "no information", not "no faces").
    """
    session = _get_session()
    if session is None:
        return None
    try:
        import io

        import numpy as np
        from PIL import Image

        if Image.MAX_IMAGE_PIXELS is None \
                or Image.MAX_IMAGE_PIXELS > _MAX_IMAGE_PIXELS:
            Image.MAX_IMAGE_PIXELS = _MAX_IMAGE_PIXELS
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            if width * height > _MAX_IMAGE_PIXELS:
                return None
            image.load()
            rgb = image.convert("RGB")
        width, height = rgb.size
        scale = min(_INPUT / width, _INPUT / height)
        resized = rgb.resize((max(1, round(width * scale)),
                              max(1, round(height * scale))))
        canvas = Image.new("RGB", (_INPUT, _INPUT))
        canvas.paste(resized, (0, 0))
        blob = np.asarray(canvas, dtype=np.float32).transpose(2, 0, 1)[None]
        outputs = session.run(None, {session.get_inputs()[0].name: blob})
        by_name = {o.name: r for o, r in zip(session.get_outputs(), outputs)}

        boxes, scores = [], []
        for stride in _STRIDES:
            cls = by_name[f"cls_{stride}"].reshape(-1)
            obj = by_name[f"obj_{stride}"].reshape(-1)
            bbox = by_name[f"bbox_{stride}"].reshape(-1, 4)
            grid = _INPUT // stride
            score = np.sqrt(np.clip(cls, 0.0, 1.0) * np.clip(obj, 0.0, 1.0))
            for idx in np.nonzero(score >= conf_threshold)[0]:
                row, col = divmod(int(idx), grid)
                cx = (col + 0.5) * stride
                cy = (row + 0.5) * stride
                left, top, right, bottom = (float(v) * stride
                                            for v in bbox[idx])
                x1 = (cx - left) / scale
                y1 = (cy - top) / scale
                x2 = (cx + right) / scale
                y2 = (cy + bottom) / scale
                x1 = min(max(x1, 0.0), float(width))
                y1 = min(max(y1, 0.0), float(height))
                x2 = min(max(x2, 0.0), float(width))
                y2 = min(max(y2, 0.0), float(height))
                bw, bh = x2 - x1, y2 - y1
                # Drop fragments and non-face spans: real face boxes are
                # roughly portrait and non-trivial relative to the image.
                # The 1.3 aspect cap: frontal YuNet boxes are near-square;
                # much wider boxes on these jackets are merged text/panel
                # spans, not faces (the caller unions the surviving
                # fragments of one face back together).
                if bw < max(8.0, 0.03 * width) or bh < max(8.0, 0.05 * height) \
                        or bw > 1.3 * bh:
                    continue
                boxes.append((x1, y1, bw, bh))
                scores.append(float(score[idx]))
        if not boxes:
            return []
        boxes_arr = np.array(boxes, dtype=np.float64)
        scores_arr = np.array(scores, dtype=np.float64)
        keep = _nms(boxes_arr, scores_arr)
        found = [(float(boxes_arr[i][0]), float(boxes_arr[i][1]),
                  float(boxes_arr[i][2]), float(boxes_arr[i][3]),
                  float(scores_arr[i])) for i in keep]
        found.sort(key=lambda b: b[4], reverse=True)
        return found
    except Exception as exc:
        # Review S-11: inference failures used to be swallowed whole —
        # a spec-mismatched model would silently burn a full inference
        # per cover forever. Log the first one; the return contract
        # (None = no information) is unchanged.
        global _failure_logged
        if not _failure_logged:
            _failure_logged = True
            logger.warning("浣熊 人脸检测推理失败（%s），后续失败不再重复记录，"
                           "海报改走固定裁切", exc)
        return None
