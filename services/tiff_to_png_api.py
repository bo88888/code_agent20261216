"""独立的 TIFF 转 PNG 路由；复用主程序的数据目录和下载函数。"""
import asyncio
import logging
import math
import re
import uuid
from pathlib import Path
from urllib.parse import urlparse

import requests
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from osgeo import gdal, osr
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


def create_tiff_to_png_router(data_root, download_http_file):
    """注入已有的 DATA_ROOT 与 download_http_file，避免循环导入 api_main。"""
    DATA_ROOT = Path(data_root).resolve()
    router = APIRouter()

    class TiffToPngRequest(BaseModel):
        image_url: str = Field(..., min_length=1, description="GeoTIFF 的 HTTP 地址或容器内绝对路径")


    def _convert_tiff_to_png(image_url: str, conversion_id: str) -> dict:
        """输出原尺寸 PNG 与 EPSG:4326 四角；不重投影、不改变原图。"""
        import shutil

        output_dir = DATA_ROOT / "tiff_to_png" / conversion_id
        output_dir.mkdir(parents=True, exist_ok=False)
        source = None
        png = None
        downloaded = False
        try:
            parsed = urlparse(image_url.strip())
            if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
                downloaded = True
                source_path = download_http_file(image_url.strip(), conversion_id, "tiff")
            elif not parsed.scheme and Path(image_url).is_absolute():
                source_path = str(Path(image_url))
                if not Path(source_path).is_file():
                    raise ValueError("TIFF 路径不存在或不是文件")
            else:
                raise ValueError("image_url 必须是 HTTP(S) 地址或容器内绝对路径")

            source = gdal.Open(source_path, gdal.GA_ReadOnly)
            if source is None or source.GetDriver().ShortName != "GTiff":
                raise ValueError("输入不是可读取的 GeoTIFF")
            if source.RasterXSize <= 0 or source.RasterYSize <= 0:
                raise ValueError("输入 TIFF 的图像尺寸无效")
            if source.RasterCount not in (1, 2, 3, 4):
                raise ValueError("目前仅支持 1、2、3 或 4 波段的 TIFF；多光谱图需先确定显示波段")
            if any(source.GetRasterBand(i).DataType not in (gdal.GDT_Byte, gdal.GDT_UInt16)
                   for i in range(1, source.RasterCount + 1)):
                raise ValueError("目前仅支持 Byte 或 UInt16 波段；其他类型需先确定显示拉伸方式")
            if any(source.GetRasterBand(i).DataType != source.GetRasterBand(1).DataType
                   for i in range(2, source.RasterCount + 1)):
                raise ValueError("输入 TIFF 各波段数据类型不一致")

            transform = source.GetGeoTransform(can_return_null=True)
            projection = source.GetProjection()
            if transform is None or not projection:
                raise ValueError("TIFF 缺少有效的仿射地理变换或坐标参考系，无法计算四角")

            source_srs, target_srs = osr.SpatialReference(), osr.SpatialReference()
            if source_srs.ImportFromWkt(projection) != 0 or target_srs.ImportFromEPSG(4326) != 0:
                raise ValueError("无法识别 TIFF 坐标参考系")
            source_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
            target_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
            converter = osr.CoordinateTransformation(source_srs, target_srs)
            if converter is None:
                raise ValueError("无法转换到 EPSG:4326")

            width, height = source.RasterXSize, source.RasterYSize
            corners = {}
            for name, x, y in (("leftTop", 0, 0), ("rightTop", width, 0),
                               ("rightBot", width, height), ("leftBot", 0, height)):
                map_x, map_y = gdal.ApplyGeoTransform(transform, x, y)
                lon, lat, *_ = converter.TransformPoint(float(map_x), float(map_y))
                if not (math.isfinite(lon) and math.isfinite(lat)
                        and -180 <= lon <= 180 and -90 <= lat <= 90):
                    raise ValueError("转换后的经纬度无效")
                corners[name + "Lng"] = round(lon, 8)
                corners[name + "Lat"] = round(lat, 8)

            # 现有 PNG 转 TIFF 仅接受 WGS84 北向矩形；投影影像即使四角相近，边界也可能弯曲。
            compatible = bool(source_srs.IsSame(target_srs) and transform[1] > 0
                              and transform[5] < 0 and transform[2] == 0 and transform[4] == 0
                              and corners["leftTopLng"] < corners["rightTopLng"]
                              and corners["leftBotLat"] < corners["leftTopLat"])

            png_path = output_dir / "image.png"
            png = gdal.Translate(str(png_path), source, format="PNG")
            if png is None:
                raise RuntimeError("GDAL 转换 PNG 失败")
            png.FlushCache()
            png = None
            source = None
            if not png_path.is_file() or png_path.stat().st_size == 0:
                raise RuntimeError("生成的 PNG 文件为空")

            return {
                "conversion_id": conversion_id,
                "input_format": "png",
                "crs": "EPSG:4326",
                "cornerConvention": "image_outer_boundary",
                **corners,
                "width": width,
                "height": height,
                "compatible_with_png_pipeline": compatible,
                "warning": None if compatible else (
                    "影像不是 EPSG:4326 北向矩形；四角是转换后的实际角点，"
                    "现有 PNG 识别接口不能直接还原其地理位置，请先重投影并校正。"
                ),
            }
        except Exception:
            png = None
            source = None
            shutil.rmtree(output_dir, ignore_errors=True)
            raise
        finally:
            if downloaded:
                shutil.rmtree(DATA_ROOT / "http_inputs" / conversion_id, ignore_errors=True)


    @router.post("/api/v1/image/tiff-to-png")
    async def tiff_to_png(req: TiffToPngRequest, request: Request):
        """转换 GeoTIFF 并返回 PNG 地址和影像外边界四角经纬度。"""
        conversion_id = uuid.uuid4().hex
        try:
            result = await asyncio.to_thread(_convert_tiff_to_png, req.image_url, conversion_id)
            result["image_url"] = str(request.url_for("get_tiff_to_png_file", conversion_id=conversion_id))
            return result
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except requests.RequestException as exc:
            raise HTTPException(status_code=502, detail=f"下载 TIFF 失败：{exc}") from exc
        except Exception as exc:
            logger.exception("TIFF 转 PNG 失败")
            raise HTTPException(status_code=500, detail=f"TIFF 转 PNG 失败：{exc}") from exc


    @router.get("/api/v1/image/tiff-to-png/files/{conversion_id}", name="get_tiff_to_png_file")
    async def get_tiff_to_png_file(conversion_id: str):
        if not re.fullmatch(r"[0-9a-f]{32}", conversion_id):
            raise HTTPException(status_code=404, detail="PNG 文件不存在")
        png_path = DATA_ROOT / "tiff_to_png" / conversion_id / "image.png"
        if not png_path.is_file():
            raise HTTPException(status_code=404, detail="PNG 文件不存在")
        return FileResponse(str(png_path), media_type="image/png")

    return router
