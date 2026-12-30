"""Stage 1: Provider-agnostic trip clustering, offline GeoNames geocoding, HSR/road routing & photo shortlisting."""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import unicodedata
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import geonamescache
import numpy as np
import requests
import reverse_geocoder as rg
from PIL import Image, ImageDraw, ImageFont, ImageOps
from scipy.spatial import cKDTree

from core.config import CORE_DIR, Config, HomeBase
from core.models import (
    EARTH_RADIUS_KM,
    PhotoPoint,
    RawCluster,
    format_distance,
    haversine_km,
    parse_iso_timestamp,
)
from core.providers.base import PhotoProvider
from core.providers.demo import DemoProvider
from core.providers.immich import ImmichClient, ImmichProvider
from core.providers.local_folder import LocalFolderProvider
from core.sea_route import compute_sea_route

US_STATE_ABBR: Dict[str, str] = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA",
    "Colorado": "CO", "Connecticut": "CT", "Delaware": "DE", "Florida": "FL", "Georgia": "GA",
    "Hawaii": "HI", "Idaho": "ID", "Illinois": "IL", "Indiana": "IN", "Iowa": "IA",
    "Kansas": "KS", "Kentucky": "KY", "Louisiana": "LA", "Maine": "ME", "Maryland": "MD",
    "Massachusetts": "MA", "Michigan": "MI", "Minnesota": "MN", "Mississippi": "MS", "Missouri": "MO",
    "Montana": "MT", "Nebraska": "NE", "Nevada": "NV", "New Hampshire": "NH", "New Jersey": "NJ",
    "New Mexico": "NM", "New York": "NY", "North Carolina": "NC", "North Dakota": "ND", "Ohio": "OH",
    "Oklahoma": "OK", "Oregon": "OR", "Pennsylvania": "PA", "Rhode Island": "RI", "South Carolina": "SC",
    "South Dakota": "SD", "Tennessee": "TN", "Texas": "TX", "Utah": "UT", "Vermont": "VT",
    "Virginia": "VA", "Washington": "WA", "West Virginia": "WV", "Wisconsin": "WI", "Wyoming": "WY",
    "District of Columbia": "DC",
}

CA_PROVINCE_ABBR: Dict[str, str] = {
    "Alberta": "AB", "British Columbia": "BC", "Manitoba": "MB", "New Brunswick": "NB",
    "Newfoundland and Labrador": "NL", "Nova Scotia": "NS", "Ontario": "ON",
    "Prince Edward Island": "PE", "Quebec": "QC", "Saskatchewan": "SK",
    "Northwest Territories": "NT", "Nunavut": "NU", "Yukon": "YT",
}

COUNTRY_DISPLAY_OVERRIDES: Dict[str, str] = {
    "GB": "UK",
    "KR": "South Korea",
    "AE": "UAE",
    "CZ": "Czechia",
}

_GEO_INDEX: Optional[Dict[str, Any]] = None


def _to_unit_xyz(lat: float, lon: float) -> Tuple[float, float, float]:
    phi = math.radians(lat)
    lam = math.radians(lon)
    cp = math.cos(phi)
    return (cp * math.cos(lam), cp * math.sin(lam), math.sin(phi))


def _get_geo_index() -> Dict[str, Any]:
    global _GEO_INDEX
    if _GEO_INDEX is None:
        gc = geonamescache.GeonamesCache(min_city_population=5000)
        cities = list(gc.get_cities().values())
        xyz = np.array([_to_unit_xyz(c["latitude"], c["longitude"]) for c in cities], dtype=np.float64)
        _GEO_INDEX = {
            "cities": cities,
            "xyz": xyz,
            "tree": cKDTree(xyz),
            "countries": gc.get_countries(),
            "us_states": gc.get_us_states(),
        }
    return _GEO_INDEX


def _country_label(cc: str) -> str:
    cc_u = cc.upper()
    if cc_u in COUNTRY_DISPLAY_OVERRIDES:
        return COUNTRY_DISPLAY_OVERRIDES[cc_u]
    countries = _get_geo_index()["countries"]
    info = countries.get(cc_u)
    if info and info.get("name"):
        return str(info["name"])
    return cc_u


def _lookup_major_city_offline(lat: float, lon: float) -> Optional[Dict[str, Any]]:
    """Find the most recognizable nearby city offline using GeoNames population-gravity scoring."""
    idx = _get_geo_index()
    cities = idx["cities"]
    xyz = idx["xyz"]
    tree: cKDTree = idx["tree"]

    pt = np.array(_to_unit_xyz(lat, lon), dtype=np.float64)
    chord = 2.0 * math.sin((45.0 / EARTH_RADIUS_KM) / 2.0)
    cand_idxs = tree.query_ball_point(pt, chord)

    best_city: Optional[Dict[str, Any]] = None
    best_score = -1.0
    for i in cand_idxs:
        c = cities[i]
        pop = int(c.get("population") or 0)
        if pop < 5000:
            continue
        dot = max(-1.0, min(1.0, float(np.dot(pt, xyz[i]))))
        d_km = EARTH_RADIUS_KM * math.acos(dot)
        max_pull_km = min(42.0, max(8.0, 8.0 + 10.0 * math.log10(max(5000, pop) / 5000.0)))
        if d_km > max_pull_km:
            continue
        score = (pop ** 0.85) / ((d_km + 10.0) ** 1.45)
        if score > best_score:
            best_score = score
            best_city = c

    return best_city


# Common Traditional -> Simplified CJK characters used in international place names (offline folding)
_CJK_TRAD_TO_SIMP = str.maketrans(
    "華倫國馬羅維溫廣東薩爾蘭亞萊凱聖歐紐約島灣臺廈蘇寧慶濟瀋長門陽漢鄭開麗愛奧圖盧達邁費諾貝麥賓頓遜庫衛澤魯齊裡裏鎮區縣歷紅藍綠黃銀鐵橋場園宮廟樓機車線風雲龍鳳邊關飛頭點書畫樂學會經貿業產發電視運動輪軍戰勝團圓莊廬應懷總戶揚換擁據數斷時晉暢曉條來楊傑極構楓標樹橫櫻權歡歲歸氣匯湯溝滄滿漁演漲漸潔潛潤潮濃濤濱濰灘烏無熱猶瑪環現畢當監碩確禮離種積競築納綿義聯興舊艦艱藝處號補裝見親觀覺計設許訴詞試詩話詳語誠誤說請讀誰調談論諸謝證識譯議護譽財貢貨質購賽贊趙趕躍軒軟較載輔輕輛輝輩輯輸轉轍辭農過違遠適選遺還邏郵鄉鄧鄰釋針釣鐘鋼欽鈞鈕錢錦錫錯錄錶鍵鍾鏡鑄鑒閃閉問閒間閩閣閱闊闡陰陳陸險隨隱隻雙雜難霧靈靜韓韻響頁頂項順須預領頻顆題顏願類顧顯飄飯飲飾館馳驅駐駛駝駕駿騎驗驚驟體鬆髮鮮鯨鳴鴻鵝鶴鷹黨齒龜",
    "华伦国马罗维温广东萨尔兰亚莱凯圣欧纽约岛湾台厦苏宁庆济沈长门阳汉郑开丽爱奥图卢达迈费诺贝麦宾顿逊库卫泽鲁齐里里镇区县历红蓝绿黄银铁桥场园宫庙楼机车线风云龙凤边关飞头点书画乐学会经贸业产发电视运动轮军战胜团圆庄卢应怀总户扬换拥据数断时晋畅晓条来杨杰极构枫标树横樱权欢岁归气汇汤沟沧满渔演涨渐洁潜润潮浓涛滨潍滩乌无热犹玛环现毕当监硕确礼离种积竞筑纳绵义联兴旧舰艰艺处号补装见亲观觉计设许诉词试诗话详语诚误说请读谁调谈论诸谢证识译议护誉财贡货质购赛赞赵赶跃轩软较载辅轻辆辉辈辑输转辙辞农过违远适选遗还逻邮乡邓邻释针钓钟钢钦钧钮钱锦锡错录表键钟镜铸鉴闪闭问闲间闽阁阅阔阐阴陈陆险随隐只双杂难雾灵静韩韵响页顶项顺须预领频颗题颜愿类顾显飘饭饮饰馆驰驱驻驶驼驾骏骑验惊骤体松发鲜鲸鸣鸿鹅鹤鹰党齿龟",
)

_COUNTRY_ALIASES_TO_CC: Dict[str, str] = {
    "uk": "GB", "united kingdom": "GB", "great britain": "GB", "britain": "GB",
    "england": "GB", "scotland": "GB", "wales": "GB", "northern ireland": "GB",
    "us": "US", "usa": "US", "united states": "US", "united states of america": "US",
    "canada": "CA",
    "france": "FR", "belgium": "BE", "germany": "DE", "italy": "IT", "spain": "ES",
    "switzerland": "CH", "netherlands": "NL", "holland": "NL", "austria": "AT",
    "czechia": "CZ", "czech republic": "CZ", "greece": "GR", "portugal": "PT",
    "japan": "JP", "south korea": "KR", "korea": "KR", "china": "CN", "taiwan": "TW",
    "hong kong": "HK", "macau": "MO", "macao": "MO", "singapore": "SG", "thailand": "TH",
    "vietnam": "VN", "malaysia": "MY", "indonesia": "ID", "australia": "AU",
    "new zealand": "NZ", "mexico": "MX", "iceland": "IS", "norway": "NO", "sweden": "SE",
    "denmark": "DK", "finland": "FI", "ireland": "IE", "turkey": "TR", "egypt": "EG",
    "uae": "AE", "united arab emirates": "AE",
    # Simplified Chinese country names (Traditional auto-folds via _CJK_TRAD_TO_SIMP)
    "加拿大": "CA", "美国": "US", "法国": "FR", "比利时": "BE", "英国": "GB", "英格兰": "GB",
    "苏格兰": "GB", "德国": "DE", "意大利": "IT", "西班牙": "ES", "瑞士": "CH", "荷兰": "NL",
    "奥地利": "AT", "捷克": "CZ", "希腊": "GR", "葡萄牙": "PT", "日本": "JP", "韩国": "KR",
    "中国": "CN", "台湾": "TW", "香港": "HK", "澳门": "MO", "新加坡": "SG", "泰国": "TH",
    "越南": "VN", "马来西亚": "MY", "澳大利亚": "AU", "澳洲": "AU", "新西兰": "NZ",
    "墨西哥": "MX", "冰岛": "IS", "挪威": "NO", "瑞典": "SE", "丹麦": "DK", "芬兰": "FI",
    "爱尔兰": "IE", "土耳其": "TR", "埃及": "EG", "阿联酋": "AE",
}


def _fold_text(text: str) -> str:
    """Accent- and Traditional/Simplified-CJK-insensitive lowercase folding."""
    nfkd = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return stripped.translate(_CJK_TRAD_TO_SIMP).lower().strip()


def _has_non_ascii(text: str) -> bool:
    return any(ord(ch) > 127 for ch in text)


def _city_region_tokens(c: Dict[str, Any]) -> set[str]:
    """Return normalized region/state/province/country tokens for a GeoNames city entry."""
    cc_c = str(c.get("countrycode") or "").upper()
    adm1_raw = str(c.get("admin1code") or "").strip()
    adm1_c = _fold_text(adm1_raw)
    country_c = _fold_text(_country_label(cc_c))
    tokens = {adm1_c, cc_c.lower(), country_c}
    for alias, alias_cc in _COUNTRY_ALIASES_TO_CC.items():
        if alias_cc == cc_c:
            tokens.add(alias)
    if cc_c == "US":
        tokens.update({"us", "usa", "united states"})
        for full_name, abbr in US_STATE_ABBR.items():
            if abbr.lower() == adm1_c:
                tokens.add(full_name.lower())
                break
    elif cc_c == "CA":
        prov_abbr = CA_ADMIN1_TO_ABBR.get(adm1_raw, "").lower()
        if prov_abbr:
            tokens.add(prov_abbr)
            for full_name, abbr in CA_PROVINCE_ABBR.items():
                if abbr.lower() == prov_abbr:
                    tokens.add(full_name.lower())
                    break
        tokens.add("canada")
    elif cc_c == "GB":
        tokens.update({"uk", "united kingdom", "great britain", "england", "scotland", "wales", "northern ireland"})
    tokens.discard("")
    return tokens


def _format_geonames_label(name: str, cc: str, adm1: str) -> str:
    if cc == "US" and adm1:
        return f"{name}, {adm1}"
    if cc == "CA":
        return f"{name}, Canada"
    return f"{name}, {_country_label(cc)}"


def _get_search_index() -> Dict[str, Any]:
    """Lazily precompute folded city names & alternate-name lookup maps for fast offline search."""
    idx = _get_geo_index()
    if "search_index" not in idx:
        cities = idx["cities"]
        exact_map: Dict[str, List[Tuple[int, str, bool]]] = defaultdict(list)
        entries: List[Tuple[int, str, Tuple[Tuple[str, str], ...]]] = []
        for i, c in enumerate(cities):
            name = str(c.get("name") or "")
            fn = _fold_text(name)
            if fn:
                exact_map[fn].append((i, name, True))
            seen_alt = {fn}
            alts_out: List[Tuple[str, str]] = []
            for alt in (c.get("alternatenames") or ()):
                if not isinstance(alt, str) or len(alt) < 2 or alt.isupper():
                    continue
                af = _fold_text(alt)
                if not af or af in seen_alt:
                    continue
                seen_alt.add(af)
                alts_out.append((af, alt))
                exact_map[af].append((i, alt, False))
            entries.append((i, fn, tuple(alts_out)))
        idx["search_index"] = {"exact": exact_map, "entries": entries}
    return idx["search_index"]


def search_cities_offline(query: str, limit: int = 8) -> List[Dict[str, Any]]:
    """Fast offline GeoNames city search supporting English/local aliases and comma qualifiers."""
    raw_parts = [p.strip() for p in query.split(",") if p.strip()]
    q_city = _fold_text(raw_parts[0]) if raw_parts else ""
    q_quals = [_fold_text(p) for p in raw_parts[1:]]
    if len(q_city) < 2:
        return []

    cities = _get_geo_index()["cities"]
    sidx = _get_search_index()
    q_len = len(q_city)

    matches: List[Tuple[float, Dict[str, Any]]] = []
    for i, folded_name, alts in sidx["entries"]:
        matched_alt = ""
        tier = -1
        if folded_name == q_city:
            tier = 4
        elif folded_name.startswith(q_city):
            tier = 2
        elif q_city in folded_name:
            tier = 0
        else:
            best_alt_tier = -1
            for alt_f, alt_raw in alts:
                if alt_f == q_city:
                    matched_alt = alt_raw
                    best_alt_tier = 4
                    break
                min_prefix = 2 if _has_non_ascii(q_city) else 3
                if q_len >= min_prefix and alt_f.startswith(q_city) and best_alt_tier < 1:
                    matched_alt = alt_raw
                    best_alt_tier = 1
            tier = best_alt_tier

        if tier < 0:
            continue

        c = cities[i]
        if q_quals:
            tokens = _city_region_tokens(c)
            ok = True
            for q in q_quals:
                q_norm = _US_STATE_FOLDED_TO_ABBR.get(q, _CA_PROV_FOLDED_TO_ABBR.get(q, q))
                if not any(t == q or t == q_norm or t.startswith(q) for t in tokens):
                    ok = False
                    break
            if not ok:
                continue

        name = str(c.get("name") or "")
        cc = str(c.get("countrycode") or "").upper()
        adm1 = str(c.get("admin1code") or "").strip()
        canonical_label = _format_geonames_label(name, cc, adm1)
        if matched_alt and _fold_text(matched_alt) != folded_name:
            alias_label = _format_geonames_label(matched_alt, cc, adm1)
            display_label = f"{alias_label} ({name})"
            label = alias_label
            nickname = alias_label
        else:
            display_label = canonical_label
            label = canonical_label
            nickname = ""

        pop = int(c.get("population") or 0)
        if tier == 4:
            rank = pop * 4.0 + 250_000.0
        elif tier == 2:
            rank = pop * 2.0 + 50_000.0
        elif tier == 1:
            rank = pop * 1.5 + 30_000.0
        else:
            rank = float(pop)
        matches.append(
            (
                rank,
                {
                    "label": label,
                    "display_label": display_label,
                    "map_location": canonical_label,
                    "nickname": nickname,
                    "lat": round(float(c["latitude"]), 4),
                    "lon": round(float(c["longitude"]), 4),
                    "population": pop,
                },
            )
        )

    matches.sort(key=lambda x: x[0], reverse=True)
    seen = set()
    out: List[Dict[str, Any]] = []
    for _, item in matches:
        dedupe_key = (item["map_location"], item["lat"], item["lon"])
        if dedupe_key not in seen:
            seen.add(dedupe_key)
            out.append(item)
        if len(out) >= limit:
            break
    return out


def detect_primary_home_base(points: Sequence[PhotoPoint], radius_km: float = 55.0) -> Optional[HomeBase]:
    """Automatically detect a user's primary home base from their GPS photo history.

    Scores coarse ~40 km spatial buckets by number of distinct calendar months present
    (dominant signal for where someone actually lives) plus log photo count.
    """
    if not points:
        return None

    buckets: Dict[Tuple[int, int], List[PhotoPoint]] = defaultdict(list)
    for pt in points:
        # ~0.36 deg grid ≈ ~40 km cells
        key = (int(round(pt.lat / 0.36)), int(round(pt.lon / 0.36)))
        buckets[key].append(pt)

    best_pts: Optional[List[PhotoPoint]] = None
    best_score = -1.0
    for b_pts in buckets.values():
        months = len({(p.timestamp.year, p.timestamp.month) for p in b_pts})
        days = len({p.timestamp.date() for p in b_pts})
        score = months * 100.0 + days * 5.0 + math.log1p(len(b_pts)) * 10.0
        if score > best_score:
            best_score = score
            best_pts = b_pts

    if not best_pts:
        return None

    lat = sum(p.lat for p in best_pts) / len(best_pts)
    lon = sum(p.lon for p in best_pts) / len(best_pts)
    major = _lookup_major_city_offline(lat, lon)
    if major is not None:
        city = str(major["name"]).strip()
        cc = str(major.get("countrycode") or "").upper()
        adm1 = str(major.get("admin1code") or "").strip()
        if cc == "US" and adm1:
            label = f"{city}, {adm1}"
        elif cc == "CA":
            label = f"{city}, Canada"
        else:
            label = f"{city}, {_country_label(cc)}"
        return HomeBase(
            name=label,
            lat=round(float(major["latitude"]), 4),
            lon=round(float(major["longitude"]), 4),
            radius_km=radius_km,
        )

    res = rg.search([(lat, lon)], mode=1)[0]
    city = str(res.get("name") or "Home").strip()
    cc = str(res.get("cc") or "").upper()
    admin1 = str(res.get("admin1") or "").strip()
    if cc == "US":
        st = US_STATE_ABBR.get(admin1, admin1)
        label = f"{city}, {st}" if st else city
    elif cc == "CA":
        pr = CA_PROVINCE_ABBR.get(admin1, admin1)
        label = f"{city}, {pr}, Canada" if pr else f"{city}, Canada"
    else:
        label = f"{city}, {_country_label(cc)}" if cc else city
    return HomeBase(name=label, lat=round(lat, 4), lon=round(lon, 4), radius_km=radius_km)


def match_home_base(
    lat: float, lon: float, home_bases: Sequence[HomeBase]
) -> Tuple[Optional[int], Optional[HomeBase]]:
    """Return the closest matching HomeBase index and object if within radius_km."""
    best_idx: Optional[int] = None
    best_dist = float("inf")
    for idx, hb in enumerate(home_bases):
        dist = haversine_km(lat, lon, hb.lat, hb.lon)
        if dist <= hb.radius_km and dist < best_dist:
            best_dist = dist
            best_idx = idx
    if best_idx is None:
        return None, None
    return best_idx, home_bases[best_idx]


def _merge_adjacent_clusters(
    clusters: Sequence[RawCluster],
    cluster_distance_km: float,
    max_delta_sec: float,
) -> List[RawCluster]:
    merged: List[RawCluster] = []
    for cluster in clusters:
        if not merged:
            merged.append(RawCluster(list(cluster.points), cluster.home_base_idx, cluster.home_base))
            continue

        prev = merged[-1]
        if prev.home_base_idx is not None and prev.home_base_idx == cluster.home_base_idx:
            prev.points.extend(cluster.points)
            continue

        if prev.home_base_idx is None and cluster.home_base_idx is None:
            p_lat, p_lon = prev.centroid
            c_lat, c_lon = cluster.centroid
            dist_km = haversine_km(p_lat, p_lon, c_lat, c_lon)
            if dist_km <= cluster_distance_km:
                prev.points.extend(cluster.points)
                continue

        merged.append(RawCluster(list(cluster.points), cluster.home_base_idx, cluster.home_base))
    return merged


def cluster_points(
    points: Sequence[PhotoPoint],
    home_bases: Sequence[HomeBase],
    cluster_distance_km: float = 30.0,
    cluster_time_hours: float = 48.0,
    min_cluster_photos: int = 3,
    min_trip_distance_km: float = 0.0,
    start_from_home_base: bool = False,
) -> List[RawCluster]:
    """Sort points chronologically, collapse home-base stays, cluster away trips, and drop noise."""
    sorted_pts = sorted(points, key=lambda p: (p.timestamp, p.id))
    if not sorted_pts:
        return []

    max_delta_sec = cluster_time_hours * 3600.0
    raw_clusters: List[RawCluster] = []

    for pt in sorted_pts:
        hb_idx, hb = match_home_base(pt.lat, pt.lon, home_bases)

        if hb_idx is not None:
            if raw_clusters and raw_clusters[-1].home_base_idx == hb_idx:
                raw_clusters[-1].points.append(pt)
            else:
                raw_clusters.append(RawCluster(points=[pt], home_base_idx=hb_idx, home_base=hb))
            continue

        if raw_clusters and raw_clusters[-1].home_base_idx is None:
            curr = raw_clusters[-1]
            c_lat, c_lon = curr.centroid
            dist_km = haversine_km(pt.lat, pt.lon, c_lat, c_lon)
            dt_sec = (pt.timestamp - curr.end_time).total_seconds()
            if dist_km <= cluster_distance_km and dt_sec <= max_delta_sec:
                curr.points.append(pt)
                continue

        raw_clusters.append(RawCluster(points=[pt], home_base_idx=None, home_base=None))

    filtered: List[RawCluster] = [
        c for c in raw_clusters if c.home_base_idx is not None or len(c.points) >= min_cluster_photos
    ]
    merged = _merge_adjacent_clusters(filtered, cluster_distance_km, max_delta_sec)

    if min_trip_distance_km > 0.0 and home_bases:
        long_trips: List[RawCluster] = []
        for c in merged:
            if c.home_base_idx is not None:
                long_trips.append(c)
                continue
            lat, lon = c.centroid
            nearest_hb_km = min(haversine_km(lat, lon, hb.lat, hb.lon) for hb in home_bases)
            if nearest_hb_km >= min_trip_distance_km:
                long_trips.append(c)
        merged = _merge_adjacent_clusters(long_trips, cluster_distance_km, max_delta_sec)

    if start_from_home_base:
        first_hb = next((i for i, c in enumerate(merged) if c.home_base_idx is not None), None)
        if first_hb is not None and first_hb > 0:
            merged = merged[first_hb:]

    return merged


def select_hero_photo(cluster: RawCluster) -> PhotoPoint:
    images = [p for p in cluster.points if p.asset_type != "VIDEO"] or cluster.points
    favorites = [p for p in images if p.is_favorite]
    if favorites:
        return favorites[len(favorites) // 2]
    return images[len(images) // 2]


def _detect_high_speed_rail(
    all_points: Sequence[PhotoPoint],
    start_time: datetime,
    end_time: datetime,
    start_anchor: Optional[PhotoPoint],
    end_anchor: Optional[PhotoPoint],
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
    direct_km: float,
) -> Tuple[bool, List[Tuple[float, float]]]:
    """Detect high-speed rail legs offline from intermediate GPS corridor kinematics (145-380 km/h)."""
    if direct_km < 150.0 or direct_km > 2500.0:
        return False, []

    corridor_pts: List[PhotoPoint] = []
    for pt in all_points:
        if pt.timestamp <= start_time or pt.timestamp >= end_time:
            continue
        d1 = haversine_km(lat1, lon1, pt.lat, pt.lon)
        d2 = haversine_km(pt.lat, pt.lon, lat2, lon2)
        if d1 < 40.0 or d2 < 40.0:
            continue
        if (d1 + d2) / max(1.0, direct_km) <= 1.25:
            corridor_pts.append(pt)

    if not corridor_pts:
        return False, []

    chain: List[PhotoPoint] = []
    if start_anchor is not None:
        chain.append(start_anchor)
    chain.extend(corridor_pts)
    if end_anchor is not None:
        chain.append(end_anchor)

    hsr_hits = 0
    for a, b in zip(chain, chain[1:]):
        seg_d = haversine_km(a.lat, a.lon, b.lat, b.lon)
        dt_h = (b.timestamp - a.timestamp).total_seconds() / 3600.0
        if seg_d < 80.0 or dt_h < 0.25:
            continue
        spd = seg_d / dt_h
        if spd > 420.0:
            return False, []
        if 145.0 <= spd <= 380.0:
            hsr_hits += 1

    if hsr_hits == 0:
        return False, []

    waypoints: List[Tuple[float, float]] = []
    for pt in corridor_pts:
        if not waypoints or haversine_km(waypoints[-1][1], waypoints[-1][0], pt.lat, pt.lon) >= 45.0:
            waypoints.append((round(pt.lon, 5), round(pt.lat, 5)))
    return True, waypoints[:6]


def _smooth_rail_polyline(coords: List[List[float]], passes: int = 2) -> List[List[float]]:
    pts = coords
    for _ in range(passes):
        if len(pts) < 3:
            break
        nxt: List[List[float]] = [pts[0]]
        for i in range(len(pts) - 1):
            p0, p1 = pts[i], pts[i + 1]
            q = [round(0.75 * p0[0] + 0.25 * p1[0], 5), round(0.75 * p0[1] + 0.25 * p1[1], 5)]
            r = [round(0.25 * p0[0] + 0.75 * p1[0], 5), round(0.25 * p0[1] + 0.75 * p1[1], 5)]
            nxt.append(q)
            nxt.append(r)
        nxt.append(pts[-1])
        pts = nxt
    max_pts = 180
    if len(pts) > max_pts:
        step = (len(pts) - 1) / (max_pts - 1)
        sampled = [pts[int(round(i * step))] for i in range(max_pts)]
        sampled[-1] = pts[-1]
        pts = sampled
    return pts


# Countries where intercity travel (120-1400 km) without roadside driving waypoints is overwhelmingly high-speed rail
HSR_DOMINANT_COUNTRIES = {"CN", "JP", "KR", "TW"}
EUROSTAR_COUNTRY_PAIRS = {frozenset({"GB", "FR"}), frozenset({"GB", "BE"}), frozenset({"GB", "NL"})}


def _find_corridor_waypoints(
    all_points: Sequence[PhotoPoint],
    start_time: datetime,
    end_time: datetime,
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
    direct_km: float,
    start_anchor: Optional[PhotoPoint] = None,
    end_anchor: Optional[PhotoPoint] = None,
) -> List[Tuple[float, float]]:
    """Find intermediate roadside photos along a highway corridor (rejecting airborne/HSR speeds > 138 km/h)."""
    if direct_km < 80.0:
        return []
    min_end_km = max(90.0, direct_km * 0.15)
    corridor_pts: List[PhotoPoint] = []
    for pt in all_points:
        if pt.timestamp <= start_time or pt.timestamp >= end_time:
            continue
        d1 = haversine_km(lat1, lon1, pt.lat, pt.lon)
        d2 = haversine_km(pt.lat, pt.lon, lat2, lon2)
        if d1 < min_end_km or d2 < min_end_km:
            continue
        if (d1 + d2) / max(1.0, direct_km) <= 1.25:
            corridor_pts.append(pt)

    if not corridor_pts:
        return []

    # Reject airborne window photos or HSR corridor speeds (> 138 km/h over >= 60 km)
    chain: List[PhotoPoint] = []
    if start_anchor is not None:
        chain.append(start_anchor)
    chain.extend(corridor_pts)
    if end_anchor is not None:
        chain.append(end_anchor)
    for a, b in zip(chain, chain[1:]):
        seg_d = haversine_km(a.lat, a.lon, b.lat, b.lon)
        dt_h = (b.timestamp - a.timestamp).total_seconds() / 3600.0
        if seg_d >= 60.0 and dt_h >= 0.2 and (seg_d / dt_h) > 138.0:
            return []

    waypoints: List[Tuple[float, float]] = []
    for pt in corridor_pts:
        if not waypoints or haversine_km(waypoints[-1][1], waypoints[-1][0], pt.lat, pt.lon) >= 35.0:
            waypoints.append((round(pt.lon, 5), round(pt.lat, 5)))
    if direct_km > 750.0 and len(waypoints) < 2:
        return []
    return waypoints[:6]


def _estimate_driving_hours(
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
    direct_km: float,
    fetch_osrm: bool = False,
) -> Optional[float]:
    """Estimate realistic highway driving duration (hours); uses OSRM when enabled, else offline road heuristic."""
    if fetch_osrm:
        url = f"https://router.project-osrm.org/route/v1/driving/{lon1:.4f},{lat1:.4f};{lon2:.4f},{lat2:.4f}"
        try:
            resp = requests.get(
                url,
                params={"overview": "false"},
                timeout=6,
                headers={"User-Agent": "travel-recap/0.1"},
            )
            if resp.status_code == 200:
                routes = (resp.json() or {}).get("routes") or []
                if routes and routes[0].get("duration"):
                    return float(routes[0]["duration"]) / 3600.0
                return None  # Explicitly unroutable by road (e.g. ocean/island)
        except Exception:
            pass
    # Offline fallback: road detour factor ~1.18x at ~88 km/h sustained highway average
    return (direct_km * 1.18) / 88.0


def _classify_transit_mode(
    *,
    prev_cc: str,
    curr_cc: str,
    prev_region: str,
    curr_region: str,
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
    direct_km: float,
    dt_hours: float,
    is_hsr_kinematic: bool,
    corridor_waypoints: Sequence[Tuple[float, float]],
    flight_threshold_km: float,
    fetch_osrm: bool = False,
) -> str:
    """Classify a leg as 'flight', 'train', or 'drive' using kinematics, door-to-door speed, and rail priors."""
    is_hawaii_interisland = (prev_region == "HI" or curr_region == "HI") and direct_km > 60.0
    if is_hawaii_interisland:
        return "flight"

    # 1. Proven high-speed rail from intermediate GPS corridor kinematics (145-380 km/h)
    if is_hsr_kinematic:
        return "train"

    # 2. Proven highway roadtrip from intermediate roadside photos at driving speeds (<= 138 km/h)
    if corridor_waypoints:
        return "drive"

    # 3. Same-day door-to-door kinematics (catches fast short-haul flights AND non-stop HSR/TGV/ICE/Acela!)
    if 0.35 <= dt_hours <= 12.0 and direct_km >= 100.0:
        avg_spd = direct_km / dt_hours
        if avg_spd > 360.0 and direct_km >= 220.0:
            return "flight"
        if 100.0 <= direct_km <= 1500.0 and 115.0 <= avg_spd <= 360.0:
            est_drive_h = _estimate_driving_hours(lat1, lon1, lat2, lon2, direct_km, fetch_osrm=fetch_osrm)
            if est_drive_h is None:
                return "flight"
            # Beating realistic highway driving time by > 28% (while staying <= 360 km/h) is classic intercity rail
            if dt_hours < est_drive_h * 0.72:
                return "train"

    # 4. High-rail-share corridors when overnight gaps mask door-to-door speed (no roadside car trail)
    p_cc = (prev_cc or "").upper()
    c_cc = (curr_cc or "").upper()
    if p_cc and p_cc == c_cc and p_cc in HSR_DOMINANT_COUNTRIES and 120.0 <= direct_km <= 1400.0:
        return "train"
    if frozenset({p_cc, c_cc}) in EUROSTAR_COUNTRY_PAIRS and 120.0 <= direct_km <= 580.0:
        return "train"

    # 5. Standard distance threshold fallback
    if direct_km > flight_threshold_km:
        return "flight"
    return "drive"


def _looks_like_paper_or_document(img_path: Path) -> bool:
    try:
        with Image.open(img_path) as im:
            im_rgb = im.convert("RGB").resize((120, 90))
            hsv = im_rgb.convert("HSV")
            pixels_hsv = list(hsv.getdata())
            n = len(pixels_hsv) or 1
            low_sat = sum(1 for _, s, _ in pixels_hsv if s < 28) / n
            bright_flat = sum(1 for _, s, v in pixels_hsv if s < 32 and v > 175) / n
            return bright_flat > 0.72 and low_sat > 0.85
    except Exception:
        return False


def _fetch_osrm_driving_route(
    start_lonlat: Tuple[float, float],
    end_lonlat: Tuple[float, float],
    waypoints: Sequence[Tuple[float, float]] = (),
    cache: Optional[Dict[str, List[List[float]]]] = None,
) -> Optional[List[List[float]]]:
    coords = [start_lonlat, *waypoints, end_lonlat]
    coord_str = ";".join(f"{lon:.4f},{lat:.4f}" for lon, lat in coords)
    if cache is not None and coord_str in cache:
        return cache[coord_str]

    url = f"https://router.project-osrm.org/route/v1/driving/{coord_str}"
    try:
        resp = requests.get(
            url,
            params={"overview": "simplified", "geometries": "geojson"},
            timeout=15,
            headers={"User-Agent": "travel-recap/0.1"},
        )
        if resp.status_code != 200:
            return None
        payload = resp.json()
        routes = payload.get("routes") or []
        if not routes:
            return None
        raw_coords = routes[0].get("geometry", {}).get("coordinates") or []
        if len(raw_coords) < 2:
            return None
        max_pts = 180
        if len(raw_coords) > max_pts:
            step = (len(raw_coords) - 1) / (max_pts - 1)
            sampled = [raw_coords[int(round(i * step))] for i in range(max_pts)]
            sampled[-1] = raw_coords[-1]
            raw_coords = sampled
        cleaned = [[round(float(c[0]), 5), round(float(c[1]), 5)] for c in raw_coords]
        if cache is not None:
            cache[coord_str] = cleaned
        return cleaned
    except Exception:
        return None


def enrich_road_routes(trip_data: Dict[str, Any], config: Config) -> None:
    """Attach real highway/rail/maritime corridor polylines (`route_coords`) to drive, train, and cruise legs."""
    stops = trip_data.get("stops", [])
    if len(stops) < 2:
        return

    cache_path = config.data_dir / ".route_cache.json"
    route_cache: Dict[str, List[List[float]]] = {}
    if cache_path.exists():
        try:
            route_cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception:
            route_cache = {}

    cache_dirty = False
    drive_count = 0
    train_count = 0
    cruise_count = 0
    for i in range(1, len(stops)):
        stop = stops[i]
        mode = stop.get("transport_mode")
        if mode == "cruise":
            prev = stops[i - 1]
            before_len = len(route_cache)
            sea_coords, sea_km = compute_sea_route(
                (prev["lon"], prev["lat"]),
                (stop["lon"], stop["lat"]),
                cache=route_cache,
            )
            if len(route_cache) != before_len:
                cache_dirty = True
            stop["route_coords"] = sea_coords
            if sea_km and sea_km > 0:
                stop["distance_from_prev_km"] = sea_km
            if sea_coords:
                cruise_count += 1
            continue
        if mode not in {"drive", "train"} or not config.fetch_road_routes:
            stop["route_coords"] = None
            continue
        prev = stops[i - 1]
        waypoints = [tuple(w) for w in (stop.get("corridor_waypoints") or [])]
        before_len = len(route_cache)
        coords = _fetch_osrm_driving_route(
            (prev["lon"], prev["lat"]),
            (stop["lon"], stop["lat"]),
            waypoints=waypoints,
            cache=route_cache,
        )
        if len(route_cache) != before_len:
            cache_dirty = True
        if coords:
            if mode == "train":
                stop["route_coords"] = _smooth_rail_polyline(coords, passes=2)
                train_count += 1
            else:
                stop["route_coords"] = coords
                drive_count += 1
        else:
            fallback = (
                [[prev["lon"], prev["lat"]], *[list(w) for w in waypoints], [stop["lon"], stop["lat"]]]
                if waypoints
                else None
            )
            stop["route_coords"] = (
                _smooth_rail_polyline(fallback, passes=2) if (fallback and mode == "train") else fallback
            )

    # Recompute total_km if any cruise leg updated its sea distance
    if cruise_count and isinstance(trip_data.get("summary"), dict):
        trip_data["summary"]["total_km"] = int(
            round(sum(float(s.get("distance_from_prev_km") or 0.0) for s in stops[1:]))
        )

    if cache_dirty:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(route_cache), encoding="utf-8")
    if drive_count or train_count or cruise_count:
        parts = []
        if drive_count:
            parts.append(f"{drive_count} road-trip legs")
        if train_count:
            parts.append(f"{train_count} rail legs")
        if cruise_count:
            parts.append(f"{cruise_count} cruise sea legs")
        print(f"[Stage 1] Attached route geometry for {', '.join(parts)}.")


def reverse_geocode_clusters(clusters: Sequence[RawCluster]) -> List[Dict[str, str]]:
    if not clusters:
        return []
    coords = [c.centroid for c in clusters]
    rg_results = rg.search(coords, mode=1)
    labels: List[Dict[str, str]] = []
    for cluster, res in zip(clusters, rg_results):
        cc = str(res.get("cc", "")).upper()
        city = str(res.get("name", "")).strip() or "Unknown"
        admin1 = str(res.get("admin1", "")).strip()

        if cluster.home_base is not None:
            label = cluster.home_base.name
            parts = [p.strip() for p in label.split(",", 1)]
            labels.append(
                {
                    "label": label,
                    "city": parts[0],
                    "region": parts[1] if len(parts) > 1 else admin1,
                    "country_code": cc or "US",
                }
            )
            continue

        c_lat, c_lon = cluster.centroid
        major = _lookup_major_city_offline(c_lat, c_lon)
        if major is not None:
            city = str(major["name"]).strip()
            cc = str(major.get("countrycode") or cc).upper()
            adm1_code = str(major.get("admin1code") or "").strip()
            if cc == "US" and adm1_code:
                admin1 = adm1_code

        if cc == "US":
            state = US_STATE_ABBR.get(admin1, admin1)
            label = f"{city}, {state}" if state else f"{city}, USA"
            region = state or "USA"
        elif cc == "CA":
            prov = CA_PROVINCE_ABBR.get(admin1, admin1)
            label = f"{city}, {prov}, Canada" if prov else f"{city}, Canada"
            region = prov or "Canada"
        else:
            country = _country_label(cc)
            label = f"{city}, {country}" if country else city
            region = country or admin1

        labels.append({"label": label, "city": city, "region": region, "country_code": cc})
    return labels


def build_trip_data(
    points: Sequence[PhotoPoint],
    config: Config,
    photo_paths: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Cluster points, reverse geocode stops, detect road/rail trips, compute metadata and stats."""
    sorted_all = sorted(points, key=lambda p: (p.timestamp, p.id))
    home_bases = list(config.home_bases)
    if config.auto_detect_home_base and sorted_all:
        detected = detect_primary_home_base(sorted_all, radius_km=config.home_base_radius_km)
        if detected is not None:
            home_bases = [detected]
    if config.secondary_home_bases:
        existing_names = {hb.name.lower() for hb in home_bases}
        for shb in config.secondary_home_bases:
            if shb.name.lower() not in existing_names:
                home_bases.append(shb)
                existing_names.add(shb.name.lower())

    clusters = cluster_points(
        points=sorted_all,
        home_bases=home_bases,
        cluster_distance_km=config.cluster_distance_km,
        cluster_time_hours=config.cluster_time_hours,
        min_cluster_photos=config.min_cluster_photos,
        min_trip_distance_km=config.min_trip_distance_km,
        start_from_home_base=config.start_from_home_base,
    )
    geo_labels = reverse_geocode_clusters(clusters)

    stops: List[Dict[str, Any]] = []
    total_km_exact = 0.0

    for idx, (cluster, geo) in enumerate(zip(clusters, geo_labels)):
        lat, lon = cluster.centroid
        is_primary_home = cluster.home_base_idx == 0
        is_secondary_hub = cluster.home_base_idx is not None and cluster.home_base_idx > 0
        arrived_from_primary_home = idx > 0 and clusters[idx - 1].home_base_idx == 0

        if is_primary_home:
            is_home = True
            skip_photo = bool(config.skip_home_base_photos)
        elif is_secondary_hub:
            if arrived_from_primary_home and len(cluster.points) >= config.min_cluster_photos:
                is_home = False
                skip_photo = False
            else:
                is_home = True
                skip_photo = bool(config.skip_home_base_photos)
        else:
            is_home = False
            skip_photo = False

        if not config.show_photos:
            skip_photo = True

        hero = None if skip_photo else select_hero_photo(cluster)
        corridor_waypoints: List[Tuple[float, float]] = []

        if idx == 0:
            dist_prev = 0.0
            transport_mode: Optional[str] = None
        else:
            prev_stop = stops[-1]
            prev_cluster = clusters[idx - 1]
            dist_prev = round(haversine_km(prev_stop["lat"], prev_stop["lon"], lat, lon), 1)
            total_km_exact += dist_prev
            is_hawaii_interisland = (
                (prev_stop["region"] == "HI" or geo["region"] == "HI") and dist_prev > 60.0
            )
            is_hsr = False
            if not is_hawaii_interisland:
                is_hsr, rail_waypoints = _detect_high_speed_rail(
                    sorted_all,
                    prev_cluster.end_time,
                    cluster.start_time,
                    prev_cluster.points[-1] if prev_cluster.points else None,
                    cluster.points[0] if cluster.points else None,
                    prev_stop["lat"],
                    prev_stop["lon"],
                    lat,
                    lon,
                    dist_prev,
                )
                if is_hsr:
                    corridor_waypoints = rail_waypoints
                elif dist_prev <= 1400.0:
                    corridor_waypoints = _find_corridor_waypoints(
                        sorted_all,
                        prev_cluster.end_time,
                        cluster.start_time,
                        prev_stop["lat"],
                        prev_stop["lon"],
                        lat,
                        lon,
                        dist_prev,
                        start_anchor=prev_cluster.points[-1] if prev_cluster.points else None,
                        end_anchor=cluster.points[0] if cluster.points else None,
                    )

            dt_hours = max(0.0, (cluster.start_time - prev_cluster.end_time).total_seconds() / 3600.0)
            transport_mode = _classify_transit_mode(
                prev_cc=str(prev_stop.get("country_code") or ""),
                curr_cc=str(geo.get("country_code") or ""),
                prev_region=str(prev_stop.get("region") or ""),
                curr_region=str(geo.get("region") or ""),
                lat1=prev_stop["lat"],
                lon1=prev_stop["lon"],
                lat2=lat,
                lon2=lon,
                direct_km=dist_prev,
                dt_hours=dt_hours,
                is_hsr_kinematic=is_hsr,
                corridor_waypoints=corridor_waypoints,
                flight_threshold_km=config.flight_threshold_km,
                fetch_osrm=config.fetch_road_routes,
            )

        photo_rel = photo_paths.get(hero.id, "") if (photo_paths and hero) else ""
        stops.append(
            {
                "uid": uuid.uuid4().hex[:10],
                "index": idx,
                "label": geo["label"],
                "map_location": geo["label"],
                "nickname": "",
                "city": geo["city"],
                "region": geo["region"],
                "country_code": geo["country_code"],
                "lat": round(lat, 5),
                "lon": round(lon, 5),
                "start_date": cluster.start_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "end_date": cluster.end_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "photo_count": len(cluster.points),
                "is_home_base": is_home,
                "skip_photo": skip_photo,
                "hero_photo_id": hero.id if hero else None,
                "hero_photo_favorite": hero.is_favorite if hero else False,
                "hero_photo_path": photo_rel,
                "hero_photo_reason": (
                    "photos disabled"
                    if not config.show_photos
                    else ("home base (skipped)" if skip_photo else "default")
                ),
                "hero_candidates": [hero.id] if hero else [],
                "cluster_asset_ids": [p.id for p in cluster.points],
                "distance_from_prev_km": dist_prev,
                "transport_mode": transport_mode,
                "corridor_waypoints": [list(w) for w in corridor_waypoints],
                "route_coords": None,
            }
        )

    # Out-and-back symmetry pass (high-speed rail & road trips)
    for i in range(1, len(stops) - 1):
        prev_s, curr_s, next_s = stops[i - 1], stops[i], stops[i + 1]
        if prev_s["label"] != next_s["label"] or curr_s["region"] == "HI":
            continue
        stay_days = (
            parse_iso_timestamp(curr_s["end_date"]) - parse_iso_timestamp(curr_s["start_date"])
        ).total_seconds() / 86400.0

        if (
            curr_s["distance_from_prev_km"] <= 1800.0
            and next_s["distance_from_prev_km"] <= 1800.0
            and stay_days <= 10.0
        ):
            if curr_s["transport_mode"] == "train" and next_s["transport_mode"] != "train":
                next_s["transport_mode"] = "train"
                if not next_s.get("corridor_waypoints") and curr_s.get("corridor_waypoints"):
                    next_s["corridor_waypoints"] = list(reversed(curr_s["corridor_waypoints"]))
            elif next_s["transport_mode"] == "train" and curr_s["transport_mode"] != "train":
                curr_s["transport_mode"] = "train"
                if not curr_s.get("corridor_waypoints") and next_s.get("corridor_waypoints"):
                    curr_s["corridor_waypoints"] = list(reversed(next_s["corridor_waypoints"]))

        if (
            curr_s["distance_from_prev_km"] <= 800.0
            and next_s["distance_from_prev_km"] <= 800.0
            and stay_days <= 7.0
        ):
            if curr_s["transport_mode"] == "drive" and next_s["transport_mode"] == "flight":
                next_s["transport_mode"] = "drive"
            elif next_s["transport_mode"] == "drive" and curr_s["transport_mode"] == "flight":
                curr_s["transport_mode"] = "drive"

    return _finalize_trip_dict(
        title=config.title_text,
        subtitle=config.subtitle_text,
        year=config.year,
        config=config,
        stops=stops,
        home_bases=home_bases,
    )


def _finalize_trip_dict(
    title: str,
    subtitle: str,
    year: int,
    config: Config,
    stops: List[Dict[str, Any]],
    home_bases: Sequence[HomeBase],
) -> Dict[str, Any]:
    total_km_exact = sum(float(s.get("distance_from_prev_km") or 0.0) for s in stops[1:])
    total_flights = sum(1 for s in stops if s["transport_mode"] == "flight")
    total_drives = sum(1 for s in stops if s["transport_mode"] == "drive")
    total_trains = sum(1 for s in stops if s["transport_mode"] == "train")
    total_cruises = sum(1 for s in stops if s["transport_mode"] == "cruise")
    unique_cities = len({s["label"] for s in stops})

    furthest_stop = {"city": "N/A", "distance_km": 0}
    if stops:
        ref_lat = home_bases[0].lat if home_bases else stops[0]["lat"]
        ref_lon = home_bases[0].lon if home_bases else stops[0]["lon"]
        best_dist = -1.0
        best_city = stops[0]["label"]
        for s in stops:
            d = haversine_km(ref_lat, ref_lon, s["lat"], s["lon"])
            if d > best_dist:
                best_dist = d
                best_city = s["label"]
        furthest_stop = {"city": best_city, "distance_km": int(round(best_dist))}

    return {
        "title": title,
        "subtitle": subtitle,
        "year": year,
        "units": config.units,
        "show_photos": config.show_photos,
        "detected_home_base": home_bases[0].name if home_bases else "",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "summary": {
            "total_km": int(round(total_km_exact)),
            "total_flights": total_flights,
            "total_drives": total_drives,
            "total_trains": total_trains,
            "total_cruises": total_cruises,
            "unique_cities": unique_cities,
            "furthest_stop": furthest_stop,
        },
        "stops": stops,
    }


def _is_junk_filename(name: str) -> bool:
    low = name.lower()
    return any(tok in low for tok in ("screenshot", "screen_shot", "receipt", "scan_", "document"))


def enrich_smart_hero_photos(
    trip_data: Dict[str, Any],
    config: Config,
    provider: PhotoProvider,
) -> None:
    """Select highlight photos & build Stage A moment-deduped shortlists (works for Local & Immich)."""
    stops = trip_data.get("stops", [])
    photo_stops = [s for s in stops if not s.get("skip_photo") and not s.get("pinned_photo")]
    if not photo_stops:
        return

    mode = config.photo_people_mode
    target_name = config.person_name.strip().lower()
    target_id = config.person_id.strip()

    print(
        f"[Stage 1] Selecting highlight photos for {len(photo_stops)} destinations "
        f"(provider={provider.name}, mode={mode})..."
    )

    stop_clip_pos: Dict[int, Dict[str, int]] = {}
    stop_clip_neg_doc: Dict[int, Dict[str, int]] = {}
    stop_clip_neg_ppl: Dict[int, Dict[str, int]] = {}
    pool_all_ids: List[str] = []

    for stop in photo_stops:
        idx = stop["index"]
        city = stop["city"]
        cluster_ids = list(stop.get("cluster_asset_ids") or [])
        cluster_set = set(cluster_ids)
        if not cluster_ids:
            continue

        start_dt = parse_iso_timestamp(stop["start_date"]) - timedelta(hours=12)
        end_dt = parse_iso_timestamp(stop["end_date"]) + timedelta(hours=12)
        t_after = start_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        t_before = end_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        if mode == "me":
            pos_query = f"happy smiling person travel portrait outdoor scenic landmark highlight {city}"
        elif mode == "no_people":
            pos_query = f"empty scenic landscape nature mountain ocean architecture landmark skyline view {city}"
        else:
            pos_query = f"scenic travel vacation highlight landmark outdoor view skyline nature {city}"

        pos_items = provider.smart_search_ranks(pos_query, t_after, t_before, size=60)
        pos_rank: Dict[str, int] = {}
        neg_doc_rank: Dict[str, int] = {}
        neg_ppl_rank: Dict[str, int] = {}

        if pos_items is not None:
            for rank, it in enumerate(pos_items):
                aid = str(it.get("id") or "")
                if aid in cluster_set and aid not in pos_rank:
                    pos_rank[aid] = rank + 1
            neg_doc_items = provider.smart_search_ranks(
                "document piece of paper receipt printed text page screenshot menu whiteboard invoice form",
                t_after,
                t_before,
                size=30,
            ) or []
            for rank, it in enumerate(neg_doc_items):
                aid = str(it.get("id") or "")
                if aid in cluster_set and aid not in neg_doc_rank:
                    neg_doc_rank[aid] = rank + 1
            if mode == "no_people":
                neg_ppl_items = provider.smart_search_ranks(
                    "person people man woman couple tourist skier hiker portrait selfie human standing posing",
                    t_after,
                    t_before,
                    size=80,
                ) or []
                for rank, it in enumerate(neg_ppl_items):
                    aid = str(it.get("id") or "")
                    if aid in cluster_set and aid not in neg_ppl_rank:
                        neg_ppl_rank[aid] = rank + 1

        stop_clip_pos[idx] = pos_rank
        stop_clip_neg_doc[idx] = neg_doc_rank
        stop_clip_neg_ppl[idx] = neg_ppl_rank

        pool_ids = list(pos_rank.keys())
        if len(pool_ids) < min(60, len(cluster_ids)):
            step = max(1, len(cluster_ids) // 50)
            for aid in cluster_ids[::step]:
                if aid not in pool_ids:
                    pool_ids.append(aid)
                    if len(pool_ids) >= 60:
                        break
        if mode == "me" and len(cluster_ids) <= 180:
            pool_ids = cluster_ids
        pool_all_ids.extend(pool_ids)

    unique_ids = list(dict.fromkeys(pool_all_ids))
    meta_map = provider.hydrate_asset_details(unique_ids) if unique_ids else {}

    for stop in photo_stops:
        idx = stop["index"]
        cluster_ids = list(stop.get("cluster_asset_ids") or [])
        if not cluster_ids:
            continue

        pos_rank = stop_clip_pos.get(idx, {})
        neg_doc_rank = stop_clip_neg_doc.get(idx, {})
        neg_ppl_rank = stop_clip_neg_ppl.get(idx, {})

        def _matches_me(m: Dict[str, Any]) -> bool:
            if target_id and target_id in (m.get("peopleIds") or []):
                return True
            if target_name:
                names_low = [n.lower() for n in (m.get("peopleNames") or [])]
                return any(target_name in n for n in names_low)
            return False

        candidates: List[Tuple[str, Dict[str, Any]]] = []
        for aid in cluster_ids:
            m = meta_map.get(aid)
            if not m:
                continue
            if m.get("assetType") == "VIDEO":
                continue
            if _is_junk_filename(str(m.get("fileName") or "")):
                continue
            candidates.append((aid, m))

        if not candidates:
            candidates = [(aid, meta_map.get(aid, {})) for aid in cluster_ids]

        mode_note = ""
        if mode == "me":
            me_only = [(aid, m) for aid, m in candidates if _matches_me(m)]
            if me_only:
                candidates = me_only
                mode_note = f"with {config.person_name}"
        elif mode == "no_people":
            known_no_ppl = [
                (aid, m)
                for aid, m in candidates
                if m.get("peopleCount") is not None and int(m.get("peopleCount") or 0) == 0
            ]
            if known_no_ppl:
                ppl_cutoff = max(6, min(28, int(len(known_no_ppl) * 0.55)))
                truly_empty = [
                    (aid, m)
                    for aid, m in known_no_ppl
                    if (aid not in neg_ppl_rank or neg_ppl_rank[aid] > ppl_cutoff)
                ]
                candidates = truly_empty if truly_empty else known_no_ppl
                mode_note = "no people"

        scored: List[Tuple[float, str, str]] = []
        for pos_i, (aid, m) in enumerate(candidates):
            score = 0.0
            reasons: List[str] = []
            if m.get("isFavorite"):
                score += 10.0 if mode == "no_people" else 35.0
                reasons.append("★ fav")
            if aid in pos_rank:
                rk = pos_rank[aid]
                score += max(4.0, 44.0 - rk * 0.85)
                reasons.append(f"CLIP #{rk}")
            if aid in neg_doc_rank and neg_doc_rank[aid] <= 12:
                score -= (68.0 - neg_doc_rank[aid] * 2.5)
                reasons.append("doc-penalty")
            if mode == "no_people" and aid in neg_ppl_rank:
                score -= max(12.0, 95.0 - neg_ppl_rank[aid] * 1.8)
            w, h = int(m.get("width") or 0), int(m.get("height") or 0)
            if w > h and w >= 1200:
                score += 7.0
            # Mild center-of-stay preference when no semantic search exists (local folders)
            if not pos_rank and len(candidates) > 2:
                mid_dist = abs(pos_i - len(candidates) / 2.0) / max(1.0, len(candidates) / 2.0)
                score += (1.0 - mid_dist) * 4.0
            if mode == "any" and _matches_me(m):
                score += 5.0
                reasons.append(f"with {config.person_name}")
            elif mode_note:
                reasons.append(mode_note)
            scored.append((score, aid, ", ".join(reasons) or "highlight"))

        scored.sort(key=lambda x: x[0], reverse=True)
        top_ids = [aid for _, aid, _ in scored[:6]]
        _, best_id, best_reason = scored[0]
        best_meta = meta_map.get(best_id, {})

        # Stage A: 5-minute temporal moment deduplication shortlist (up to 15 finalists)
        cand_map = {aid: m for aid, m in candidates}
        score_map = {aid: sc for sc, aid, _ in scored}
        timed_cands: List[Tuple[datetime, str]] = []
        for aid, m in candidates:
            ts_raw = m.get("timestamp")
            if ts_raw:
                try:
                    timed_cands.append((parse_iso_timestamp(str(ts_raw)), aid))
                except ValueError:
                    pass
        timed_cands.sort(key=lambda x: x[0])

        bursts: List[List[str]] = []
        last_ts: Optional[datetime] = None
        for ts_dt, aid in timed_cands:
            if not bursts or (last_ts is not None and (ts_dt - last_ts).total_seconds() > 300.0):
                bursts.append([aid])
            else:
                bursts[-1].append(aid)
            last_ts = ts_dt

        burst_size_by_id: Dict[str, int] = {}
        moment_reps: List[Tuple[float, str]] = []
        for b_ids in bursts:
            b_len = len(b_ids)
            for aid in b_ids:
                burst_size_by_id[aid] = b_len
            b_sorted = sorted(b_ids, key=lambda a: score_map.get(a, -999.0), reverse=True)
            for pick_i, aid in enumerate(b_sorted[:2]):
                b_boost = min(8.0, math.log2(max(1, b_len)) * 2.5) - pick_i * 6.0
                moment_reps.append((score_map.get(aid, 0.0) + b_boost, aid))

        moment_reps.sort(key=lambda x: x[0], reverse=True)
        shortlist_ids: List[str] = []
        for _, aid in moment_reps:
            if aid not in shortlist_ids:
                shortlist_ids.append(aid)
            if len(shortlist_ids) >= 15:
                break
        for _, aid, _ in scored[:4]:
            if aid not in shortlist_ids and len(shortlist_ids) < 16:
                shortlist_ids.append(aid)

        shortlist_entries: List[Dict[str, Any]] = []
        for aid in shortlist_ids:
            m = cand_map.get(aid) or meta_map.get(aid) or {}
            shortlist_entries.append(
                {
                    "id": aid,
                    "immich_people_count": int(m.get("peopleCount") or 0),
                    "has_me": _matches_me(m),
                    "is_favorite": bool(m.get("isFavorite", False)),
                    "burst_size": int(burst_size_by_id.get(aid, 1)),
                    "immich_clip_rank": pos_rank.get(aid),
                }
            )

        stop["hero_photo_id"] = best_id
        stop["hero_photo_favorite"] = bool(best_meta.get("isFavorite", False))
        stop["hero_photo_reason"] = best_reason
        stop["hero_candidates"] = top_ids
        stop["shortlist_candidates"] = shortlist_entries


def rank_shortlist_on_gpu(
    trip_data: Dict[str, Any],
    config: Config,
    provider: PhotoProvider,
) -> bool:
    """Stage B: Optional GPU finalist quality ranking (local CUDA or remote gpu-worker via rsync+tsp)."""
    stops = trip_data.get("stops", [])
    rank_stops = [
        s for s in stops if not s.get("skip_photo") and not s.get("pinned_photo") and s.get("shortlist_candidates")
    ]
    if not rank_stops:
        return False

    candidates_dir = config.candidates_dir
    candidates_dir.mkdir(parents=True, exist_ok=True)

    all_ids: List[str] = []
    for st in rank_stops:
        for c in st["shortlist_candidates"]:
            aid = str(c["id"])
            if aid not in all_ids:
                all_ids.append(aid)

    missing = [aid for aid in all_ids if not (candidates_dir / f"{aid}.jpg").exists()]
    if missing:
        print(f"[Stage B] Preparing {len(missing)} shortlisted finalist thumbnails for GPU scoring...")

        def _prep(aid: str) -> None:
            try:
                provider.export_thumbnail(aid, candidates_dir / f"{aid}.jpg")
            except Exception:
                pass

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(_prep, missing))

    manifest_path = config.data_dir / "candidates_manifest.json"
    scores_path = config.data_dir / "candidate_scores.json"
    manifest = {
        "people_mode": config.photo_people_mode,
        "person_name": config.person_name,
        "stops": [
            {"index": st["index"], "label": st["label"], "candidates": st["shortlist_candidates"]}
            for st in rank_stops
        ],
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    remote_host = config.gpu_worker_host
    remote_dir = "/work/travel-rewind-2026"
    remote_py = f"{remote_dir}/.venv/bin/python3"
    ts_sock = "/work/.tsp.sock"

    print(f"[Stage B] Offloading GPU quality scoring ({len(all_ids)} finalists across {len(rank_stops)} stops) to {remote_host}...")
    try:
        subprocess.run(
            ["ssh", remote_host, f"mkdir -p {remote_dir}/data {remote_dir}/assets/candidates {remote_dir}/models"],
            check=True,
        )
        subprocess.run(["rsync", "-az", str(CORE_DIR / "score_photos_gpu.py"), f"{remote_host}:{remote_dir}/"], check=True)
        subprocess.run(["rsync", "-az", str(manifest_path), f"{remote_host}:{remote_dir}/data/candidates_manifest.json"], check=True)
        files_from_txt = "\n".join(f"{aid}.jpg" for aid in all_ids if (candidates_dir / f"{aid}.jpg").exists())
        subprocess.run(
            ["rsync", "-az", "--files-from=-", f"{candidates_dir}/", f"{remote_host}:{remote_dir}/assets/candidates/"],
            input=files_from_txt.encode("utf-8"),
            check=True,
        )
        job_cmd = (
            f"TS_SOCKET={ts_sock} tsp {remote_py} {remote_dir}/score_photos_gpu.py "
            f"--manifest {remote_dir}/data/candidates_manifest.json "
            f"--candidates-dir {remote_dir}/assets/candidates "
            f"--models-dir {remote_dir}/models "
            f"--output {remote_dir}/data/candidate_scores.json"
        )
        res = subprocess.run(["ssh", remote_host, job_cmd], capture_output=True, text=True, check=True)
        job_id = res.stdout.strip().splitlines()[-1].strip()
        subprocess.run(["ssh", remote_host, f"TS_SOCKET={ts_sock} tsp -c {job_id}"], check=True)
        rc_res = subprocess.run(
            ["ssh", remote_host, f"TS_SOCKET={ts_sock} tsp -i {job_id} | awk '/Exit status:/ {{print $NF}}'"],
            capture_output=True,
            text=True,
            check=True,
        )
        if rc_res.stdout.strip() != "0":
            raise RuntimeError(f"Remote GPU ranker exited with {rc_res.stdout.strip()}")
        subprocess.run(["rsync", "-az", f"{remote_host}:{remote_dir}/data/candidate_scores.json", str(scores_path)], check=True)
    except Exception as exc:
        print(f"[Stage B] Warning: GPU scoring unavailable ({exc}); keeping Stage A selections.")
        return False

    scores_doc = json.loads(scores_path.read_text(encoding="utf-8"))
    by_idx = {int(s["index"]): s for s in (scores_doc.get("stops") or [])}

    for stop in rank_stops:
        s_res = by_idx.get(int(stop["index"]))
        if not s_res or not s_res.get("ranked"):
            continue
        ranked = s_res["ranked"]
        winner = ranked[0]
        w_score = float(winner.get("final_score", 0.0))
        w_clip_d = float(winner.get("clip_quality_delta", 0.0))
        w_strict = bool(winner.get("strict_match", True))

        if (config.photo_people_mode == "no_people" and not w_strict) or (w_score < 70.0 and w_clip_d < -0.03):
            stop["skip_photo"] = True
            stop["hero_photo_id"] = None
            stop["hero_photo_path"] = ""
            stop["hero_photo_favorite"] = False
            stop["hero_photo_reason"] = f"auto-skipped (low quality: score={w_score:.0f})"
            stop["hero_candidates"] = []
            continue

        stop["hero_photo_id"] = winner["id"]
        stop["hero_photo_favorite"] = bool(winner.get("is_favorite", False))
        stop["hero_photo_reason"] = winner.get("reason") or "GPU ranked"
        stop["hero_candidates"] = [r["id"] for r in ranked[:6]]

    return True


def download_hero_photos(
    trip_data: Dict[str, Any],
    config: Config,
    provider: PhotoProvider,
) -> None:
    """Export 1 hero JPEG thumbnail per destination stop into config.photos_dir."""
    config.photos_dir.mkdir(parents=True, exist_ok=True)
    for old in config.photos_dir.glob("*.jpg"):
        old.unlink(missing_ok=True)

    stops = trip_data.get("stops", [])
    photo_stops = [s for s in stops if not s.get("skip_photo") and s.get("hero_photo_id")]
    print(f"[Stage 1] Preparing {len(photo_stops)} destination hero thumbnails...")

    candidates_cache_dir = config.candidates_dir
    for stop in stops:
        if stop.get("skip_photo") or not stop.get("hero_photo_id"):
            stop["hero_photo_path"] = ""
            continue

        idx = stop["index"]
        candidates = list(stop.get("hero_candidates") or [stop["hero_photo_id"]])
        chosen_path = ""
        chosen_id = stop["hero_photo_id"]

        for cand_idx, cand_id in enumerate(candidates):
            filename = f"{idx:02d}_{cand_id}.jpg"
            dest = config.photos_dir / filename
            cached_cand = candidates_cache_dir / f"{cand_id}.jpg"
            try:
                if cached_cand.exists():
                    shutil.copy2(cached_cand, dest)
                else:
                    provider.export_thumbnail(cand_id, dest)
                if not config.gpu_photo_ranking and cand_idx < len(candidates) - 1 and _looks_like_paper_or_document(dest):
                    dest.unlink(missing_ok=True)
                    continue
                chosen_id = cand_id
                chosen_path = f"assets/photos/{filename}"
                break
            except Exception as exc:
                print(f"[Stage 1] Warning: failed to export thumbnail for stop #{idx + 1} ({cand_id}): {exc}")

        stop["hero_photo_id"] = chosen_id
        stop["hero_photo_path"] = chosen_path


def generate_hero_contact_sheet(trip_data: Dict[str, Any], config: Config) -> Optional[Path]:
    stops = [s for s in trip_data.get("stops", []) if s.get("hero_photo_path")]
    if not stops:
        return None
    cols = min(3, len(stops))
    rows = (len(stops) + cols - 1) // cols
    cell_w, cell_h, pad = 460, 400, 24
    sheet = Image.new("RGB", (cols * cell_w + (cols + 1) * pad, rows * cell_h + (rows + 1) * pad), (10, 16, 30))
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default()
    base_root = config.photos_dir.parent.parent

    for i, stop in enumerate(stops):
        r, c = divmod(i, cols)
        x = pad + c * (cell_w + pad)
        y = pad + r * (cell_h + pad)
        draw.rounded_rectangle([x, y, x + cell_w, y + cell_h], radius=16, fill=(18, 28, 48), outline=(232, 132, 76), width=2)
        img_path = base_root / stop["hero_photo_path"]
        if img_path.exists():
            try:
                with Image.open(img_path) as im:
                    im = ImageOps.exif_transpose(im).convert("RGB")
                    thumb = ImageOps.fit(im, (cell_w - 20, 310), method=Image.Resampling.LANCZOS)
                    sheet.paste(thumb, (x + 10, y + 10))
            except Exception:
                pass
        label = f"#{stop['index'] + 1} {stop['label']} ({stop['start_date'][:10]})"
        reason = str(stop.get("hero_photo_reason") or "")[:55]
        draw.text((x + 14, y + 332), label, fill=(248, 250, 252), font=font)
        draw.text((x + 14, y + 356), reason, fill=(232, 180, 140), font=font)

    out_path = config.output_dir / "hero_photos_preview.jpg"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="JPEG", quality=90)
    print(f"[Stage 1] Saved hero photo contact sheet to {out_path}")
    return out_path


def format_itinerary_table(trip_data: Dict[str, Any]) -> str:
    stops = trip_data.get("stops", [])
    summary = trip_data.get("summary", {})
    units = str(trip_data.get("units") or "km").lower()
    _, unit_lbl = format_distance(1.0, units)

    lines: List[str] = []
    sub = trip_data.get("subtitle", "")
    header = f"=== {trip_data.get('title', 'Travel Recap')}" + (f" — {sub} ===" if sub else " ===")
    lines.append("")
    lines.append(header)
    lines.append("=" * len(header))

    if not stops:
        lines.append("No stops detected for this year.")
        return "\n".join(lines)

    col_fmt = "{:<4} {:<23} {:<26} {:>9} {:<8} {:>6} {:<42}"
    lines.append(
        col_fmt.format("#", "Dates", "Location", f"Dist({unit_lbl})", "Mode", "Photos", "Hero Photo / Selection")
    )
    lines.append("-" * 124)

    for s in stops:
        start_d, end_d = s["start_date"][:10], s["end_date"][:10]
        date_span = start_d if start_d == end_d else f"{start_d}..{end_d}"
        loc = s["label"] + (" [HOME]" if s.get("is_home_base") else "")
        d_val, _ = format_distance(float(s["distance_from_prev_km"]), units)
        dist = "-" if s["index"] == 0 else f"{d_val:.1f}"
        mode = s["transport_mode"] or "start"
        if mode == "drive" and s.get("route_coords"):
            mode = "road"
        elif mode == "train" and s.get("route_coords"):
            mode = "rail"
        elif mode == "cruise" and s.get("route_coords"):
            mode = "cruise"
        if s.get("skip_photo") or not s.get("hero_photo_id"):
            hero = (
                "(map-only — photos disabled)"
                if (not trip_data.get("show_photos", True) and not s.get("is_home_base"))
                else "(no photo — home waypoint)"
            )
        else:
            short_id = str(s["hero_photo_id"])[:8]
            reason = s.get("hero_photo_reason") or ""
            hero = f"{short_id} ({reason})" if reason else short_id
        lines.append(col_fmt.format(s["index"] + 1, date_span, loc[:26], dist, mode, s["photo_count"], hero[:42]))

    lines.append("-" * 124)
    furthest = summary.get("furthest_stop", {})
    tot_disp, _ = format_distance(float(summary.get("total_km", 0)), units)
    fur_disp, _ = format_distance(float(furthest.get("distance_km", 0)), units)
    photo_stops_count = sum(1 for s in stops if not s.get("skip_photo") and s.get("hero_photo_id"))
    trains_part = f"Trains: {summary.get('total_trains', 0)}  |  " if summary.get("total_trains", 0) > 0 else ""
    cruises_part = f"Cruises: {summary.get('total_cruises', 0)}  |  " if summary.get("total_cruises", 0) > 0 else ""
    lines.append(
        f"Summary Stats:  Total Distance: {int(round(tot_disp)):,} {unit_lbl}  |  "
        f"Flights: {summary.get('total_flights', 0)}  |  "
        f"Roadtrips: {summary.get('total_drives', 0)}  |  "
        f"{trains_part}{cruises_part}"
        f"Unique Cities: {summary.get('unique_cities', 0)}  |  "
        f"Photo Stops: {photo_stops_count}  |  "
        f"Furthest: {furthest.get('city', 'N/A')} ({int(round(fur_disp)):,} {unit_lbl})"
    )
    lines.append("")
    return "\n".join(lines)


def upload_video_to_immich(video_path: Path, config: Config) -> Dict[str, Any]:
    """Opt-in upload of a rendered MP4 clip to Immich via POST /api/assets."""
    client = ImmichClient(
        base_url=config.immich_url,
        api_key=config.immich_api_key,
        bearer_token=config.immich_bearer_token,
    )
    print(f"[Upload] Uploading {video_path.name} ({video_path.stat().st_size / (1024 * 1024):.2f} MB) to {config.immich_url}...")
    result = client.upload_asset(video_path, year=config.year)
    print(f"[Upload] Success! Immich asset id={result.get('id', 'unknown')} (status={result.get('status', 'created')})")
    return result


def export_editable_itinerary(trip_data: Dict[str, Any], dest_path: Path) -> Path:
    editable_stops: List[Dict[str, Any]] = []
    for s in trip_data.get("stops", []):
        raw_mode = s.get("transport_mode")
        if s["index"] == 0:
            mode = "start"
        elif raw_mode == "drive":
            mode = "roadtrip"
        elif raw_mode == "train":
            mode = "train"
        else:
            mode = raw_mode or "flight"

        entry: Dict[str, Any] = {
            "label": s["label"],
            "start_date": s["start_date"][:10],
            "end_date": s["end_date"][:10],
            "mode": mode,
            "show_photo": not bool(s.get("skip_photo")),
            "lat": s["lat"],
            "lon": s["lon"],
        }
        if not s.get("skip_photo") and s.get("hero_photo_id"):
            entry["photo_id"] = ""
        editable_stops.append(entry)

    payload = {
        "title": trip_data.get("title", "2026 Travel Recap"),
        "subtitle": trip_data.get("subtitle", ""),
        "year": trip_data.get("year", 2026),
        "stops": editable_stops,
    }
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dest_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"[Stage 1] Exported editable itinerary to {dest_path}")
    return dest_path


CA_ADMIN1_TO_ABBR: Dict[str, str] = {
    "01": "AB",
    "02": "BC",
    "03": "MB",
    "04": "NB",
    "05": "NL",
    "07": "NS",
    "08": "ON",
    "09": "PE",
    "10": "QC",
    "11": "SK",
    "12": "YT",
    "13": "NT",
    "14": "NU",
}
_US_STATE_FOLDED_TO_ABBR: Dict[str, str] = {k.lower(): v.lower() for k, v in US_STATE_ABBR.items()}
_CA_PROV_FOLDED_TO_ABBR: Dict[str, str] = {k.lower(): v.lower() for k, v in CA_PROVINCE_ABBR.items()}


def _infer_cc_from_qualifier(qual: str) -> Optional[str]:
    """Return ISO country code if qualifier names a known country, US state, or CA province."""
    q = _fold_text(qual)
    if not q:
        return None
    if q in _COUNTRY_ALIASES_TO_CC:
        return _COUNTRY_ALIASES_TO_CC[q]
    if q.upper() in US_STATE_ABBR.values() or q in _US_STATE_FOLDED_TO_ABBR:
        return "US"
    if q.upper() in CA_PROVINCE_ABBR.values() or q in _CA_PROV_FOLDED_TO_ABBR:
        return "CA"
    for code, info in _get_geo_index()["countries"].items():
        if _fold_text(str(info.get("name") or "")) == q or _fold_text(_country_label(code)) == q:
            return code.upper()
    return None


def reverse_geocode_known_city_offline(lat: float, lon: float) -> Dict[str, Any]:
    """Return the nearest known offline GeoNames city for (lat, lon) without any network calls."""
    idx = _get_geo_index()
    cities = idx["cities"]
    c = _lookup_major_city_offline(lat, lon)
    if c is None:
        pt = np.array(_to_unit_xyz(lat, lon), dtype=np.float64)
        _, nearest_idx = idx["tree"].query(pt, k=1)
        c = cities[int(nearest_idx)]
    name = str(c.get("name") or "")
    cc = str(c.get("countrycode") or "").upper()
    adm1 = str(c.get("admin1code") or "").strip()
    map_loc = _format_geonames_label(name, cc, adm1)
    region = adm1 if cc == "US" else (_country_label(cc) if cc else "")
    dist_km = round(haversine_km(lat, lon, float(c["latitude"]), float(c["longitude"])), 1)
    return {
        "map_location": map_loc,
        "city": name,
        "region": region,
        "country_code": cc or "US",
        "lat": float(c["latitude"]),
        "lon": float(c["longitude"]),
        "tokens": _city_region_tokens(c),
        "distance_km": dist_km,
    }


def qualifier_conflicts_with_coords(label: str, lat: float, lon: float) -> Tuple[bool, str, str]:
    """Check whether any country/state qualifier in `label` conflicts with `(lat, lon)` offline.

    Returns `(has_conflict, conflicting_qualifier_raw, actual_pin_map_location)`.
    """
    raw_parts = [p.strip() for p in (label or "").split(",") if p.strip()]
    pin = reverse_geocode_known_city_offline(lat, lon)
    if len(raw_parts) < 2:
        return False, "", pin["map_location"]
    pin_cc = pin["country_code"].upper()
    for raw_q in raw_parts[1:]:
        inferred_cc = _infer_cc_from_qualifier(raw_q)
        if inferred_cc and inferred_cc != pin_cc:
            return True, raw_q, pin["map_location"]
    return False, "", pin["map_location"]


def resolve_known_city_offline(label: str, config: Optional[Config] = None) -> Optional[Dict[str, Any]]:
    """Strictly resolve `label` to a known offline GeoNames city (or configured home base).

    Supports English names, accents, Traditional/Simplified Chinese aliases, and prefix alias matches
    when qualifiers agree (e.g. '布鲁日, Belgium' -> 'Brugge, Belgium'). Returns None if unrecognized.
    """
    raw_parts = [p.strip() for p in (label or "").split(",") if p.strip()]
    target_city = _fold_text(raw_parts[0]) if raw_parts else ""
    target_qualifiers = [_fold_text(p) for p in raw_parts[1:]]
    if not target_city:
        return None

    if config is not None:
        for hb in config.home_bases:
            hb_parts = [p.strip() for p in hb.name.split(",") if p.strip()]
            hb_city = _fold_text(hb_parts[0]) if hb_parts else ""
            hb_full = _fold_text(hb.name)
            city_matches = (
                target_city == hb_city
                or f"{target_city} city" == hb_city
                or target_city == f"{hb_city} city"
            )
            matched_hb = False
            if _fold_text(label) == hb_full or (city_matches and not target_qualifiers):
                matched_hb = True
            elif city_matches and target_qualifiers:
                hb_quals = {_fold_text(p) for p in hb_parts[1:]}
                expanded_quals = {
                    _US_STATE_FOLDED_TO_ABBR.get(q, _CA_PROV_FOLDED_TO_ABBR.get(q, q))
                    for q in target_qualifiers
                }
                if expanded_quals & hb_quals:
                    matched_hb = True
            if matched_hb:
                pin = reverse_geocode_known_city_offline(hb.lat, hb.lon)
                return {
                    "lat": float(hb.lat),
                    "lon": float(hb.lon),
                    "map_location": hb.name,
                    "city": hb_parts[0] if hb_parts else hb.name,
                    "region": hb_parts[1] if len(hb_parts) > 1 else pin["region"],
                    "country_code": pin["country_code"],
                    "matched_via_alias": _fold_text(label) != hb_full,
                }

    cities = _get_geo_index()["cities"]
    sidx = _get_search_index()
    exact_map = sidx["exact"]

    def _quals_ok(c: Dict[str, Any]) -> bool:
        if not target_qualifiers:
            return True
        valid_tokens = _city_region_tokens(c)
        for q in target_qualifiers:
            q_norm = _US_STATE_FOLDED_TO_ABBR.get(q, _CA_PROV_FOLDED_TO_ABBR.get(q, q))
            if q not in valid_tokens and q_norm not in valid_tokens:
                return False
        return True

    candidate_names = [target_city]
    if not target_city.endswith(" city"):
        candidate_names.append(f"{target_city} city")

    best_match: Optional[Dict[str, Any]] = None
    best_pop = -1
    matched_via_alias = False

    # Pass 1: Exact name or exact alternate-name match
    for cand_name in candidate_names:
        for city_idx, _, is_primary in exact_map.get(cand_name, ()):
            c = cities[city_idx]
            if not _quals_ok(c):
                continue
            pop = int(c.get("population") or 0)
            if pop > best_pop:
                best_pop = pop
                best_match = c
                matched_via_alias = not is_primary
        if best_match is not None:
            break

    # Pass 2: Safe prefix match on alternate names (e.g. '布鲁日, Belgium' -> '布鲁日历史中心' / Brugge)
    if best_match is None:
        min_prefix = 2 if _has_non_ascii(target_city) else 4
        if len(target_city) >= min_prefix and (target_qualifiers or _has_non_ascii(target_city)):
            for city_idx, _, alts in sidx["entries"]:
                c = cities[city_idx]
                if not _quals_ok(c):
                    continue
                if any(alt_f.startswith(target_city) for alt_f, _ in alts):
                    pop = int(c.get("population") or 0)
                    if pop > best_pop:
                        best_pop = pop
                        best_match = c
                        matched_via_alias = True

    if best_match is None:
        return None

    name = str(best_match.get("name") or "")
    cc = str(best_match.get("countrycode") or "").upper()
    adm1 = str(best_match.get("admin1code") or "").strip()
    canonical = _format_geonames_label(name, cc, adm1)
    region = adm1 if cc == "US" else (_country_label(cc) if cc else "")
    return {
        "lat": float(best_match["latitude"]),
        "lon": float(best_match["longitude"]),
        "map_location": canonical,
        "city": name,
        "region": region,
        "country_code": cc or "US",
        "matched_via_alias": matched_via_alias or (_fold_text(label) != _fold_text(canonical)),
    }


def _resolve_stop_coords(
    label: str, lat: Optional[float], lon: Optional[float], config: Config
) -> Tuple[float, float, str, str, str]:
    resolved_cc: Optional[str] = None
    if lat is None or lon is None:
        hit = resolve_known_city_offline(label, config)
        if hit is None:
            raise ValueError(
                f"Location '{label}' did not match a known offline city. "
                "Please pick a nearby city from the Map Location dropdown, or enter explicit lat/lon."
            )
        lat = hit["lat"]
        lon = hit["lon"]
        resolved_cc = hit["country_code"]

    parts = [p.strip() for p in label.split(",")]
    city = parts[0]
    region = parts[1] if len(parts) > 1 else ""
    cc = resolved_cc or "US"
    if not resolved_cc and len(parts) >= 2:
        inferred = _infer_cc_from_qualifier(parts[-1]) or _infer_cc_from_qualifier(region)
        if inferred:
            cc = inferred
    return float(lat), float(lon), city, region, cc


def build_trip_data_from_itinerary(
    itinerary_path: Path,
    points: Sequence[PhotoPoint],
    config: Config,
    title_override: Optional[str] = None,
) -> Dict[str, Any]:
    raw = json.loads(itinerary_path.read_text(encoding="utf-8"))
    raw_stops = raw.get("stops") or []
    if not raw_stops:
        raise ValueError(f"No stops found in {itinerary_path}.")

    sorted_all = sorted(points, key=lambda p: (p.timestamp, p.id))
    stops: List[Dict[str, Any]] = []

    for idx, item in enumerate(raw_stops):
        label = str(item["label"]).strip()
        lat, lon, city, region, cc = _resolve_stop_coords(label, item.get("lat"), item.get("lon"), config)
        start_str = str(item["start_date"]).strip()
        end_str = str(item.get("end_date") or start_str).strip()
        start_dt = parse_iso_timestamp(start_str + ("T00:00:00Z" if "T" not in start_str else ""))
        end_dt = parse_iso_timestamp(end_str + ("T23:59:59Z" if "T" not in end_str else ""))

        raw_mode = str(item.get("mode") or "").strip().lower()
        if idx == 0:
            dist_prev = 0.0
            transport_mode: Optional[str] = None
            corridor_waypoints: List[Tuple[float, float]] = []
        else:
            prev_stop = stops[-1]
            dist_prev = round(haversine_km(prev_stop["lat"], prev_stop["lon"], lat, lon), 1)
            if raw_mode in {"roadtrip", "road", "drive"}:
                transport_mode = "drive"
            elif raw_mode in {"train", "rail", "hsr", "high_speed_rail", "bullet_train"}:
                transport_mode = "train"
            elif raw_mode in {"cruise", "ship", "boat", "ferry", "sea"}:
                transport_mode = "cruise"
            elif raw_mode == "flight":
                transport_mode = "flight"
            else:
                transport_mode = "flight" if dist_prev > config.flight_threshold_km else "drive"

            corridor_waypoints = []
            prev_end = parse_iso_timestamp(prev_stop["end_date"])
            if transport_mode == "drive" and dist_prev <= 1400.0:
                corridor_waypoints = _find_corridor_waypoints(
                    sorted_all, prev_end, start_dt, prev_stop["lat"], prev_stop["lon"], lat, lon, dist_prev
                )
            elif transport_mode == "train" and dist_prev <= 2500.0:
                _, rail_wps = _detect_high_speed_rail(
                    sorted_all, prev_end, start_dt, None, None, prev_stop["lat"], prev_stop["lon"], lat, lon, dist_prev
                )
                corridor_waypoints = rail_wps

        win_start = start_dt - timedelta(hours=12)
        win_end = end_dt + timedelta(hours=12)
        matched_pts = [
            p for p in sorted_all
            if win_start <= p.timestamp <= win_end and haversine_km(lat, lon, p.lat, p.lon) <= 45.0
        ]
        if not matched_pts:
            matched_pts = [
                p for p in sorted_all
                if win_start <= p.timestamp <= win_end and haversine_km(lat, lon, p.lat, p.lon) <= 95.0
            ]

        show_photo = bool(item.get("show_photo", idx > 0)) and config.show_photos
        pinned_id = str(item.get("photo_id") or "").strip() if config.show_photos else ""
        skip_photo = not show_photo
        is_home = bool(
            config.home_bases
            and haversine_km(lat, lon, config.home_bases[0].lat, config.home_bases[0].lon) <= config.home_bases[0].radius_km
        )

        if skip_photo:
            hero_id, hero_fav, hero_candidates = None, False, []
            hero_reason = "photos disabled" if not config.show_photos else "skipped"
        elif pinned_id:
            hero_id, hero_fav, hero_reason, hero_candidates = pinned_id, True, "pinned by user", [pinned_id]
        elif matched_pts:
            fb = select_hero_photo(RawCluster(points=matched_pts))
            hero_id, hero_fav, hero_reason, hero_candidates = fb.id, fb.is_favorite, "matched", [fb.id]
        else:
            hero_id, hero_fav, hero_reason, hero_candidates = None, False, "no photos in date window", []

        stops.append(
            {
                "uid": uuid.uuid4().hex[:10],
                "index": idx,
                "label": label,
                "city": city,
                "region": region,
                "country_code": cc,
                "lat": round(lat, 5),
                "lon": round(lon, 5),
                "start_date": start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "end_date": end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "photo_count": len(matched_pts),
                "is_home_base": is_home,
                "skip_photo": skip_photo,
                "pinned_photo": bool(pinned_id),
                "hero_photo_id": hero_id,
                "hero_photo_favorite": hero_fav,
                "hero_photo_path": "",
                "hero_photo_reason": hero_reason,
                "hero_candidates": hero_candidates,
                "cluster_asset_ids": [p.id for p in matched_pts],
                "distance_from_prev_km": dist_prev,
                "transport_mode": transport_mode,
                "corridor_waypoints": [list(w) for w in corridor_waypoints],
                "route_coords": None,
            }
        )

    return _finalize_trip_dict(
        title=str(title_override or raw.get("title") or config.title_text),
        subtitle=str(raw.get("subtitle") if "subtitle" in raw else config.subtitle_text),
        year=int(raw.get("year") or config.year),
        config=config,
        stops=stops,
        home_bases=config.home_bases,
    )


def build_provider(config: Config) -> PhotoProvider:
    """Instantiate the configured PhotoProvider (LocalFolder, Immich, or Demo)."""
    if config.source == "demo":
        return DemoProvider()
    if config.source == "local":
        if config.local_folder is None:
            raise ValueError(
                "No local photo folder configured. Pass --folder /path/to/photos or set LOCAL_PHOTO_FOLDER in .env."
            )
        return LocalFolderProvider(
            folder=config.local_folder,
            cache_path=config.data_dir / ".local_exif_cache.json",
        )
    if config.source == "immich":
        return ImmichProvider(
            base_url=config.immich_url,
            api_key=config.immich_api_key,
            bearer_token=config.immich_bearer_token,
            include_partners=config.include_partners,
            cache_path=config.data_dir / ".asset_meta_cache.json",
        )
    raise ValueError(f"Unsupported photo source: {config.source}")


def run_stage1(
    config: Config,
    dry_run: bool = False,
    preview_photos: bool = False,
    itinerary_path: Optional[Path] = None,
    export_itinerary_path: Optional[Path] = None,
    title_override: Optional[str] = None,
    provider: Optional[PhotoProvider] = None,
    progress_cb: Optional[Callable[[str, float], None]] = None,
    out_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run Stage 1 with any PhotoProvider and write data/trip_data.json."""
    config.ensure_dirs()
    prov = provider or build_provider(config)
    points = prov.fetch_points(config.year, progress_cb=progress_cb)

    if progress_cb:
        progress_cb("Clustering trips & resolving cities...", 0.52)

    if itinerary_path is not None:
        print(f"[Stage 1] Using itinerary: {itinerary_path}")
        trip_data = build_trip_data_from_itinerary(itinerary_path, points, config, title_override=title_override)
    else:
        trip_data = build_trip_data(points, config)

    if config.show_photos:
        if progress_cb:
            progress_cb("Selecting destination highlight photos...", 0.65)
        enrich_smart_hero_photos(trip_data, config, prov)
        if config.gpu_photo_ranking and (not dry_run or preview_photos):
            if progress_cb:
                progress_cb("Scoring photo finalists on GPU...", 0.74)
            rank_shortlist_on_gpu(trip_data, config, prov)
    else:
        print("[Stage 1] Map-only mode (--no-photos): skipping photo selection & thumbnails.")

    if progress_cb:
        progress_cb("Computing road & rail route corridors...", 0.82)
    enrich_road_routes(trip_data, config)

    if export_itinerary_path is not None:
        export_editable_itinerary(trip_data, export_itinerary_path)

    if not config.show_photos:
        if not dry_run:
            for old in config.photos_dir.glob("*.jpg"):
                old.unlink(missing_ok=True)
    elif not dry_run or preview_photos:
        if progress_cb:
            progress_cb("Exporting hero thumbnails...", 0.90)
        download_hero_photos(trip_data, config, prov)
        generate_hero_contact_sheet(trip_data, config)

    if out_context is not None:
        out_context["provider"] = prov
        out_context["points"] = points
        out_context["raw_stops"] = trip_data.get("stops", [])

    clean_data = dict(trip_data)
    clean_data["stops"] = [
        {
            k: v
            for k, v in s.items()
            if k not in {"cluster_asset_ids", "shortlist_candidates", "pinned_photo"}
        }
        for s in trip_data.get("stops", [])
    ]

    config.trip_data_path.write_text(json.dumps(clean_data, indent=2), encoding="utf-8")
    print(f"[Stage 1] Wrote itinerary JSON to {config.trip_data_path}")
    print(format_itinerary_table(clean_data))
    if progress_cb:
        progress_cb("Itinerary ready", 1.0)
    return clean_data
