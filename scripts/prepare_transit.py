"""Ankara ve İstanbul toplu taşıma durak ve hat güzergahları.

Önce data.ibb.gov.tr ve acikveri.ankara.bel.tr CKAN package_search
sonuçlarındaki GeoJSON/CSV kaynaklarını indirir. Portalda dosya yoksa
veya geometri taşımıyorsa eksik katmanı OpenStreetMap Overpass API ile
doldurur. Çıktılar EPSG:4326 GeoParquet'tir. Veritabanı yoktur.
"""

from __future__ import annotations

import json
import re
import time
import unicodedata
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pyarrow.parquet as pq
import requests
import shapely
from shapely.geometry import LineString, MultiLineString, Point, shape

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
RAW_DIR = DATA_DIR / "transit_raw"
HEADERS = {"User-Agent": "mymap-transit-etl/1.0 (local research; contact: local)"}

# batı, güney, doğu, kuzey — önceki ETL ile aynı yerleşim kutuları
BBOXES = {
    "istanbul": (28.20, 40.80, 29.65, 41.40),
    "ankara": (32.50, 39.75, 33.05, 40.12),
}
PORTALS = {
    "istanbul": "https://data.ibb.gov.tr",
    "ankara": "https://acikveri.ankara.bel.tr",
}
SEARCHES = {
    "istanbul": ["iett", "durak", "güzergah", "raylı", "marmaray", "tramvay", "metro"],
    "ankara": ["ego", "durak", "güzergah", "hat", "ankaray", "başkentray", "metro", "banliyö"],
}
OVERPASS_ENDPOINTS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.openstreetmap.fr/api/interpreter",
)
SKIP_WORDS = (
    "personel",
    "duyuru",
    "enerji",
    "yolcu",
    "saatlik",
    "fiyat",
    "asansor",
    "asansör",
    "taksi",
    "minibus",
    "minibüs",
    "dolmus",
    "dolmuş",
    "deniz",
    "web servis",
    "web-servis",
    "hourly",
)


def fold(value: object) -> str:
    text = "" if value is None else str(value)
    text = unicodedata.normalize("NFKD", text.casefold())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return text.replace("ı", "i")


def classify_mode(*parts: object) -> str:
    text = " ".join(fold(part) for part in parts if part is not None)
    if "metrobus" in text:
        return "metrobus"
    if any(token in text for token in ("banliyo", "marmaray", "baskentray")):
        return "banliyo"
    if "tramvay" in text or re.search(r"\btram\b", text):
        return "tramvay"
    if "funikuler" in text or "teleferik" in text:
        return "funikuler"
    if "metro" in text or "ankaray" in text or "hafif ray" in text:
        return "metro"
    if any(token in text for token in ("otobus", "iett", "ego", "bus")):
        return "otobus"
    return "diger"


def is_operating(value: object) -> bool:
    text = fold(value)
    if not text:
        return True
    return not any(token in text for token in ("insaat", "planlan", "projelendir"))


def municipal_mode(source_name: str, props: dict) -> str:
    source = fold(source_name)
    if "rayli" in source or "istasyon-nokta" in source or "istasyon_poi" in source:
        return classify_mode(props.get("HAT_TURU"), props.get("PROJE_TURU"))
    code = fold(props.get("HAT_KODU"))
    if re.fullmatch(r"34[a-z]{0,3}", code or ""):
        return "metrobus"
    return "otobus"


def is_active_flag(value: object) -> bool:
    text = fold(value).strip()
    if text in {"", "nan", "none"}:
        return True
    return text in {"1", "1.0", "true", "aktif", "acik"}


def ckan_search(base_url: str, query: str) -> list[dict]:
    response = requests.get(
        f"{base_url}/api/3/action/package_search",
        params={"q": query, "rows": 100},
        headers=HEADERS,
        timeout=60,
    )
    response.raise_for_status()
    payload = response.json()
    if not payload.get("success"):
        raise RuntimeError(f"CKAN success=false: {base_url} q={query}")
    return payload.get("result", {}).get("results", [])


def discover(city: str) -> list[dict]:
    base_url = PORTALS[city]
    print(f"  CKAN: {base_url}/api/3/action/package_search")
    packages: dict[str, dict] = {}
    try:
        for query in SEARCHES[city]:
            for package in ckan_search(base_url, query):
                packages[package.get("id") or package.get("name")] = package
    except requests.RequestException as exc:
        print(f"  CKAN erişilemedi ({type(exc).__name__}: {exc})")
        return []
    selected = []
    for package in packages.values():
        blob = " ".join(
            [
                package.get("name") or "",
                package.get("title") or "",
                package.get("notes") or "",
            ]
        )
        if any(word in fold(blob) for word in SKIP_WORDS):
            continue
        for resource in package.get("resources") or []:
            name = " ".join(
                [
                    blob,
                    resource.get("name") or "",
                    resource.get("description") or "",
                    resource.get("url") or "",
                ]
            )
            folded = fold(name)
            if any(word in folded for word in SKIP_WORDS):
                continue
            url = resource.get("url") or ""
            fmt = fold(resource.get("format"))
            is_geojson = "geojson" in fmt or url.lower().endswith(".geojson")
            is_stop_csv = fmt == "csv" and "stop" in folded and "stop_time" not in folded
            if not is_geojson and not is_stop_csv:
                continue
            if "alan" in folded and "istasyon" in folded:
                continue
            is_stop = any(token in folded for token in ("durak", "istasyon", "stop"))
            is_route = any(token in folded for token in ("guzergah", "hat", "route"))
            if not is_stop and not is_route:
                continue
            selected.append(
                {
                    "city": city,
                    "package": package.get("name"),
                    "title": package.get("title"),
                    "resource": resource.get("name"),
                    "format": "geojson" if is_geojson else "csv",
                    "role_hint": "durak" if is_stop and not is_route else "hat",
                    "url": url,
                }
            )
    unique = []
    seen_urls = set()
    for item in selected:
        if item["url"] in seen_urls:
            continue
        seen_urls.add(item["url"])
        unique.append(item)
    unique.sort(key=lambda item: item["format"] != "geojson")
    for item in unique:
        print(f"  kaynak: {item['format']:7} {item['role_hint']:6} {item['package']} / {item['resource']}")
    if not unique:
        print("  uygun GeoJSON/CSV bulunamadı")
    return unique


def download(item: dict) -> Path:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    suffix = ".geojson" if item["format"] == "geojson" else ".csv"
    safe = re.sub(r"[^a-z0-9]+", "-", fold(item["package"]))[:80]
    dest = RAW_DIR / f"{item['city']}__{safe}{suffix}"
    if dest.exists() and dest.stat().st_size > 1000:
        print(f"  dosya duruyor: {dest.name} ({dest.stat().st_size / 1024**2:.1f} MB)")
        return dest
    print(f"  indiriliyor: {item['url']}")
    temporary = dest.with_suffix(dest.suffix + ".part")
    with requests.get(item["url"], headers=HEADERS, stream=True, timeout=180) as response:
        response.raise_for_status()
        with temporary.open("wb") as handle:
            for chunk in response.iter_content(1024 * 256):
                if chunk:
                    handle.write(chunk)
    temporary.replace(dest)
    print(f"  kaydedildi: {dest.name} ({dest.stat().st_size / 1024**2:.1f} MB)")
    return dest


def record_from_feature(city: str, feature: dict, source_name: str) -> dict | None:
    props = feature.get("properties") or {}
    try:
        geom = shape(feature["geometry"])
    except Exception:
        return None
    geom = clean_geometry(geom)
    if geom is None or geom.is_empty:
        return None
    stage = props.get("PROJE_ASAMA") or props.get("DURUM") or props.get("DURUMU")
    if "PROJE_ASAMA" in props and not is_operating(props.get("PROJE_ASAMA")):
        return None
    if not is_active_flag(props.get("DURUM", props.get("DURUMU"))):
        return None
    name = (
        props.get("ADI")
        or props.get("ISTASYON")
        or props.get("HAT_ADI")
        or props.get("GUZERGAH_ADI")
        or props.get("PROJE_ADI")
        or props.get("PROJE_AD_KISA")
    )
    code = (
        props.get("DURAK_KODU")
        or props.get("HAT_KODU")
        or props.get("GUZERGAH_KODU")
        or props.get("ID")
        or props.get("id")
    )
    mode = municipal_mode(source_name, props)
    if geom.geom_type in {"Polygon", "MultiPolygon", "MultiPoint"}:
        geom = geom.centroid
    return {
        "sehir": city,
        "ad": None if name is None else str(name).strip(),
        "kod": None if code is None else str(code).strip(),
        "mod": mode,
        "yon": None if props.get("YON") is None else str(props.get("YON")),
        "asama": None if stage is None else str(stage),
        "kaynak": "ckan",
        "kaynak_dosya": source_name,
        "geometry": geom,
    }


def load_geojson(city: str, path: Path) -> gpd.GeoDataFrame:
    print(f"  okunuyor: {path.name}")
    with path.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    features = payload.get("features", []) if isinstance(payload, dict) else payload
    rows = []
    for index, feature in enumerate(features, start=1):
        if not isinstance(feature, dict) or not feature.get("geometry"):
            continue
        row = record_from_feature(city, feature, path.name)
        if row is not None:
            rows.append(row)
        if index % 50000 == 0:
            print(f"    {index:,} feature tarandı")
    del payload, features
    if not rows:
        return gpd.GeoDataFrame(
            columns=["sehir", "ad", "kod", "mod", "yon", "asama", "kaynak", "kaynak_dosya", "geometry"],
            geometry="geometry",
            crs=4326,
        )
    frame = gpd.GeoDataFrame(rows, geometry="geometry", crs=4326)
    print(f"  {path.name}: {len(frame):,} geometri")
    return frame


def load_stop_csv(city: str, path: Path) -> gpd.GeoDataFrame:
    table = pd.read_csv(path)
    columns = {fold(column): column for column in table.columns}
    lat_col = columns.get("stop_lat") or columns.get("lat") or columns.get("enlem")
    lon_col = columns.get("stop_lon") or columns.get("lon") or columns.get("boylam")
    if not lat_col or not lon_col:
        print(f"  CSV koordinatsız, atlandı: {path.name}")
        return gpd.GeoDataFrame(geometry=[], crs=4326)
    name_col = columns.get("stop_name") or columns.get("adi") or columns.get("ad")
    id_col = columns.get("stop_id") or columns.get("kod")
    frame = gpd.GeoDataFrame(
        {
            "sehir": city,
            "ad": table[name_col].astype(str) if name_col else None,
            "kod": table[id_col].astype(str) if id_col else None,
            "mod": "otobus",
            "yon": None,
            "asama": None,
            "kaynak": "ckan",
            "kaynak_dosya": path.name,
            "geometry": [
                Point(float(lon), float(lat))
                for lon, lat in zip(table[lon_col], table[lat_col])
            ],
        },
        geometry="geometry",
        crs=4326,
    )
    print(f"  {path.name}: {len(frame):,} CSV durak")
    return frame


def split_roles(frame: gpd.GeoDataFrame) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
    if frame.empty:
        empty = frame.copy()
        return empty, empty
    kinds = frame.geometry.geom_type
    stops = frame.loc[kinds.isin(["Point", "MultiPoint"])].copy()
    routes = frame.loc[kinds.isin(["LineString", "MultiLineString"])].copy()
    return stops, routes


def overpass(query: str, cache_key: str) -> dict:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    cache = RAW_DIR / f"overpass_{cache_key}.json"
    if cache.exists() and cache.stat().st_size > 200:
        print(f"  Overpass önbellek: {cache.name}")
        return json.loads(cache.read_text(encoding="utf-8"))
    last_error: Exception | None = None
    for endpoint in OVERPASS_ENDPOINTS:
        for retry in range(3):
            print(f"  Overpass: {endpoint} deneme {retry + 1}")
            try:
                response = requests.post(
                    endpoint,
                    data={"data": query},
                    headers=HEADERS,
                    timeout=150,
                )
            except requests.RequestException as exc:
                last_error = exc
                print(f"  Overpass hata: {exc}")
                time.sleep(15)
                continue
            if response.status_code == 200:
                cache.write_bytes(response.content)
                time.sleep(10)
                return response.json()
            print(f"  Overpass HTTP {response.status_code}")
            last_error = RuntimeError(response.text[:300])
            if response.status_code in {429, 502, 503, 504} and retry < 2:
                time.sleep(30)
                continue
            break
    raise RuntimeError(f"Overpass yanıt vermedi ({cache_key}): {last_error}")


def osm_stop_mode(tags: dict) -> str:
    hinted = classify_mode(
        tags.get("name"),
        tags.get("network"),
        tags.get("operator"),
        tags.get("station"),
        tags.get("ref"),
    )
    if hinted != "diger":
        return hinted
    if tags.get("highway") == "bus_stop" or tags.get("bus") == "yes":
        return "otobus"
    if tags.get("subway") == "yes" or tags.get("station") == "subway":
        return "metro"
    if tags.get("tram") == "yes" or tags.get("station") == "tram":
        return "tramvay"
    if tags.get("light_rail") == "yes" or tags.get("station") == "light_rail":
        return "metro"
    if tags.get("train") == "yes" or tags.get("station") in {"train", "halt"}:
        return "banliyo"
    if tags.get("railway") == "station":
        return "banliyo"
    return "diger"


def osm_route_mode(tags: dict) -> str:
    hinted = classify_mode(tags.get("name"), tags.get("ref"), tags.get("network"), tags.get("operator"))
    route = tags.get("route")
    if hinted == "metrobus":
        return hinted
    if route == "bus":
        return "otobus"
    if route in {"subway", "light_rail"}:
        return "metro"
    if route == "tram":
        return "tramvay"
    if route == "train":
        return "banliyo"
    return hinted


def keep_local_train(tags: dict) -> bool:
    if tags.get("route") != "train":
        return True
    text = fold(" ".join(str(tags.get(key) or "") for key in ("name", "ref", "network", "operator")))
    return any(token in text for token in ("baskentray", "marmaray", "banliyo", "bolgesel"))


def clean_geometry(geom):
    def inside(x: float, y: float) -> bool:
        return 25 <= x <= 46 and 35 <= y <= 43

    if geom.geom_type == "Point":
        return geom if inside(geom.x, geom.y) else None
    if geom.geom_type == "LineString":
        coords = [point for point in geom.coords if inside(point[0], point[1])]
        return LineString(coords) if len(coords) >= 2 else None
    if geom.geom_type == "MultiLineString":
        parts = []
        for line in geom.geoms:
            coords = [point for point in line.coords if inside(point[0], point[1])]
            if len(coords) >= 2:
                parts.append(coords)
        if not parts:
            return None
        if len(parts) == 1:
            return LineString(parts[0])
        return MultiLineString(parts)
    return geom


def relation_lines(element: dict) -> MultiLineString | LineString | None:
    lines = []
    for member in element.get("members") or []:
        if member.get("type") != "way":
            continue
        role = fold(member.get("role"))
        if "platform" in role or role.startswith("stop"):
            continue
        coords = [
            (point["lon"], point["lat"])
            for point in member.get("geometry") or []
            if "lon" in point and "lat" in point
        ]
        if len(coords) >= 2:
            lines.append(coords)
    if not lines:
        return None
    if len(lines) == 1:
        return LineString(lines[0])
    return MultiLineString(lines)


def fetch_osm(city: str, stops: bool, routes: bool) -> tuple[list[dict], list[dict]]:
    west, south, east, north = BBOXES[city]
    box = f"{south},{west},{north},{east}"
    stop_rows: list[dict] = []
    route_rows: list[dict] = []
    if stops:
        stop_queries = {
            "bus_stop": f'[out:json][timeout:120];node["highway"="bus_stop"]({box});out geom;',
            "station": f'[out:json][timeout:90];node["railway"="station"]({box});out geom;',
            "platform": (
                f'[out:json][timeout:120];(node["public_transport"="platform"]({box});'
                f'way["public_transport"="platform"]({box}););out geom;'
            ),
        }
        for key, query in stop_queries.items():
            payload = overpass(query, f"{city}_{key}")
            for element in payload.get("elements") or []:
                tags = element.get("tags") or {}
                if element["type"] == "node" and "lat" in element:
                    geom = Point(element["lon"], element["lat"])
                elif element["type"] == "way":
                    coords = [
                        (point["lon"], point["lat"])
                        for point in element.get("geometry") or []
                        if "lon" in point
                    ]
                    if len(coords) < 2:
                        continue
                    geom = LineString(coords).centroid
                else:
                    continue
                stop_rows.append(
                    {
                        "sehir": city,
                        "ad": tags.get("name"),
                        "kod": tags.get("ref") or str(element.get("id")),
                        "mod": osm_stop_mode(tags),
                        "yon": None,
                        "asama": "osm",
                        "kaynak": "overpass",
                        "kaynak_dosya": "overpass-stops",
                        "geometry": geom,
                    }
                )
        print(f"  OSM durak: {len(stop_rows):,}")
    if routes:
        route_queries = {
            "route_bus": f'[out:json][timeout:180];relation["route"="bus"]({box});out geom;',
            "route_rail": (
                f'[out:json][timeout:120];relation["route"~"^(subway|tram|light_rail|train)$"]({box});out geom;'
            ),
        }
        elements = []
        for key, query in route_queries.items():
            payload = overpass(query, f"{city}_{key}")
            elements.extend(payload.get("elements") or [])
        for element in elements:
            if element.get("type") != "relation":
                continue
            tags = element.get("tags") or {}
            if not keep_local_train(tags):
                continue
            geom = clean_geometry(relation_lines(element))
            if geom is None:
                continue
            route_rows.append(
                {
                    "sehir": city,
                    "ad": tags.get("name") or tags.get("ref"),
                    "kod": tags.get("ref") or str(element.get("id")),
                    "mod": osm_route_mode(tags),
                    "yon": tags.get("from") and f"{tags.get('from')} -> {tags.get('to')}",
                    "asama": "osm",
                    "kaynak": "overpass",
                    "kaynak_dosya": "overpass-routes",
                    "geometry": geom,
                }
            )
        print(f"  OSM hat: {len(route_rows):,}")
    return stop_rows, route_rows


def frames_from_rows(rows: list[dict]) -> gpd.GeoDataFrame:
    if not rows:
        return gpd.GeoDataFrame(
            columns=["sehir", "ad", "kod", "mod", "yon", "asama", "kaynak", "kaynak_dosya", "geometry"],
            geometry="geometry",
            crs=4326,
        )
    return gpd.GeoDataFrame(rows, geometry="geometry", crs=4326)


def to_epsg4326(frame: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    if frame.empty:
        return frame.set_crs(4326)
    if frame.crs is None:
        frame = frame.set_crs(4326)
    elif frame.crs.to_epsg() != 4326:
        frame = frame.to_crs(4326)
    minx, miny, maxx, maxy = frame.total_bounds
    if minx < -180 or maxx > 180 or miny < -90 or maxy > 90:
        raise RuntimeError(f"Koordinatlar WGS84 dışında: {frame.total_bounds}")
    print(
        f"  EPSG:4326 sınır "
        f"(batı {minx:.4f}, güney {miny:.4f}, doğu {maxx:.4f}, kuzey {maxy:.4f})"
    )
    return frame


def dedupe_stops(frame: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    if frame.empty:
        return frame
    work = frame.copy()
    work["_key"] = [
        f"{row.mod}|{round(row.geometry.x, 4)}|{round(row.geometry.y, 4)}|{fold(row.ad)}"
        for row in work.itertuples()
    ]
    work = work.drop_duplicates("_key").drop(columns="_key")
    return work


def dedupe_routes(frame: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    if frame.empty:
        return frame
    work = frame.copy()
    work["_wkb"] = shapely.to_wkb(work.geometry)
    work = work.drop_duplicates(["kod", "yon", "_wkb"]).drop(columns="_wkb")
    return work
    if frame.empty:
        return frame
    work = frame.copy()
    work["_key"] = [
        f"{row.mod}|{round(row.geometry.x, 4)}|{round(row.geometry.y, 4)}|{fold(row.ad)}"
        for row in work.itertuples()
    ]
    work = work.drop_duplicates("_key").drop(columns="_key")
    return work


def concat_frames(frames: list[gpd.GeoDataFrame]) -> gpd.GeoDataFrame:
    ready = [frame for frame in frames if frame is not None and not frame.empty]
    if not ready:
        return frames_from_rows([])
    return pd.concat(ready, ignore_index=True).pipe(gpd.GeoDataFrame, geometry="geometry", crs=4326)


def assert_epsg4326(path: Path) -> None:
    schema = pq.read_schema(path)
    raw = (schema.metadata or {}).get(b"geo")
    if raw is None:
        raise RuntimeError(f"GeoParquet metadata yok: {path.name}")
    crs_meta = json.loads(raw).get("columns", {}).get("geometry", {}).get("crs")
    from pyproj import CRS

    code = CRS.from_user_input(crs_meta).to_epsg() if crs_meta is not None else None
    if code != 4326:
        raise RuntimeError(f"{path.name} CRS EPSG:{code}")
    parquet_file = pq.ParquetFile(path)
    try:
        batch = next(parquet_file.iter_batches(batch_size=1, columns=["geometry"]))
    except StopIteration:
        return
    if batch.num_rows == 0:
        return
    minx, miny, maxx, maxy = shapely.from_wkb(batch.column("geometry")[0].as_py()).bounds
    if not (-180 <= minx <= maxx <= 180 and -90 <= miny <= maxy <= 90):
        raise RuntimeError(f"{path.name} geometri WGS84 dışında")


def write_output(frame: gpd.GeoDataFrame, path: Path) -> None:
    frame = to_epsg4326(frame)
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(path)
    assert_epsg4326(path)
    counts = frame["mod"].value_counts().to_dict() if not frame.empty else {}
    detail = ", ".join(f"{key} {value:,}" for key, value in sorted(counts.items()))
    unique_codes = frame["kod"].nunique(dropna=True) if not frame.empty else 0
    print(f"  yazıldı: {path.name}  kayıt {len(frame):,}  kod {unique_codes:,}  [{detail}]")


def city_pipeline(city: str) -> None:
    print()
    print(f"=== {city} ===")
    resources = discover(city)
    stop_frames = []
    route_frames = []
    geojson_stops = False
    for item in resources:
        path = download(item)
        if item["format"] == "csv":
            if geojson_stops:
                print(f"  CSV durak atlandı, GeoJSON var: {path.name}")
                continue
            stop_frames.append(load_stop_csv(city, path))
            continue
        loaded = load_geojson(city, path)
        stops, routes = split_roles(loaded)
        if not stops.empty:
            geojson_stops = True
            stop_frames.append(stops)
        if not routes.empty:
            route_frames.append(routes)
    stops = dedupe_stops(concat_frames(stop_frames))
    routes = dedupe_routes(concat_frames(route_frames))
    need_stops = stops.empty
    need_routes = routes.empty
    if need_stops or need_routes:
        print(
            "  eksik katman Overpass ile tamamlanıyor: "
            f"durak={need_stops} hat={need_routes}"
        )
        osm_stops, osm_routes = fetch_osm(city, need_stops, need_routes)
        if need_stops:
            stops = dedupe_stops(frames_from_rows(osm_stops))
        if need_routes:
            routes = dedupe_routes(frames_from_rows(osm_routes))
    else:
        print("  belediye GeoJSON durak ve hat geometrisini karşılıyor")
    write_output(stops, DATA_DIR / f"{city}_duraklar.parquet")
    write_output(routes, DATA_DIR / f"{city}_hatlar.parquet")


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    print("Toplu taşıma durak ve hat indiriliyor")
    print("Kutular (batı, güney, doğu, kuzey):")
    for city, bbox in BBOXES.items():
        print(f"  {city}: {bbox[0]:.2f},{bbox[1]:.2f},{bbox[2]:.2f},{bbox[3]:.2f}")
    for city in ("istanbul", "ankara"):
        city_pipeline(city)
    print()
    print("Özet")
    header = f"{'Dosya':<32} {'Kayıt':>10} {'MB':>8}"
    print(header)
    print("-" * len(header))
    for name in (
        "ankara_duraklar.parquet",
        "ankara_hatlar.parquet",
        "istanbul_duraklar.parquet",
        "istanbul_hatlar.parquet",
    ):
        path = DATA_DIR / name
        modes = pq.read_table(path, columns=["mod"]).column("mod").to_pylist()
        print(f"{name:<32} {len(modes):>10,} {path.stat().st_size / 1024**2:>8.1f}")
        counts = pd.Series(modes).value_counts()
        for mode, count in counts.items():
            print(f"  {mode}: {count:,}")


if __name__ == "__main__":
    main()
