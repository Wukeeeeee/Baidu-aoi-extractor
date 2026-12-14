"""
百度地图建筑轮廓 & POI 提取工具 (CLI 命令行版)

从百度地图提取建筑轮廓多边形，转换到 WGS84 坐标系，
导出 CSV + GeoJSON + Shapefile 供 GIS 软件使用。

用法:
  python aoi_extractor.py "广州塔"
  python aoi_extractor.py "广州塔" --show
  python aoi_extractor.py "广州塔" --out ./output
"""

import os
import sys
import time
import argparse

# 确保控制台中文输出正常
if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from core.crawler import extract_single_aoi, _PROFILE_DIR
from core.exporter import (
    sanitize_filename,
    export_aoi_geojson,
    export_aoi_shp,
    export_aoi_csv,
    export_pois_csv,
    export_pois_shp,
    export_main_poi_csv,
)


def main():
    parser = argparse.ArgumentParser(description="百度地图 AOI 建筑轮廓 & POI 提取工具")
    parser.add_argument("place", nargs="?", help="地点名称 (例如: 广州塔)")
    parser.add_argument("--uid", help="指定百度地图 UID (可选)")
    parser.add_argument("--out", default="output", help="导出目录 (默认: ./output)")
    parser.add_argument("--show", action="store_true", help="显示浏览器窗口")
    parser.add_argument("--debug", action="store_true", help="输出调试日志")
    parser.add_argument("--community", action="store_true",
                        help="住宅小区模式：提取 guoke_geo_bud 建筑轮廓并合并为小区边界（GeoJSON）")
    parser.add_argument("--delay", type=float, default=2.5,
                        help="社区模式请求间隔秒数（防风控，默认 2.5s）")
    parser.add_argument("--no-cache", action="store_true", help="忽略本地缓存，强制实时请求")
    parser.add_argument("--profile", action="store_true",
                        help="启用持久化浏览器配置目录(.browser_profile)，可配合 --show 保留登录态以降低详情接口风控")
    parser.add_argument("--profile-dir", default=None,
                        help="自定义浏览器持久化配置目录（默认 .browser_profile）")
    args = parser.parse_args()

    place = args.place
    if not place:
        place = input("请输入地点名称: ").strip()

    if not place:
        print("错误: 地点名称不能为空")
        sys.exit(1)

    safe_name = sanitize_filename(place)
    out_dir = os.path.join(args.out, safe_name)
    profile_dir = args.profile_dir or (_PROFILE_DIR if args.profile else None)

    if args.community:
        from core.crawler import extract_community_aoi
        from core.exporter import export_rings_geojson

        print(f"\n==================================================")
        print(f"  小区边界模式: {place}")
        print(f"==================================================")
        res = extract_community_aoi(
            place_name=place,
            uid=args.uid,
            headless=not args.show,
            delay_s=args.delay,
            logger=print,
            use_cache=not args.no_cache,
            user_data_dir=profile_dir,
        )
        if not res.get("success"):
            print(f"\n[FAIL] 提取失败: {res.get('error', '未知错误')}")
            sys.exit(1)

        if res.get("warning"):
            print(f"[WARN] {res['warning']}")

        os.makedirs(out_dir, exist_ok=True)
        provenance = {
            "source": "baidu_map_web_detail.guoke_geo_bud",
            "tool": "baidu-aoi-extractor --community",
            "collected_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "uid": res.get("uid", ""),
            "aoi_uid": res.get("aoi_uid", ""),
        }
        boundary_path = os.path.join(out_dir, f"{safe_name}_小区边界.geojson")
        buildings_path = os.path.join(out_dir, f"{safe_name}_建筑轮廓.geojson")
        if not export_rings_geojson(res["boundary"], place, boundary_path,
                                    ftype="Community_Boundary", provenance=provenance):
            print("[WARN] 小区边界 GeoJSON 导出失败")
        if not export_rings_geojson(res["buildings"], place, buildings_path,
                                    ftype="Building_Footprint", provenance=provenance):
            print("[WARN] 建筑轮廓 GeoJSON 导出失败")

        print(f"\n==================================================")
        print(f"  [DONE] 小区边界提取完成!")
        print(f"  建筑数: {res.get('buildings_count')}")
        print(f"  边界环数: {len(res.get('boundary', []))}")
        print(f"  输出: {os.path.abspath(out_dir)}")
        print(f"==================================================")
        return

    print(f"\n==================================================")
    print(f"  正在提取: {place}")
    print(f"==================================================")

    res = extract_single_aoi(
        place_name=place,
        uid=args.uid,
        headless=not args.show,
        debug=args.debug,
        logger=print,
        use_cache=not args.no_cache,
        user_data_dir=profile_dir,
    )

    if not res.get("success"):
        print(f"\n[FAIL] 提取失败: {res.get('error', '未知错误')}")
        sys.exit(1)

    os.makedirs(out_dir, exist_ok=True)

    pts = res["wgs84_points"]
    pois = res.get("pois", [])
    main_poi = res.get("main_poi")

    # 导出文件
    geojson_path = os.path.join(out_dir, f"{safe_name}_AOI范围.geojson")
    shp_path = os.path.join(out_dir, f"{safe_name}_AOI范围.shp")
    csv_path = os.path.join(out_dir, f"{safe_name}_AOI范围.csv")

    if not export_aoi_geojson(pts, safe_name, geojson_path):
        print("[WARN] GeoJSON 导出失败")
    if not export_aoi_shp(pts, safe_name, shp_path):
        print("[WARN] Shapefile 导出失败")
    if not export_aoi_csv(pts, csv_path):
        print("[WARN] CSV 导出失败")

    if pois:
        poi_csv = os.path.join(out_dir, f"{safe_name}_POI点.csv")
        poi_shp = os.path.join(out_dir, f"{safe_name}_POI点.shp")
        export_pois_csv(pois, poi_csv)
        export_pois_shp(pois, poi_shp)

    if main_poi and main_poi.get("longitude") is not None:
        main_csv = os.path.join(out_dir, f"{safe_name}_该点POI.csv")
        export_main_poi_csv(safe_name, main_poi["longitude"], main_poi["latitude"], main_csv)

    print(f"\n==================================================")
    print(f"  [DONE] 提取完成!")
    print(f"  AOI 顶点数: {len(pts)}")
    print(f"  周边 POI 数: {len(pois)}")
    print(f"  输出目录: {os.path.abspath(out_dir)}")
    print(f"==================================================")


if __name__ == "__main__":
    main()
