"""Lightweight validation of existing detection annotation geometry."""

import math
from collections import Counter


# Optical/SAR detectors return dimensions in pixels and center in [0, 1].
# Do not assume class-specific dimensions or discard missing slice metadata.
def validate_detection_geometry(detections):
    kept = []
    reasons = Counter()
    checked = 0
    skipped = 0

    for det in detections:
        if not isinstance(det, dict):
            reasons["标注格式无效"] += 1
            continue

        fields = {
            key: det[key]
            for key in ("width", "length", "center_x", "center_y")
            if key in det and det[key] is not None and det[key] != ""
        }
        if not fields:
            skipped += 1
            kept.append(det)
            continue

        checked += 1
        error = None
        for key, raw in fields.items():
            try:
                if isinstance(raw, bool):
                    raise ValueError("boolean")
                value = float(raw)
            except (ValueError, TypeError, OverflowError):
                error = "几何属性不是有效数值"
                break
            if not math.isfinite(value):
                error = "几何属性不是有限数值"
                break
            if key in ("width", "length") and value <= 0:
                error = "检测框尺寸无效"
                break
            if key in ("center_x", "center_y") and not 0 <= value <= 1:
                error = "检测框中心超出图像范围"
                break

        if error:
            reasons[error] += 1
        else:
            kept.append(det)

    stats = {
        "input_count": len(detections),
        "checked_count": checked,
        "skipped_count": skipped,
        "rejected_count": len(detections) - len(kept),
        "retained_count": len(kept),
        "rejection_reasons": dict(reasons),
    }
    return kept, stats
