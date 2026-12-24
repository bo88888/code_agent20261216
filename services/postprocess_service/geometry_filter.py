"""轻量几何标注校验，不执行影像几何精矫正。"""

import math


def check_geometry(det):
    """返回 (状态, 原因)，缺少几何字段的标注不剔除。"""
    if not isinstance(det, dict):
        return "rejected", "标注格式无效"

    checked = False
    for key in ("width", "length", "center_x", "center_y"):
        raw = det.get(key)
        if raw is None or raw == "":
            continue
        checked = True
        try:
            if isinstance(raw, bool):
                raise ValueError("boolean")
            value = float(raw)
        except (ValueError, TypeError, OverflowError):
            return "rejected", f"{key} 不是有效数值"

        if not math.isfinite(value):
            return "rejected", f"{key} 不是有限数值"
        if key in ("width", "length") and value <= 0:
            return "rejected", f"{key} 检测框尺寸无效"
        if key in ("center_x", "center_y") and not 0 <= value <= 1:
            return "rejected", f"{key} 中心超出图像范围"

    if not checked:
        return "skipped", "缺少几何字段"
    return "valid", ""
