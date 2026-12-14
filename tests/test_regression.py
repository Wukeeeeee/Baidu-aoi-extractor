import builtins
import json
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ---------------------------------------------------------------------------
# 1. core/converter.py regressions
# ---------------------------------------------------------------------------


def test_smart_convert_coords_all_scales_guangzhou_tower():
    from core.converter import smart_convert_coords

    samples = [
        ("bd09", 113.3309, 23.1125),
        ("bd09mc", 12616094.86, 2628651.09),
        ("bd09mc_x100", 1261609486.0, 262865109.0),
        ("bd09_x100", 11333.09, 2311.25),
        ("bd09mc_div100", 126160.95, 26286.51),
    ]
    for label, x, y in samples:
        lon, lat = smart_convert_coords(x, y)
        assert 113.30 <= lon <= 113.35, f"{label}: unexpected lon={lon}"
        assert 23.09 <= lat <= 23.13, f"{label}: unexpected lat={lat}"


def test_parse_geo_multi_ring_does_not_concatenate():
    from core.converter import parse_geo_to_points, parse_geo_to_rings, is_polygon_geo

    geo_two_rings = (
        "4|12615700,2630000;12616100,2630100|"
        "1-12615700,2630000,12615800,2630000,12615800,2630100;"
        "2-12616000,2630000,12616100,2630000,12616100,2630100;"
    )
    rings = parse_geo_to_rings(geo_two_rings)
    assert len(rings) == 2
    assert len(rings[0]) == 3
    assert len(rings[1]) == 3

    pts = parse_geo_to_points(geo_two_rings)
    assert len(pts) == 3

    point_only = "1|12616094.86,2628651.09;12616094.86,2628651.09|12616094.86,2628651.09;"
    assert is_polygon_geo(point_only) is False
    assert is_polygon_geo(geo_two_rings) is True


def test_parse_wkt_multipolygon_preserves_first_vertex():
    from core.converter import parse_wkt_polygon

    wkt = "MULTIPOLYGON (((12966000 4836000, 12966100 4836000, 12966100 4836100, 12966000 4836000)))"
    pts = parse_wkt_polygon(wkt)
    assert len(pts) >= 4
    assert pts[0] == (12966000.0, 4836000.0)


def test_merge_building_polygons_shapely_fallback_returns_list_of_rings(monkeypatch):
    from core import converter

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name.startswith("shapely"):
            raise ImportError("simulated missing shapely")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    rings = [[(116.4, 39.9), (116.41, 39.9), (116.41, 39.91), (116.4, 39.9)]]
    merged = converter.merge_building_polygons(rings)
    assert isinstance(merged, list)
    assert len(merged) == 1
    assert isinstance(merged[0], list)
    assert isinstance(merged[0][0], tuple)


# ---------------------------------------------------------------------------
# 2. core/crawler.py regressions
# ---------------------------------------------------------------------------


def test_extract_geo_from_detail_json_prefers_polygon_over_point():
    from core.crawler import extract_geo_from_detail_json

    payload = {
        "content": [
            {
                "name": "测试公园",
                "geo": "1|12616094.86,2628651.09;12616094.86,2628651.09|1-12616094.86,2628651.09;",
                "ext": {
                    "detail_info": {
                        "guoke_geo": {
                            "geo": "4|12615900,2628550;12616300,2628750|1-12616000,2628600,12616100,2628600,12616100,2628700,12616000,2628600;"
                        }
                    }
                },
            }
        ]
    }
    geo = extract_geo_from_detail_json(payload)
    assert geo is not None
    assert geo.startswith("4|")


def test_url_matchers_do_not_match_subwayscity_or_ssn():
    from core.crawler import _is_search_url, _is_detail_url

    assert _is_search_url("https://map.baidu.com/?newmap=1&qt=s&wd=gz") is True
    assert _is_search_url("https://map.baidu.com/?qt=subwayscity&t=123") is False
    assert _is_search_url("https://map.baidu.com/?qt=ssn&t=123") is False
    assert _is_detail_url("https://map.baidu.com/?uid=abc&qt=detailConInfo&compat=1") is True


def test_deduplicate_candidates_keeps_same_name_different_uid_or_city():
    from core.crawler import _deduplicate_candidates

    raw = [
        {"name": "万达广场", "uid": "uid_bj", "address": "北京市朝阳区", "tag": "", "longitude": 116.47, "latitude": 39.91},
        {"name": "万达广场", "uid": "uid_sh", "address": "上海市五角场", "tag": "", "longitude": 121.51, "latitude": 31.30},
        {"name": "万达广场", "uid": "", "address": "广州市白云区", "tag": "联想地点", "longitude": None, "latitude": None},
        {"name": "万达广场", "uid": "uid_bj", "address": "北京市朝阳区", "tag": "", "longitude": 116.47, "latitude": 39.91},
    ]
    deduped = _deduplicate_candidates(raw)
    uids = [c["uid"] for c in deduped]
    assert "uid_bj" in uids
    assert "uid_sh" in uids
    assert len(deduped) == 3


def test_community_cache_ignores_and_does_not_write_failed_entries(tmp_path, monkeypatch):
    from core import crawler

    monkeypatch.setattr(crawler, "_CACHE_DIR", str(tmp_path))
    crawler._set_cache(
        "community",
        "community_测试失败小区_",
        {"success": False, "name": "测试失败小区", "buildings": [], "boundary": [], "error": "cached fail"},
    )

    called = {"count": 0}

    class BoomPlaywright:
        def __enter__(self):
            called["count"] += 1
            raise RuntimeError("stop before network")

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(crawler, "sync_playwright", lambda: BoomPlaywright())
    res = crawler.extract_community_aoi("测试失败小区")
    assert called["count"] == 1
    assert res["success"] is False


def test_extract_belong_aoi_without_bud_geom():
    from core.converter import extract_belong_aoi

    data = {"content": {"ext": {"detail_info": {"guoke_geo_bud": {"belong_aoi": "aoi_123456"}}}}}
    assert extract_belong_aoi(data) == "aoi_123456"


# ---------------------------------------------------------------------------
# 3. app.py & core/exporter.py regressions
# ---------------------------------------------------------------------------


def test_health_endpoint_returns_readiness():
    import app

    client = TestClient(app.app)
    resp = client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data.get("status") == "ok"
    assert "output_writable" in data
    assert "playwright_ready" in data


def test_export_item_sanitizes_traversal_and_reserved_names(tmp_path, monkeypatch):
    import app

    monkeypatch.setattr(app, "_OUTPUT_DIR", str(tmp_path))
    client = TestClient(app.app)
    pts = [[113.32, 23.10], [113.33, 23.10], [113.33, 23.11], [113.32, 23.10]]

    for bad_name in ["../../evil", "CON", "///"]:
        resp = client.post(
            "/api/export-item",
            json={"task": {"name": bad_name, "wgs84_points": pts}, "type": "aoi"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True, f"Failed for {bad_name}: {body}"
        out_dir = Path(body["output_path"]).resolve()
        assert tmp_path.resolve() in out_dir.parents


def test_export_item_propagates_exporter_failure(tmp_path, monkeypatch):
    import app

    monkeypatch.setattr(app, "_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(app, "export_aoi_shp", lambda *a, **kw: False)
    client = TestClient(app.app)
    pts = [[113.32, 23.10], [113.33, 23.10], [113.33, 23.11], [113.32, 23.10]]
    resp = client.post(
        "/api/export-item",
        json={"task": {"name": "正常地点", "wgs84_points": pts}, "type": "aoi"},
    )
    assert resp.status_code == 200
    assert resp.json()["success"] is False


def test_import_excel_csv_and_export_summary(tmp_path, monkeypatch):
    import app

    monkeypatch.setattr(app, "_OUTPUT_DIR", str(tmp_path))
    client = TestClient(app.app)

    csv_bytes = "地点,uid\n广州塔,45d8aa46648681673a13fd63\n".encode("utf-8")
    resp = client.post(
        "/api/import-excel",
        files={"file": ("places.csv", csv_bytes, "text/csv")},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert len(body["rows"]) == 1
    assert body["rows"][0]["name"] == "广州塔"

    resp2 = client.post(
        "/api/export-summary",
        json={
            "tasks": [
                {
                    "name": "广州塔",
                    "uid": "45d8aa46648681673a13fd63",
                    "address": "广州市",
                    "status": "success",
                    "points_count": 10,
                    "pois_count": 5,
                    "main_poi": {"longitude": 113.324, "latitude": 23.106},
                    "error": "",
                }
            ]
        },
    )
    assert resp2.status_code == 200
    b2 = resp2.json()
    assert b2["success"] is True
    assert os.path.exists(b2["output_path"])


# ---------------------------------------------------------------------------
# 4. Community Web UI, Persistent Profile, Queue Persistence & Crawl Lock
# ---------------------------------------------------------------------------


def test_health_includes_profile_status():
    import app

    client = TestClient(app.app)
    resp = client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()
    assert "profile_dir" in data
    assert isinstance(data.get("profile_exists"), bool)


def test_extract_community_endpoint_forwards_profile_and_options(monkeypatch):
    import app

    captured = {}

    def fake_community(**kwargs):
        captured.update(kwargs)
        return {
            "success": True,
            "name": kwargs["place_name"],
            "uid": "u1",
            "aoi_uid": "a1",
            "buildings": [[[116.46, 39.99], [116.47, 39.99], [116.47, 40.0], [116.46, 39.99]]],
            "boundary": [[[116.46, 39.99], [116.47, 39.99], [116.47, 40.0], [116.46, 39.99]]],
            "buildings_count": 1,
            "error": "",
        }

    monkeypatch.setattr(app, "extract_community_aoi", fake_community)
    client = TestClient(app.app)
    resp = client.post(
        "/api/extract-community",
        json={"name": "望京西园三区", "use_profile": True, "delay_s": 1.5, "use_cache": False},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert captured["place_name"] == "望京西园三区"
    assert captured["delay_s"] == 1.5
    assert captured["use_cache"] is False
    assert captured["user_data_dir"] == app._PROFILE_DIR


def test_export_item_community_writes_boundary_and_buildings(tmp_path, monkeypatch):
    import app

    monkeypatch.setattr(app, "_OUTPUT_DIR", str(tmp_path))
    client = TestClient(app.app)

    ring = [[116.46, 39.99], [116.47, 39.99], [116.47, 40.0], [116.46, 39.99]]
    resp = client.post(
        "/api/export-item",
        json={
            "task": {
                "name": "望京西园三区",
                "uid": "u1",
                "aoi_uid": "a1",
                "boundary": [ring],
                "buildings": [ring],
            },
            "type": "community",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    out_dir = Path(body["output_path"])
    assert (out_dir / "望京西园三区_小区边界.geojson").exists()
    assert (out_dir / "望京西园三区_建筑轮廓.geojson").exists()

    empty_resp = client.post(
        "/api/export-item",
        json={"task": {"name": "空小区", "boundary": [], "buildings": []}, "type": "community"},
    )
    assert empty_resp.status_code == 200
    assert empty_resp.json()["success"] is False


def test_export_summary_handles_mixed_aoi_and_community_tasks(tmp_path, monkeypatch):
    import app
    import pandas as pd

    monkeypatch.setattr(app, "_OUTPUT_DIR", str(tmp_path))
    client = TestClient(app.app)
    resp = client.post(
        "/api/export-summary",
        json={
            "tasks": [
                {
                    "name": "广州塔",
                    "mode": "aoi",
                    "uid": "u1",
                    "address": "广州市",
                    "status": "success",
                    "points_count": 75,
                    "pois_count": 12,
                    "main_poi": {"longitude": 113.319, "latitude": 23.108},
                    "error": "",
                },
                {
                    "name": "望京西园三区",
                    "mode": "community",
                    "uid": "u2",
                    "address": "北京市",
                    "status": "success",
                    "points_count": 0,
                    "buildings_count": 4,
                    "pois_count": 0,
                    "main_poi": None,
                    "error": "",
                },
            ]
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    df = pd.read_excel(body["output_path"])
    assert "提取模式" in df.columns
    assert "建筑轮廓数" in df.columns
    assert list(df["提取模式"]) == ["AOI模式", "小区模式"]
    assert list(df["建筑轮廓数"]) == [0, 4]


def test_crawler_persistent_context_and_crawl_lock(tmp_path):
    import threading
    from core import crawler

    assert hasattr(crawler, "_CRAWL_LOCK")
    assert isinstance(crawler._CRAWL_LOCK, type(threading.Lock()))

    calls = {}

    class FakeContext:
        def close(self):
            calls["closed"] = True

    class FakeChromium:
        def launch_persistent_context(self, user_data_dir, **kwargs):
            calls["user_data_dir"] = user_data_dir
            calls["kwargs"] = kwargs
            return FakeContext()

    class FakePlaywright:
        chromium = FakeChromium()

    profile_dir = tmp_path / "profile"
    with crawler._open_browser_context(FakePlaywright(), headless=True, user_data_dir=str(profile_dir)) as ctx:
        assert ctx is not None

    assert calls["user_data_dir"] == str(profile_dir)
    assert calls["kwargs"]["headless"] is True
    assert calls["closed"] is True


def test_web_ui_contains_community_persistence_and_retry_hooks():
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    for token in (
        "baidu_aoi_extractor_state_v2",
        "/api/extract-community",
        "exportCurrentItem('community')",
        "retryFailedTasks",
        "useProfileCheckbox",
    ):
        assert token in html, f"Missing UI token: {token}"
