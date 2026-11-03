import numpy as np
from scipy.optimize import linear_sum_assignment

from core.change_geometry import distance_m


def compare_targets(before, after, options):
    """类别、距离、米制尺寸、方向约束下的一对一匹配。"""
    radius = options.match_radius_m
    move = options.move_threshold_m

    if move <= 2 * options.registration_error_m:
        raise ValueError("移动阈值必须大于配准误差上界的两倍")

    if radius <= move:
        raise ValueError("匹配半径必须大于移动阈值")

    n, m = len(before), len(after)

    if n * m > 2_000_000:
        raise ValueError("目标过多，请缩小区域或增加空间索引")

    result = {
        key: []
        for key in (
            "added", "removed", "moved", "unchanged", "uncertain"
        )
    }

    def record(kind, a=None, b=None, **details):
        result[kind].append({
            "change_id": (
                f"CHANGE_{sum(map(len, result.values())) + 1:06d}"
            ),
            "changeType": kind,
            "before": a,
            "after": b,
            **details,
        })

    costs = np.full((n, m), 1e6)
    metrics = {}

    for i, a in enumerate(before):
        for j, b in enumerate(after):
            # 第一版采用严格类别匹配。
            if (
                a["targetClass"], a["targetName"]
            ) != (
                b["targetClass"], b["targetName"]
            ):
                continue

            distance = distance_m(
                a["center_Lon"], a["center_Lat"],
                b["center_Lon"], b["center_Lat"],
            )

            size = max(
                abs(a[key] - b[key])
                / max(a[key], b[key], 1e-6)
                for key in ("width_m", "length_m")
            )

            angle = abs(
                float(a["angle_deg"]) - float(b["angle_deg"])
            ) % 180
            angle = min(angle, 180 - angle)

            # 近似方形目标的长轴方向不稳定，不参与方向惩罚。
            aspect = min(
                item["length_m"] / max(item["width_m"], 1e-6)
                for item in (a, b)
            )
            if aspect < 1.2:
                angle = 0

            if (
                distance > radius
                or size > options.size_tolerance
                or angle > options.angle_tolerance_deg
            ):
                continue

            costs[i, j] = (
                0.5 * distance / radius
                + 0.3 * size / options.size_tolerance
                + 0.2 * angle / options.angle_tolerance_deg
            )
            metrics[i, j] = {
                "displacement_m": round(distance, 2),
                "size_difference": round(size, 4),
                "angle_difference_deg": round(angle, 2),
            }

    # 虚拟节点允许目标不匹配，不强制把两个目标关联起来。
    padded = np.full((n + m, n + m), 0.55)
    padded[:n, :m] = costs
    padded[n:, m:] = 0

    rows, cols = linear_sum_assignment(padded)
    used_before, used_after = set(), set()

    for i, j in zip(rows, cols):
        if i >= n or j >= m or costs[i, j] >= 1e6:
            continue

        alternatives = np.r_[
            np.delete(costs[i, :], j),
            np.delete(costs[:, j], i),
        ]

        # 存在接近的竞争候选时，保留不确定性。
        if (
            alternatives.size
            and alternatives.min() - costs[i, j]
            < options.ambiguity_margin
        ):
            continue

        used_before.add(i)
        used_after.add(j)

        metric = metrics[i, j]
        kind = (
            "moved"
            if metric["displacement_m"] > move
            else "unchanged"
        )

        record(
            kind,
            a=before[i],
            b=after[j],
            identity_status="candidate",
            **metric,
        )

    for i, target in enumerate(before):
        if i in used_before:
            continue

        candidates = [
            after[j]["detection_id"]
            for j in range(m)
            if costs[i, j] < 1e6
        ]
        record(
            "uncertain" if candidates else "removed",
            a=target,
            candidate_ids=candidates,
            reason=(
                "存在候选但对应关系不确定"
                if candidates
                else "前时相目标未找到可信后时相匹配"
            ),
        )

    for j, target in enumerate(after):
        if j in used_after:
            continue

        candidates = [
            before[i]["detection_id"]
            for i in range(n)
            if costs[i, j] < 1e6
        ]
        record(
            "uncertain" if candidates else "added",
            b=target,
            candidate_ids=candidates,
            reason=(
                "存在候选但对应关系不确定"
                if candidates
                else "后时相目标未找到可信前时相匹配"
            ),
        )

    return result