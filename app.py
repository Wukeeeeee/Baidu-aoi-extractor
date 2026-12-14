"""
百度地图 AOI 建筑轮廓 & POI 提取工具 - Web 后端服务
纯 Python 驱动 (FastAPI + Uvicorn + Leaflet)
"""

import os
import sys
import io
import time
import json
import threading
import webbrowser
import datetime
from typing import Optional, List, Dict, Any

import uvicorn
from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import pandas as pd

from core.crawler import (
    search_place_candidates,
    extract_single_aoi,
    extract_community_aoi,
    _PROFILE_DIR,
)
from core.exporter import (
    sanitize_filename,
    export_aoi_geojson,
    export_aoi_shp,
    export_aoi_csv,
    export_main_poi_csv,
    export_pois_csv,
    export_pois_shp,
    export_summary_excel,
    export_rings_geojson,
)

app = FastAPI(title="Baidu AOI Extractor")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# 默认导出目录
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_OUTPUT_DIR = os.path.join(_BASE_DIR, "output")
os.makedirs(_OUTPUT_DIR, exist_ok=True)


class SearchRequest(BaseModel):
    query: str
    use_cache: bool = True
    use_profile: bool = False


class ExtractSingleRequest(BaseModel):
    name: str
    uid: Optional[str] = None
    headless: bool = True
    use_cache: bool = True
    use_profile: bool = False


class ExtractCommunityRequest(BaseModel):
    name: str
    uid: Optional[str] = None
    headless: bool = True
    delay_s: float = 2.5
    use_cache: bool = True
    use_profile: bool = False


class ExportItemRequest(BaseModel):
    task: Dict[str, Any]
    type: str  # 'aoi', 'pois', 'main_poi', 'community'


class ExportSummaryRequest(BaseModel):
    tasks: List[Dict[str, Any]]


@app.get("/", response_class=HTMLResponse)
async def index():
    html_path = os.path.join(_BASE_DIR, "web", "index.html")
    if os.path.exists(html_path):
        with open(html_path, "r", encoding="utf-8") as f:
            return f.read()
    return "<h1>Web UI not found.</h1>"


@app.get("/api/health")
def api_health():
    import importlib.util

    output_writable = False
    try:
        os.makedirs(_OUTPUT_DIR, exist_ok=True)
        probe = os.path.join(_OUTPUT_DIR, ".healthcheck_tmp")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(probe)
        output_writable = True
    except Exception:
        output_writable = False

    return {
        "status": "ok",
        "version": "2.3",
        "output_dir": os.path.abspath(_OUTPUT_DIR),
        "output_writable": output_writable,
        "playwright_ready": bool(importlib.util.find_spec("playwright")),
        "profile_dir": os.path.abspath(_PROFILE_DIR),
        "profile_exists": os.path.isdir(_PROFILE_DIR),
    }


@app.post("/api/search")
def api_search(req: SearchRequest):
    try:
        profile_dir = _PROFILE_DIR if req.use_profile else None
        candidates = search_place_candidates(
            req.query, headless=True, use_cache=req.use_cache, user_data_dir=profile_dir
        )
        return {"success": True, "candidates": candidates}
    except Exception as e:
        return {"success": False, "candidates": [], "error": str(e)}


@app.post("/api/extract-single")
def api_extract_single(req: ExtractSingleRequest):
    try:
        profile_dir = _PROFILE_DIR if req.use_profile else None
        result = extract_single_aoi(
            place_name=req.name,
            uid=req.uid,
            headless=req.headless,
            use_cache=req.use_cache,
            user_data_dir=profile_dir,
        )
        return result
    except Exception as e:
        return {"success": False, "name": req.name, "error": str(e)}


@app.post("/api/extract-community")
def api_extract_community(req: ExtractCommunityRequest):
    try:
        profile_dir = _PROFILE_DIR if req.use_profile else None
        result = extract_community_aoi(
            place_name=req.name,
            uid=req.uid,
            headless=req.headless,
            delay_s=req.delay_s,
            use_cache=req.use_cache,
            user_data_dir=profile_dir,
        )
        return result
    except Exception as e:
        return {"success": False, "name": req.name, "error": str(e)}


@app.post("/api/import-excel")
async def api_import_excel(file: UploadFile = File(...)):
    try:
        contents = await file.read()
        filename = file.filename.lower()
        if filename.endswith(".csv"):
            try:
                df = pd.read_csv(io.BytesIO(contents), encoding="utf-8")
            except UnicodeDecodeError:
                df = pd.read_csv(io.BytesIO(contents), encoding="gbk")
        else:
            df = pd.read_excel(io.BytesIO(contents))

        # 智能匹配列名
        name_col = None
        uid_col = None
        addr_col = None

        for col in df.columns:
            c_lower = str(col).strip().lower()
            if not name_col and any(k in c_lower for k in ["名称", "地点", "name", "poi", "title", "建筑"]):
                name_col = col
            elif not uid_col and any(k in c_lower for k in ["uid", "id", "code"]):
                uid_col = col
            elif not addr_col and any(k in c_lower for k in ["地址", "address", "addr"]):
                addr_col = col

        if not name_col:
            name_col = df.columns[0]

        rows = []
        for _, row in df.iterrows():
            val = str(row[name_col]).strip() if pd.notna(row[name_col]) else ""
            if val and val != "nan":
                uid_val = str(row[uid_col]).strip() if uid_col and pd.notna(row[uid_col]) else ""
                addr_val = str(row[addr_col]).strip() if addr_col and pd.notna(row[addr_col]) else ""
                rows.append({
                    "name": val,
                    "uid": uid_val if uid_val != "nan" else "",
                    "address": addr_val if addr_val != "nan" else "",
                    "selected": True
                })

        return {"success": True, "rows": rows}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.post("/api/export-item")
def api_export_item(req: ExportItemRequest):
    task = req.task
    exp_type = req.type
    place_name = task.get("name", "未命名地点")
    safe_name = sanitize_filename(place_name, fallback="未命名地点")

    base_out = os.path.abspath(_OUTPUT_DIR)
    target_dir = os.path.abspath(os.path.join(base_out, safe_name))
    if os.path.commonpath([base_out, target_dir]) != base_out or target_dir == base_out:
        return {"success": False, "error": "非法导出路径"}
    os.makedirs(target_dir, exist_ok=True)

    try:
        if exp_type == "aoi":
            pts = task.get("wgs84_points", [])
            if not pts:
                return {"success": False, "error": "该记录无 AOI 多边形数据"}
            g_ok = export_aoi_geojson(pts, safe_name, os.path.join(target_dir, f"{safe_name}_AOI范围.geojson"))
            c_ok = export_aoi_csv(pts, os.path.join(target_dir, f"{safe_name}_AOI范围.csv"))
            s_ok = export_aoi_shp(pts, safe_name, os.path.join(target_dir, f"{safe_name}_AOI范围.shp"))
            if not (g_ok and c_ok and s_ok):
                return {"success": False, "error": "AOI 文件写入未全部成功"}

        elif exp_type == "pois":
            pois = task.get("pois", [])
            if not pois:
                return {"success": False, "error": "该记录无周边 POI 数据"}
            c_ok = export_pois_csv(pois, os.path.join(target_dir, f"{safe_name}_POI点.csv"))
            s_ok = export_pois_shp(pois, os.path.join(target_dir, f"{safe_name}_POI点.shp"))
            if not (c_ok and s_ok):
                return {"success": False, "error": "周边 POI 文件写入失败"}

        elif exp_type == "main_poi":
            main_p = task.get("main_poi")
            if not main_p or main_p.get("longitude") is None or main_p.get("latitude") is None:
                return {"success": False, "error": "该记录无核心 POI 点位坐标"}
            m_ok = export_main_poi_csv(
                name=main_p.get("name", safe_name),
                lon=float(main_p["longitude"]),
                lat=float(main_p["latitude"]),
                output_path=os.path.join(target_dir, f"{safe_name}_该点POI.csv")
            )
            if not m_ok:
                return {"success": False, "error": "核心 POI CSV 写入失败"}
        elif exp_type == "community":
            boundary = task.get("boundary") or []
            buildings = task.get("buildings") or []
            if not boundary and not buildings:
                return {"success": False, "error": "该记录无小区边界或建筑轮廓数据"}
            provenance = {
                "source": "baidu_map_web_detail.guoke_geo_bud",
                "tool": "baidu-aoi-extractor-web",
                "collected_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "uid": task.get("uid", ""),
                "aoi_uid": task.get("aoi_uid", ""),
            }
            wrote_any = False
            if boundary:
                b_ok = export_rings_geojson(
                    boundary,
                    place_name,
                    os.path.join(target_dir, f"{safe_name}_小区边界.geojson"),
                    ftype="Community_Boundary",
                    provenance=provenance,
                )
                if not b_ok:
                    return {"success": False, "error": "小区边界 GeoJSON 写入失败"}
                wrote_any = True
            if buildings:
                bld_ok = export_rings_geojson(
                    buildings,
                    place_name,
                    os.path.join(target_dir, f"{safe_name}_建筑轮廓.geojson"),
                    ftype="Building_Footprint",
                    provenance=provenance,
                )
                if not bld_ok:
                    return {"success": False, "error": "建筑轮廓 GeoJSON 写入失败"}
                wrote_any = True
            if not wrote_any:
                return {"success": False, "error": "未能写入任何小区矢量文件"}
        else:
            return {"success": False, "error": f"不支持的导出类型: {exp_type}"}

        return {"success": True, "output_path": target_dir}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.post("/api/export-summary")
def api_export_summary(req: ExportSummaryRequest):
    tasks = req.tasks
    records = []
    for t in tasks:
        records.append({
            "地点名称": t.get("name", ""),
            "提取模式": "小区模式" if t.get("mode") == "community" else "AOI模式",
            "UID": t.get("uid", ""),
            "地址": t.get("address", ""),
            "提取状态": t.get("status", ""),
            "AOI顶点数": t.get("points_count", 0),
            "建筑轮廓数": t.get("buildings_count", 0),
            "周边POI数": t.get("pois_count", 0),
            "经度(WGS84)": t.get("main_poi", {}).get("longitude", "") if t.get("main_poi") else "",
            "纬度(WGS84)": t.get("main_poi", {}).get("latitude", "") if t.get("main_poi") else "",
            "错误信息": t.get("error", "")
        })

    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    out_file = os.path.join(_OUTPUT_DIR, f"AOI导出汇总_{ts}.xlsx")
    ok = export_summary_excel(records, out_file)
    if ok:
        actual_file = out_file if os.path.exists(out_file) else out_file.replace(".xlsx", ".csv")
        return {"success": True, "output_path": actual_file}
    return {"success": False, "error": "汇总表生成失败"}


@app.post("/api/open-output-dir")
def api_open_output_dir():
    try:
        if sys.platform == "win32":
            os.startfile(_OUTPUT_DIR)
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}


def open_browser(url: str):
    time.sleep(1.2)
    try:
        webbrowser.open(url)
    except Exception:
        pass


def find_available_port(start_port: int = 8765, max_attempts: int = 20) -> int:
    """自动探测可用端口，若被占用则递增回退"""
    import socket
    for p in range(start_port, start_port + max_attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    return start_port


if __name__ == "__main__":
    port = find_available_port(8765)
    print("\n" + "=" * 60)
    print("  百度地图 AOI 建筑轮廓 & POI 提取工具 (Python Web 版)")
    print(f"  服务已启动: http://127.0.0.1:{port}")
    print("  正在自动打开浏览器...")
    print("=" * 60 + "\n")

    threading.Thread(target=open_browser, args=(f"http://127.0.0.1:{port}",), daemon=True).start()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")
