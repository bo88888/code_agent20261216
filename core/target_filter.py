CLASS_NAMES = {
    "ship": {
        "aircraft_carrier": "航空母舰",
        "destroyer": "驱逐舰",
        "cruiser": "巡洋舰",
        "amphibious": "登陆舰",
        "depot_ship": "补给舰",
        "HJship": "海警船",
        "BHship": "濒海战斗舰",
        "minchuan": "民船",
        "other_junchuan": "其他",
        "huweijian": "护卫舰",
    },
    "plane": {
        "hongzhaji": "轰炸机",
        "yunshuji": "运输机",
        "Helicopter": "直升机",
        "UAV": "无人机",
        "airline": "民航客机",
        "fighter": "战斗机",
        "jiayouji": "加油机",
        "other": "其他",
        "yujingji": "预警机",
    },
    "vehicle": {},
}


def subtype_code(group, label):
    """把中文名称或模型类别代码转换为统一代码。"""
    value = str(label or "").strip().casefold()

    for code, name in CLASS_NAMES.get(group, {}).items():
        if value in {code.casefold(), name.casefold()}:
            return code

    return None


def normalize_filters(filters):
    """校验细分类，兼容中文名称；None表示继承上一轮。"""
    if filters is None:
        return None
    normalized = {}
    for group, labels in filters.items():
        if group not in CLASS_NAMES:
            raise ValueError(f"未知检测大类：{group}")

        codes = []

        for label in labels:
            code = subtype_code(group, label)

            if code is None:
                raise ValueError(f"{group}不支持细分类：{label}")

            if code not in codes:
                codes.append(code)

        normalized[group] = codes

    return normalized


def filter_targets(targets, requirement):
    """筛选目标，完整保留被选中目标的所有字段。"""
    filters = normalize_filters(
        requirement.get("target_filters")
    ) or {}

    # 没有细分类限制时，直接返回原结果。
    if not any(filters.values()):
        return targets

    groups = requirement["target_classes"]
    result = []

    for target in targets:
        group = target.get("targetClass")

        if group not in CLASS_NAMES:
            source = ",".join(
                str(target.get(key) or "")
                for key in (
                    "currentSource",
                    "source",
                    "fusionSource",
                )
            )
            candidates = [
                name
                for name in CLASS_NAMES
                if f"_{name}_service" in source
            ]

            if len(candidates) == 1:
                group = candidates[0]
            elif len(groups) == 1:
                group = groups[0]
            else:
                raise ValueError(
                    "混合大类结果缺少明确targetClass或检测来源，"
                    "无法可靠筛选"
                )

        if group not in groups:
            continue

        allowed = filters.get(group, [])

        # 该大类没有细分类限制，全部保留。
        if not allowed:
            result.append(target)
            continue

        label = (
            target.get("targetSubtype")
            or target.get("targetName")
        )
        code = subtype_code(group, label)

        if code is None:
            raise ValueError(f"无法识别检测类别：{group}/{label}")

        if code in allowed:
            result.append(target)

    return result