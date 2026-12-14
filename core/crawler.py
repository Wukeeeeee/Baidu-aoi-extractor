"""
核心爬虫与 Playwright 自动化拦截模块
支持关键字联想、候选 POI 解析、AOI 轮廓抓取及周围 POI 提取
"""

import os
import json
import time
import hashlib
import re
import socket
import threading
import contextlib
from typing import List, Dict, Any, Optional, Tuple, Callable
from playwright.sync_api import sync_playwright

from core.converter import (
    parse_geo_to_points,
    convert_points_to_wgs84,
    extract_pois_from_raw_json,
    smart_convert_coords,
    is_polygon_geo,
)
from core.exporter import export_aoi_geojson

# 本地缓存目录与默认持久化浏览器配置目录
_BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CACHE_DIR = os.path.join(_BASE_DIR, ".cache")
_PROFILE_DIR = os.path.join(_BASE_DIR, ".browser_profile")
_DEFAULT_CACHE_TTL_S = 7 * 86400
_CRAWL_LOCK = threading.Lock()

_BDIMG_STATIC_HOSTS = (
    "webmap0.bdimg.com",
    "webmap1.bdimg.com",
    "maponline0.bdimg.com",
    "maponline1.bdimg.com",
    "maponline2.bdimg.com",
    "maponline3.bdimg.com",
)


def _get_cache(prefix: str, key: str, ttl_s: Optional[int] = _DEFAULT_CACHE_TTL_S) -> Optional[Any]:
    try:
        os.makedirs(_CACHE_DIR, exist_ok=True)
        h = hashlib.md5(key.encode("utf-8")).hexdigest()[:16]
        path = os.path.join(_CACHE_DIR, f"{prefix}_{h}.json")
        if os.path.exists(path):
            if ttl_s is not None and (time.time() - os.path.getmtime(path)) > ttl_s:
                return None
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return None


def _set_cache(prefix: str, key: str, data: Any):
    try:
        os.makedirs(_CACHE_DIR, exist_ok=True)
        h = hashlib.md5(key.encode("utf-8")).hexdigest()[:16]
        path = os.path.join(_CACHE_DIR, f"{prefix}_{h}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _build_ipv4_host_rules() -> Optional[str]:
    """为部分 IPv6 握手易失败的 bdimg 静态域解析当前 IPv4 地址"""
    rules = []
    for host in _BDIMG_STATIC_HOSTS:
        try:
            ip = socket.gethostbyname(host)
            if ip:
                rules.append(f"MAP {host} {ip}")
        except OSError:
            continue
    return ", ".join(rules) if rules else None


def _browser_launch_args() -> List[str]:
    """构建浏览器启动参数并附带 bdimg 动态 IPv4 解析规则"""
    args = [
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-blink-features=AutomationControlled",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--disable-software-rasterizer",
    ]
    host_rules = _build_ipv4_host_rules()
    if host_rules:
        args.append(f"--host-resolver-rules={host_rules}")
    return args


def _launch_browser(p, headless: bool = True):
    """启动浏览器，优先使用系统已安装 Chrome，兜底 Playwright Chromium"""
    opts = dict(headless=headless, args=_browser_launch_args())
    try:
        return p.chromium.launch(channel="chrome", **opts)
    except Exception:
        return p.chromium.launch(**opts)


def _create_context(browser):
    """创建与浏览器内核版本一致的反检测上下文"""
    return browser.new_context(
        viewport={"width": 1920, "height": 1080},
        locale="zh-CN",
    )


@contextlib.contextmanager
def _open_browser_context(p, headless: bool = True, user_data_dir: Optional[str] = None):
    """统一打开浏览器上下文；传入 user_data_dir 时复用持久化配置目录以保留会话状态"""
    if user_data_dir:
        os.makedirs(user_data_dir, exist_ok=True)
        opts = dict(
            headless=headless,
            args=_browser_launch_args(),
            viewport={"width": 1920, "height": 1080},
            locale="zh-CN",
        )
        try:
            context = p.chromium.launch_persistent_context(user_data_dir, channel="chrome", **opts)
        except Exception:
            context = p.chromium.launch_persistent_context(user_data_dir, **opts)
        try:
            yield context
        finally:
            try:
                context.close()
            except Exception:
                pass
    else:
        browser = _launch_browser(p, headless=headless)
        context = None
        try:
            context = _create_context(browser)
            yield context
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass
            try:
                browser.close()
            except Exception:
                pass


def _is_search_url(url: str) -> bool:
    """精确匹配百度地图搜索接口 qt=s，避免误匹配 qt=subwayscity / qt=ssn"""
    return bool(re.search(r"[?&]qt=s(&|$)", url or ""))


def _is_detail_url(url: str) -> bool:
    """精确匹配详情接口"""
    u = url or ""
    return "detailConInfo" in u or bool(re.search(r"[?&]qt=(ext|inf|con|cur)(&|$)", u))


def _has_captcha_flag(data: Any) -> bool:
    """检测百度响应是否包含人机验证标记"""
    if not isinstance(data, dict):
        return False
    anti = (data.get("result") or {}).get("anti_session")
    return isinstance(anti, dict) and bool(anti.get("need_recaptcha"))


def _wait_until(page, predicate: Callable[[], bool], max_ms: int = 4500, step_ms: int = 200) -> bool:
    """事件驱动轮询等待条件满足，避免无意义长 sleep"""
    elapsed = 0
    while elapsed < max_ms:
        if predicate():
            return True
        page.wait_for_timeout(step_ms)
        elapsed += step_ms
    return bool(predicate())


def _submit_baidu_search(page, place_name: str, timeout_ms: int = 25000) -> None:
    """打开百度地图首页并触发搜索"""
    try:
        page.goto("https://map.baidu.com/", wait_until="load", timeout=timeout_ms)
    except Exception:
        pass
    page.wait_for_timeout(1000)

    sb = page.locator("#sole-input")
    sb.wait_for(state="visible", timeout=8000)
    sb.click()
    page.wait_for_timeout(150)
    sb.fill(place_name)
    page.wait_for_timeout(250)

    search_btn = page.locator("#search-button")
    if search_btn.count() > 0 and search_btn.is_visible():
        search_btn.click()
    else:
        page.keyboard.press("Enter")


def _add_anti_detect_script(page):
    page.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', { get: () => false });"
    )


def extract_candidates_from_search_json(data: Any) -> List[Dict[str, Any]]:
    """从百度搜索响应中提取所有候选 POI"""
    candidates = []
    seen = set()

    try:
        content = data.get("content", [])
        if isinstance(content, dict):
            content = [content]
        elif not isinstance(content, list):
            content = []

        for item in content:
            if not isinstance(item, dict):
                continue

            name = item.get("name") or item.get("std_tag") or ""
            uid = item.get("uid") or item.get("primary_uid") or ""
            addr = item.get("addr") or item.get("address") or ""
            di_tag = item.get("di_tag") or item.get("tag") or item.get("std_tag") or ""

            px = item.get("x") or item.get("diPointX")
            py = item.get("y") or item.get("diPointY")

            lon, lat = None, None
            if px is not None and py is not None:
                try:
                    lon, lat = smart_convert_coords(float(px), float(py))
                except Exception:
                    pass

            if name:
                key = f"{name}_{uid}"
                if key not in seen:
                    seen.add(key)
                    candidates.append({
                        "name": str(name),
                        "uid": str(uid),
                        "address": str(addr),
                        "tag": str(di_tag),
                        "longitude": lon,
                        "latitude": lat
                    })
    except Exception:
        pass

    return candidates


def extract_geo_from_detail_json(data: Any) -> Optional[str]:
    """从百度搜索/详情响应 JSON 中提取多边形 guoke_geo / geo 字符串（优先返回面轮廓，跳过单点坐标）"""
    if not isinstance(data, dict):
        return None

    candidates: List[str] = []

    def _push(val: Any) -> None:
        if isinstance(val, str) and "|" in val and len(val) > 10:
            candidates.append(val)

    try:
        content = data.get("content", {})
        if isinstance(content, list):
            content = content[0] if content else {}
        if isinstance(content, dict):
            ext = content.get("ext", {})
            if isinstance(ext, dict):
                dinfo = ext.get("detail_info", {})
                if isinstance(dinfo, dict):
                    ggeo = dinfo.get("guoke_geo", {})
                    if isinstance(ggeo, dict):
                        _push(ggeo.get("geo"))
                    _push(dinfo.get("geo"))
            _push(content.get("profile_geo"))
            _push(content.get("geo"))
    except Exception:
        pass

    def _collect_geo(node: Any) -> None:
        if isinstance(node, dict):
            if "guoke_geo" in node and isinstance(node["guoke_geo"], dict):
                _push(node["guoke_geo"].get("geo"))
            _push(node.get("profile_geo"))
            _push(node.get("geo"))
            for v in node.values():
                _collect_geo(v)
        elif isinstance(node, list):
            for item in node:
                _collect_geo(item)

    _collect_geo(data)

    polygon_cands = [g for g in candidates if is_polygon_geo(g)]
    for g in polygon_cands:
        if g.startswith("4|"):
            return g
    if polygon_cands:
        return polygon_cands[0]
    return None


def _deduplicate_candidates(candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按 UID（无 UID 时按名称+地址）去重候选地点，保留同名不同城条目并优先排列有 UID 项"""
    ordered = sorted(candidates, key=lambda x: (1 if x.get("uid") else 0), reverse=True)
    unique: List[Dict[str, Any]] = []
    seen = set()
    for c in ordered:
        uid = (c.get("uid") or "").strip()
        key = f"uid:{uid}" if uid else f"na:{c.get('name', '')}|{c.get('address', '')}"
        if key not in seen:
            seen.add(key)
            unique.append(c)
    return unique

def fetch_fast_suggestions(query: str) -> List[Dict[str, Any]]:
    """快速从百度地图全国联想接口获取候选地点 (耗时 < 100ms)"""
    import requests
    import urllib.parse
    q = (query or "").strip()
    if not q:
        return []
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Referer": "https://map.baidu.com/"
        }
        url = f"https://map.baidu.com/su?wd={urllib.parse.quote(q)}&cid=1&type=0"
        resp = requests.get(url, headers=headers, timeout=4)
        resp.encoding = "utf-8"
        text = resp.text.strip()
        if "(" in text and text.endswith(")"):
            text = text[text.find("(") + 1 : text.rfind(")")]
        data = json.loads(text)
        sugs = data.get("s", [])
        candidates = []
        for s in sugs:
            # 格式: '城市$区$$名称$cid$'
            parts = s.split("$")
            if len(parts) >= 4:
                city = parts[0]
                district = parts[1]
                name = parts[3]
                addr = f"{city} {district}".strip()
                if name:
                    candidates.append({
                        "name": name,
                        "uid": "",
                        "address": addr,
                        "tag": "联想地点",
                        "longitude": None,
                        "latitude": None
                    })
        return candidates
    except Exception:
        return []


def search_place_candidates(
    query: str,
    headless: bool = True,
    timeout_ms: int = 25000,
    logger=None,
    use_cache: bool = True,
    user_data_dir: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """搜索地点，返回候选列表（多层融合策略：快速全国联想 + 浏览器深度检索）"""
    q = (query or "").strip()
    if not q:
        return []

    if use_cache:
        cached = _get_cache("search", q)
        if cached:
            if logger:
                logger(f"命中本地搜索缓存: {q} ({len(cached)} 个候选)")
            return cached

    candidates: List[Dict[str, Any]] = []
    pw_candidates: List[Dict[str, Any]] = []
    state = {"captcha": False}
    if logger:
        logger(f"正在搜索地点候选: {q} ...")

    # 1. 优先调用快速联想接口 (毫秒级响应)
    fast_cands = fetch_fast_suggestions(q)
    if fast_cands:
        candidates.extend(fast_cands)

    # 2. 调用 Playwright 深度检索获取丰富属性与精确 UID
    try:
        with _CRAWL_LOCK:
            with sync_playwright() as p:
                with _open_browser_context(p, headless=headless, user_data_dir=user_data_dir) as context:
                    page = context.new_page()
                    _add_anti_detect_script(page)
                    try:
                        def on_resp(response):
                            url = response.url
                            if _is_search_url(url) or _is_detail_url(url):
                                try:
                                    data = response.json()
                                    if _has_captcha_flag(data):
                                        state["captcha"] = True
                                        return
                                    cands = extract_candidates_from_search_json(data)
                                    if cands:
                                        pw_candidates.extend(cands)
                                except Exception:
                                    pass

                        page.on("response", on_resp)
                        _submit_baidu_search(page, q, timeout_ms=timeout_ms)
                        _wait_until(page, lambda: len(pw_candidates) > 0 or state["captcha"], max_ms=4500)

                        # 兜底：若 Playwright 未捕获到检索结果且未触发人机验证，点击首个联想条目
                        if not pw_candidates and not state["captcha"]:
                            try:
                                link = page.locator("a").filter(has_text=q[:2]).first
                                if link.count() > 0 and link.is_visible():
                                    link.click()
                                    _wait_until(page, lambda: len(pw_candidates) > 0 or state["captcha"], max_ms=2500)
                            except Exception:
                                pass
                    finally:
                        try:
                            page.close()
                        except Exception:
                            pass
    except Exception as e:
        if logger:
            logger(f"搜索候选异常: {e}")

    candidates.extend(pw_candidates)
    unique = _deduplicate_candidates(candidates)

    if use_cache and unique and pw_candidates:
        _set_cache("search", q, unique)
    return unique


def extract_single_aoi(
    place_name: str,
    uid: Optional[str] = None,
    headless: bool = True,
    debug: bool = False,
    logger=None,
    use_cache: bool = True,
    timeout_ms: int = 25000,
    user_data_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """
    提取单个地点的 AOI 轮廓及周边 POI
    """
    result = {
        "success": False,
        "name": place_name,
        "uid": uid or "",
        "geo_raw": "",
        "points_count": 0,
        "wgs84_points": [],
        "geojson": None,
        "pois": [],
        "main_poi": None,
        "error": ""
    }

    cache_key = f"{place_name}_{uid or ''}"
    if use_cache:
        cached = _get_cache("extract", cache_key)
        if cached and cached.get("success"):
            if logger:
                logger(f"命中本地提取缓存: {place_name}")
            return cached

    captured: Dict[str, Any] = {
        "geo": None,
        "uid": uid,
        "detail_json": None,
        "all_json_responses": [],
        "captcha_hit": False,
        "search_seen": False,
    }

    if logger:
        logger(f"开始提取 [{place_name}] (UID: {uid or '待检索'})...")

    try:
        with _CRAWL_LOCK:
            with sync_playwright() as p:
                with _open_browser_context(p, headless=headless, user_data_dir=user_data_dir) as context:
                    page = context.new_page()
                    _add_anti_detect_script(page)
                    try:
                        def on_resp(response):
                            url = response.url
                            is_search = _is_search_url(url)
                            is_detail = _is_detail_url(url)
                            if not (is_search or is_detail):
                                return
                            try:
                                data = response.json()
                            except Exception:
                                return

                            if is_search:
                                captured["search_seen"] = True
                            if _has_captcha_flag(data):
                                captured["captcha_hit"] = True
                                return

                            captured["all_json_responses"].append(data)

                            # 搜索响应(qt=s)与详情响应均可能携带多边形 guoke_geo / profile_geo
                            if not captured["geo"]:
                                geo = extract_geo_from_detail_json(data)
                                if geo and is_polygon_geo(geo):
                                    captured["geo"] = geo
                                    captured["detail_json"] = data
                                    if logger:
                                        logger("成功拦截到 AOI 轮廓数据!")

                            if is_search and not captured["uid"]:
                                cands = extract_candidates_from_search_json(data)
                                if cands and cands[0].get("uid"):
                                    captured["uid"] = cands[0]["uid"]
                                    if logger:
                                        logger(f"从搜索结果获取到 UID: {captured['uid']}")

                        page.on("response", on_resp)

                        def _try_fetch_detail_by_uid(target_uid: str) -> None:
                            api_url = (
                                f"https://map.baidu.com/?uid={target_uid}"
                                f"&ugc_type=3&ugc_ver=1&qt=detailConInfo&device_ratio=1&compat=1"
                            )
                            if logger:
                                logger(f"请求详情 API: uid={target_uid}")

                            for _attempt in range(2):
                                if captured["geo"] or captured["captcha_hit"]:
                                    break
                                try:
                                    resp = context.request.get(api_url, timeout=12000)
                                    if resp.ok:
                                        data = resp.json()
                                        if _has_captcha_flag(data):
                                            captured["captcha_hit"] = True
                                            break
                                        captured["all_json_responses"].append(data)
                                        geo = extract_geo_from_detail_json(data)
                                        if geo and is_polygon_geo(geo):
                                            captured["geo"] = geo
                                            captured["detail_json"] = data
                                            break
                                except Exception:
                                    page.wait_for_timeout(500)

                            if not captured["geo"] and not captured["captcha_hit"]:
                                raw_str = page.evaluate(
                                    "url => fetch(url).then(r => r.text()).catch(() => 'FETCH_ERROR')",
                                    api_url,
                                )
                                if raw_str and not raw_str.startswith("FETCH_ERROR"):
                                    try:
                                        data = json.loads(raw_str)
                                        if _has_captcha_flag(data):
                                            captured["captcha_hit"] = True
                                        else:
                                            captured["all_json_responses"].append(data)
                                            geo = extract_geo_from_detail_json(data)
                                            if geo and is_polygon_geo(geo):
                                                captured["geo"] = geo
                                                captured["detail_json"] = data
                                    except Exception:
                                        pass

                        # 若已有 UID，先快速拿会话 Cookie 再查 detailConInfo；若未拿到或触发详情风控，再走搜索框(qt=s)
                        if uid:
                            try:
                                page.goto("https://map.baidu.com/", wait_until="domcontentloaded", timeout=timeout_ms)
                            except Exception:
                                pass
                            _try_fetch_detail_by_uid(uid)

                        if not captured["geo"]:
                            # 搜索框 qt=s 对未登录会话通常无 detailConInfo 的人机限制，重置详情标记后执行搜索
                            captured["captcha_hit"] = False
                            _submit_baidu_search(page, place_name, timeout_ms=timeout_ms)
                            _wait_until(
                                page,
                                lambda: bool(captured["geo"]) or captured["search_seen"] or captured["captcha_hit"],
                                max_ms=5000,
                            )

                        target_uid = captured["uid"] or uid
                        if target_uid and not captured["geo"] and not captured["captcha_hit"]:
                            _try_fetch_detail_by_uid(target_uid)

                        # 兜底：点击搜索结果第一个条目触发详情加载
                        if not captured["geo"] and not captured["captcha_hit"]:
                            try:
                                link = page.locator("a").filter(has_text=place_name[:2]).first
                                if link.count() > 0 and link.is_visible():
                                    link.click()
                                    _wait_until(
                                        page,
                                        lambda: bool(captured["geo"]) or captured["captcha_hit"],
                                        max_ms=3000,
                                    )
                            except Exception:
                                pass
                    finally:
                        try:
                            page.close()
                        except Exception:
                            pass
    except Exception as e:
        result["error"] = f"浏览器自动化运行异常: {str(e)}"
        if logger:
            logger(result["error"])
        return result

    # 提取周边 POI
    all_pois = []
    for resp_data in captured["all_json_responses"]:
        pois = extract_pois_from_raw_json(resp_data)
        if pois:
            all_pois.extend(pois)

    # POI 去重
    unique_pois = []
    poi_seen = set()
    for p in all_pois:
        pk = f"{p['name']}_{p['longitude']}_{p['latitude']}"
        if pk not in poi_seen:
            poi_seen.add(pk)
            unique_pois.append(p)

    result["pois"] = unique_pois
    result["uid"] = captured["uid"] or uid or ""

    # 解析 AOI 多边形
    raw_geo = captured["geo"]
    if raw_geo:
        try:
            mc_points = parse_geo_to_points(raw_geo)
            if len(mc_points) >= 3:
                wgs_points = convert_points_to_wgs84(mc_points)
                result["geo_raw"] = raw_geo
                result["wgs84_points"] = wgs_points
                result["points_count"] = len(wgs_points)
                result["geojson"] = export_aoi_geojson(wgs_points, place_name)
                result["success"] = True

                # 计算多边形中心点作为主 POI
                avg_lon = round(sum(p[0] for p in wgs_points) / len(wgs_points), 6)
                avg_lat = round(sum(p[1] for p in wgs_points) / len(wgs_points), 6)
                result["main_poi"] = {
                    "name": place_name,
                    "longitude": avg_lon,
                    "latitude": avg_lat
                }
                if logger:
                    logger(f"成功提取 AOI 多边形: {len(wgs_points)} 个顶点，提取到 {len(unique_pois)} 个周边 POI")
            else:
                result["error"] = f"提取到的坐标点不足 3 个 ({len(mc_points)} 点)"
        except Exception as e:
            result["error"] = f"坐标转换异常: {str(e)}"
    else:
        if captured["captcha_hit"]:
            result["error"] = "百度地图触发人机验证（need_recaptcha），请稍后重试或使用 --show 手动检查"
        else:
            result["error"] = "未能从百度地图详情中获取到 guoke_geo 建筑轮廓数据（可能该地点无官方 AOI 边界）"
        if unique_pois:
            # 尽管没有 AOI，但如果拿到了 POI，设定首个 POI 为主 POI
            result["main_poi"] = unique_pois[0]

    if logger:
        logger(f"[{place_name}] 处理完成: {'成功' if result['success'] else '失败 - ' + result['error']}")

    if use_cache and result["success"]:
        _set_cache("extract", cache_key, result)

    return result


# ---------------------------------------------------------------------------
# 住宅小区边界提取（Community AOI）
# 流程：搜索拿 uid → 详情收集 guoke_geo_bud 建筑（WKT）→ 用 belong_aoi 查
# AOI 组拿全部建筑 → 合并成小区边界。所有请求带退避与风控识别。
# ---------------------------------------------------------------------------


def extract_community_aoi(place_name: str,
                          uid: Optional[str] = None,
                          headless: bool = True,
                          delay_s: float = 2.5,
                          max_retries: int = 2,
                          logger=None,
                          use_cache: bool = True,
                          user_data_dir: Optional[str] = None) -> Dict[str, Any]:
    """
    提取住宅小区的真实边界与建筑轮廓。

    返回:
        {
            success, name, uid, aoi_uid,
            buildings: [ [ (lng,lat), ... ] ... ]  # WGS84 建筑环
            boundary:  [ [ (lng,lat), ... ] ... ]  # WGS84 合并后的小区边界环
            buildings_count, error
        }
    """
    _log = logger or (lambda *a: None)
    result: Dict[str, Any] = {
        "success": False, "name": place_name, "uid": uid or "",
        "aoi_uid": "", "buildings": [], "boundary": [],
        "buildings_count": 0, "error": "",
    }

    cache_key = f"community_{place_name}_{uid or ''}"
    if use_cache:
        cached = _get_cache("community", cache_key)
        if cached and cached.get("success"):
            _log(f"[cache] 命中缓存: {place_name}")
            return cached

    from core.converter import extract_buildings_from_detail_json, extract_belong_aoi, parse_wkt_polygon, merge_building_polygons

    captured: Dict[str, Any] = {
        "uid": uid,
        "buildings": [],
        "belong_aoi": "",
        "captcha_hits": 0,
        "search_seen": False,
    }

    try:
        with _CRAWL_LOCK:
            with sync_playwright() as p:
                with _open_browser_context(p, headless=headless, user_data_dir=user_data_dir) as context:
                    page = context.new_page()
                    _add_anti_detect_script(page)
                    try:
                        def _collect_from_json(d: Any) -> None:
                            """任何响应里都尝试收集建筑与 belong_aoi，不挑接口形态"""
                            try:
                                captured["buildings"].extend(extract_buildings_from_detail_json(d))
                            except Exception:
                                pass
                            if not captured["belong_aoi"]:
                                try:
                                    baoi = extract_belong_aoi(d)
                                    if baoi:
                                        captured["belong_aoi"] = baoi
                                except Exception:
                                    pass

                        def on_resp(response):
                            url = response.url
                            try:
                                if _is_search_url(url):
                                    captured["search_seen"] = True
                                    data = response.json()
                                    if _has_captcha_flag(data):
                                        captured["captcha_hits"] += 1
                                        return
                                    if not captured["uid"]:
                                        cands = extract_candidates_from_search_json(data)
                                        if cands and cands[0].get("uid"):
                                            captured["uid"] = cands[0]["uid"]
                                            _log(f"从搜索结果获取到 UID: {captured['uid']}")
                                    _collect_from_json(data)
                                elif _is_detail_url(url):
                                    data = response.json()
                                    if _has_captcha_flag(data):
                                        captured["captcha_hits"] += 1
                                        return
                                    _collect_from_json(data)
                            except Exception:
                                pass

                        page.on("response", on_resp)
                        _submit_baidu_search(page, place_name)
                        _wait_until(
                            page,
                            lambda: captured["search_seen"] or len(captured["buildings"]) > 0 or captured["captcha_hits"] > 0,
                            max_ms=5000,
                        )

                        target_uid = captured["uid"] or uid

                        def fetch_detail(u: str) -> Optional[Dict[str, Any]]:
                            api_url = (
                                f"https://map.baidu.com/?uid={u}"
                                f"&ugc_type=3&ugc_ver=1&qt=detailConInfo&device_ratio=1&compat=1"
                            )
                            for _attempt in range(max_retries):
                                try:
                                    resp = context.request.get(api_url, timeout=15000)
                                    if resp.ok:
                                        data = resp.json()
                                        if _has_captcha_flag(data):
                                            captured["captcha_hits"] += 1
                                            _log("[warn] detailConInfo 触发百度人机验证（need_recaptcha），停止继续重试该接口")
                                            return None
                                        _collect_from_json(data)
                                        return data
                                except Exception:
                                    page.wait_for_timeout(800)
                            return None

                        if target_uid and not captured["captcha_hits"]:
                            _log(f"请求小区详情: uid={target_uid}")
                            page.wait_for_timeout(int(delay_s * 1000))
                            fetch_detail(target_uid)

                        aoi_uid = captured["belong_aoi"]
                        if not aoi_uid:
                            for b in captured["buildings"]:
                                if b.get("belong_aoi"):
                                    aoi_uid = b["belong_aoi"]
                                    break

                        if not aoi_uid and target_uid:
                            aoi_uid = target_uid  # 有的小区自身就是 AOI 级条目

                        if aoi_uid and aoi_uid != target_uid and not captured["captcha_hits"]:
                            _log(f"发现 AOI 组: {aoi_uid}，拉取整组建筑…")
                            page.wait_for_timeout(int(delay_s * 1000))
                            fetch_detail(aoi_uid)
                    finally:
                        try:
                            page.close()
                        except Exception:
                            pass
    except Exception as e:
        result["error"] = f"浏览器自动化运行异常: {str(e)}"
        _log(result["error"])
        return result

    # 建筑去重（face_id 或 wkt 前 80 字符）
    unique = []
    seen = set()
    for b in captured["buildings"]:
        key = b.get("face_id") or b.get("wkt", "")[:80]
        if key and key not in seen and b.get("wkt"):
            seen.add(key)
            unique.append(b)

    if captured["captcha_hits"] and not unique:
        result["error"] = "百度风控拦截（need_recaptcha），未取到建筑数据。请稍后重试或使用 --show 手动检查。"
        _log(result["error"])
        return result

    # WKT(BD09MC) → WGS84 环
    polys = []
    for b in unique:
        mc = parse_wkt_polygon(b["wkt"])
        if len(mc) >= 3:
            polys.append(convert_points_to_wgs84(mc))

    result["uid"] = captured["uid"] or uid or ""
    result["aoi_uid"] = aoi_uid
    result["buildings"] = polys
    result["buildings_count"] = len(polys)

    if not polys:
        result["error"] = "详情中未发现 guoke_geo_bud 建筑轮廓（该小区可能无 AOI 数据）"
        _log(result["error"])
        return result

    merged = merge_building_polygons(polys)
    result["boundary"] = merged
    result["success"] = len(merged) > 0
    if not result["success"]:
        result["error"] = "建筑轮廓合并失败"
    elif captured["captcha_hits"]:
        result["warning"] = "detailConInfo 触发百度人机验证，当前结果为搜索响应中的部分建筑轮廓"
        _log(f"[warn] {result['warning']}")

    if use_cache and result["success"] and not captured["captcha_hits"]:
        _set_cache("community", cache_key, result)
    return result
