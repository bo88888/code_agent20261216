import math
from contextlib import ExitStack
from pathlib import Path
import numpy as np
import rasterio
import os
from rasterio.vrt import WarpedVRT
from rasterio.warp import (
    Resampling,
    calculate_default_transform,
    transform,
    transform_bounds,
)
from rasterio.windows import Window, from_bounds



def distance_m(lon1, lat1, lon2, lat2):
    """球面距离，单位米，用于本版局部区域的目标比较。"""
    lon1, lat1, lon2, lat2 = map(
        math.radians, (lon1, lat1, lon2, lat2)
    )
    value = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1)
        * math.cos(lat2)
        * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 6371008.8 * 2 * math.asin(
        math.sqrt(min(1, max(0, value)))
    )


def crop_common_area(before_path, after_path, output_dir):
    """把已校正影像放到同一网格，保留共同有效区域。"""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    with ExitStack() as stack:
        sources = [
            stack.enter_context(rasterio.open(path))
            for path in (before_path, after_path)
        ]
        if any(source.crs is None for source in sources):
            raise ValueError("校正影像缺少CRS，不能计算共同区域")

        reference = sources[0]

        # 生成统一的北向上网格，避免用像素下标直接比较不同影像。
        grid, width, height = calculate_default_transform(
            reference.crs,
            reference.crs,
            reference.width,
            reference.height,
            *reference.bounds,
        )

        bounds = [
            transform_bounds(
                source.crs,
                reference.crs,
                *source.bounds,
                densify_pts=21,
            )
            for source in sources
        ]
        left = max(item[0] for item in bounds)
        bottom = max(item[1] for item in bounds)
        right = min(item[2] for item in bounds)
        top = min(item[3] for item in bounds)

        if left >= right or bottom >= top:
            raise ValueError("两张校正影像没有空间重叠区域")

        raw = from_bounds(left, bottom, right, top, grid)

        col0 = max(0, math.ceil(raw.col_off))
        row0 = max(0, math.ceil(raw.row_off))
        col1 = min(width, math.floor(raw.col_off + raw.width))
        row1 = min(height, math.floor(raw.row_off + raw.height))

        if col1 <= col0 or row1 <= row0:
            raise ValueError("重叠区域不足一个有效像元")

        window = Window(
            col0, row0, col1 - col0, row1 - row0
        )
        crop_width = int(window.width)
        crop_height = int(window.height)
        pixel_count = crop_width * crop_height
        max_pixels = int(
            os.getenv("CHANGE_MAX_OVERLAP_PIXELS", "40000000")
        )

        print(
            f"[变化检测共同区域] "
            f"尺寸={crop_width}×{crop_height}，"
            f"像元数={pixel_count:,}，"
            f"限制={max_pixels:,}",
            flush=True,
        )

        # 0表示不限制；正数表示最大允许像元数。
        if max_pixels > 0 and pixel_count > max_pixels:
            raise ValueError(
                f"共同区域{pixel_count:,}像元，"
                f"超过配置上限{max_pixels:,}"
            )


        crop_transform = rasterio.windows.transform(window, grid)

        views = [
            stack.enter_context(
                WarpedVRT(
                    source,
                    crs=reference.crs,
                    transform=grid,
                    width=width,
                    height=height,
                    resampling=Resampling.bilinear,
                )
            )
            for source in sources
        ]

        outputs = []
        for name, source in zip(("before", "after"), sources):
            path = output_dir / f"{name}_overlap.tif"
            destination = stack.enter_context(
                rasterio.open(
                    path,
                    "w",
                    driver="GTiff",
                    width=crop_width,
                    height=crop_height,
                    count=source.count,
                    dtype=source.dtypes[0],
                    crs=reference.crs,
                    transform=crop_transform,
                    compress="deflate",
                )
            )
            outputs.append((str(path), destination))

        valid_pixels = 0

        # 分块读取，避免把两张多波段影像同时全部读进内存。
        for row in range(0, crop_height, 512):
            for col in range(0, crop_width, 512):
                local = Window(
                    col,
                    row,
                    min(512, crop_width - col),
                    min(512, crop_height - row),
                )
                source_window = Window(
                    col0 + col,
                    row0 + row,
                    local.width,
                    local.height,
                )

                valid = np.logical_and.reduce([
                    np.all(
                        view.read_masks(window=source_window) > 0,
                        axis=0,
                    )
                    for view in views
                ])
                valid_pixels += int(valid.sum())

                for view, (_, destination) in zip(views, outputs):
                    data = view.read(window=source_window)
                    data[:, ~valid] = 0
                    destination.write(data, window=local)
                    destination.write_mask(
                        valid.astype("uint8") * 255,
                        window=local,
                    )

        if valid_pixels == 0:
            raise ValueError("影像范围相交，但没有共同有效像元")

        return {
            "before_path": outputs[0][0],
            "after_path": outputs[1][0],
            "crs": reference.crs.to_string(),
            "width": crop_width,
            "height": crop_height,
            "valid_pixels": valid_pixels,
            "transform": list(crop_transform)[:6],
        }


def normalize_targets(path, targets, image_id, phase, target_class):
    """保留检测信息，使用GeoTIFF变换重算经纬度和米制尺寸。"""
    accepted, excluded = [], []

    with rasterio.open(path) as source:
        mask = source.dataset_mask()

        for index, raw in enumerate(targets, start=1):
            target = {
                key: value
                for key, value in raw.items()
                if not key.startswith(("fusion", "prior"))
                and key not in {"auxInterpretationInfo", "flag"}
            }
            target.update({
                "detection_id": f"{phase}_{target_class}_{index:06d}",
                "imageID": [image_id],
                "targetClass": target_class,
                "coordinateSpace": "overlap_image",
            })

            corners = []
            for name in ("leftTop", "rightTop", "rightBot", "leftBot"):
                x = float(target[f"{name}X"]) * source.width
                y = float(target[f"{name}Y"]) * source.height
                if not math.isfinite(x) or not math.isfinite(y):
                    raise ValueError("检测框坐标包含非有限值")
                corners.append((x, y))

            x0 = math.floor(min(x for x, _ in corners))
            y0 = math.floor(min(y for _, y in corners))
            x1 = math.ceil(max(x for x, _ in corners))
            y1 = math.ceil(max(y for _, y in corners))

            # 边界或无效区域内的不完整目标不直接判定新增/消失。
            if (
                x0 < 0 or y0 < 0
                or x1 > source.width or y1 > source.height
                or x1 <= x0 or y1 <= y0
                or not np.all(mask[y0:y1, x0:x1] > 0)
            ):
                target["exclude_reason"] = "检测框跨出共同有效区域"
                excluded.append(target)
                continue

            center = (
                float(target["center_x"]) * source.width,
                float(target["center_y"]) * source.height,
            )
            points = [*corners, center]
            projected = [source.transform * point for point in points]
            lons, lats = transform(
                source.crs,
                "EPSG:4326",
                [point[0] for point in projected],
                [point[1] for point in projected],
            )

            if not all(
                math.isfinite(lon) and math.isfinite(lat)
                and -180 <= lon <= 180 and -90 <= lat <= 90
                for lon, lat in zip(lons, lats)
            ):
                raise ValueError("检测结果转换后的经纬度无效")

            for i, name in enumerate(
                ("leftTop", "rightTop", "rightBot", "leftBot")
            ):
                target[f"{name}Lon"] = round(lons[i], 8)
                target[f"{name}Lat"] = round(lats[i], 8)

            target["center_Lon"] = round(lons[4], 8)
            target["center_Lat"] = round(lats[4], 8)

            edge1 = distance_m(lons[0], lats[0], lons[1], lats[1])
            edge2 = distance_m(lons[0], lats[0], lons[3], lats[3])
            target["width_m"] = round(min(edge1, edge2), 3)
            target["length_m"] = round(max(edge1, edge2), 3)

            # 兼容现有后端的字段拼写。
            target["rightTopYLat"] = target["rightTopLat"]
            target["rightBotXLon"] = target["rightBotLon"]
            target["rightBotYLat"] = target["rightBotLat"]

            accepted.append(target)

    return accepted, excluded