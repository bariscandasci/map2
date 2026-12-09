"""Resmi GTFS paketleriyle Ankara ve İstanbul durak/hat dosyalarını tamamla.

Sıra:
1. acikveri.ankara.bel.tr, olmazsa Transitland ve Mobility Database.
2. stops, routes, shapes (yoksa trips + stop_times) ayrıştırma.
3. Kod veya 15 metreden yakın kayıtları ele, eksikleri parquet'e ekle.
4. Önceki ve sonraki kayıt sayılarını yaz.
"""

from __future__ import annotations

import io
import json
import os
import re
import zipfile
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import requests
import shapely
from shapely.geometry import LineString, Point

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
GTFS_DIR = DATA / "gtfs"
HEADERS = {"User-Agent": "mymap-gtfs-update/1.0 (local research)"}
MDB_RAW = (
    "https://raw.githubusercontent.com/MobilityData/mobility-database-catalogs/main/"
)
ATLAS_TREE = "https://api.github.com/repos/transitland/transitland-atlas/git/trees/main?recursive=1"
TRANSITLAND = "https://transit.land/api/v2/rest/feeds"
ANKARA_CKAN = "https://acikveri.ankara.bel.tr/api/3/action/package_search"
METRIC = {"ankara": 32636, "istanbul": 32635}
COLUMNS = ["sehir", "ad", "kod", "mod", "yon", "asama", "kaynak", "kaynak_dosya", "geometry"]
MODE_RANK = {
    "metro": 6,
    "metrobus": 5,
    "tramvay": 4,
    "banliyo": 3,
    "funikuler": 2,
    "otobus": 1,
    "diger": 0,
}


def fold(value: object) -> str:
    text = "" if value is None else str(value).strip()
    if text.lower() in {"", "nan", "none", "<na>"}:
        return ""
    text = text.casefold().replace("ı", "i").replace("İ", "i")
    return text


def norm_code(value: object) -> str:
    text = fold(value)
    if text.endswith(".0") and text[:-2].isdigit():
        return text[:-2]
    return text


def request_json(url: str, params: dict | None = None, timeout: int = 60) -> tuple[int, dict | None, str]:
    try:
        response = requests.get(url, params=params, headers=HEADERS, timeout=timeout)
    except requests.RequestException as exc:
        return 0, None, f"{type(exc).__name__}: {exc}"
    if "json" not in response.headers.get("content-type", "") and not response.text.startswith(("{", "[")):
        return response.status_code, None, response.text[:240]
    try:
        return response.status_code, response.json(), ""
    except json.JSONDecodeError:
        return response.status_code, None, response.text[:240]


def check_ankara_portal() -> list[dict]:
    print("1. Ankara açık veri portalı")
    status, payload, error = request_json(ANKARA_CKAN, {"q": "gtfs OR ego OR durak OR hat", "rows": 100})
    if status == 0 or payload is None or not payload.get("success"):
        print(f"   erişim yok ({status or error})")
        return []
    found = []
    for package in payload.get("result", {}).get("results", []):
        for resource in package.get("resources") or []:
            url = resource.get("url") or ""
            blob = " ".join(
                [
                    package.get("name") or "",
                    resource.get("name") or "",
                    resource.get("format") or "",
                    url,
                ]
            )
            if "gtfs" in fold(blob) or url.lower().endswith(".zip"):
                found.append({"package": package.get("name"), "url": url, "name": resource.get("name")})
    if not found:
        print("   portal açıldı, GTFS paketi yok")
    else:
        for item in found:
            print(f"   paket: {item['package']} / {item['name']}")
    return found


def transitland_feeds() -> list[dict]:
    print("   Transitland API")
    found = []
    key = os.environ.get("TRANSITLAND_API_KEY", "")
    headers = dict(HEADERS)
    if key:
        headers["apikey"] = key
    for query in ("Ankara EGO", "Istanbul IETT", "Istanbul Metro"):
        try:
            response = requests.get(
                TRANSITLAND,
                params={"spec": "gtfs", "search": query, "limit": 20},
                headers=headers,
                timeout=40,
            )
        except requests.RequestException as exc:
            print(f"   {query}: {type(exc).__name__}")
            continue
        if response.status_code == 401:
            print("   anahtarsız istek reddedildi (401). Açık Atlas kataloğuna bakılıyor.")
            return atlas_feeds()
        if not response.ok:
            print(f"   {query}: HTTP {response.status_code}")
            continue
        for feed in response.json().get("feeds") or []:
            url = ((feed.get("urls") or {}).get("static_current")) or ""
            found.append(
                {
                    "id": feed.get("onestop_id") or feed.get("name"),
                    "provider": feed.get("name") or "",
                    "url": url,
                    "official": True,
                    "source": "transitland",
                }
            )
    if not found:
        print("   Transitland sonucu yok, Atlas taranıyor")
        return atlas_feeds()
    return found


def atlas_feeds() -> list[dict]:
    status, payload, error = request_json(
        ATLAS_TREE,
        timeout=90,
    )
    if not payload:
        print(f"   Atlas okunamadı ({status or error})")
        return []
    hits = []
    for item in payload.get("tree") or []:
        path = item.get("path") or ""
        low = path.lower()
        if not low.endswith(".dmfr.json"):
            continue
        if any(token in low for token in ("ankara", "istanbul", "iett", "ibb.gov.tr", "ego.gov")):
            hits.append(path)
    if not hits:
        print("   Transitland Atlas'ta Ankara/İstanbul GTFS kaydı yok")
    else:
        for path in hits:
            print("   Atlas:", path)
    return []


def mobility_feeds() -> list[dict]:
    print("   Mobility Database açık kataloğu")
    status, payload, error = request_json(
        "https://api.github.com/repos/MobilityData/mobility-database-catalogs/git/trees/main?recursive=1",
        timeout=90,
    )
    if not payload:
        raise RuntimeError(f"Mobility Database kataloğu okunamadı ({status or error})")
    paths = [
        item["path"]
        for item in payload.get("tree") or []
        if "/gtfs/schedule/tr-" in item.get("path", "")
    ]
    selected = []
    for path in paths:
        file_status, meta, file_error = request_json(MDB_RAW + path, timeout=40)
        if not meta:
            print(f"   atlandı {path}: {file_status or file_error}")
            continue
        provider = " ".join(
            [
                str(meta.get("provider") or ""),
                str(meta.get("name") or ""),
                str((meta.get("location") or {}).get("municipality") or ""),
                str((meta.get("location") or {}).get("subdivision_name") or ""),
                path,
            ]
        )
        folded = fold(provider)
        city = None
        if "ankara" in folded or re.search(r"\bego\b", folded):
            city = "ankara"
        elif "istanbul" in folded or "iett" in folded:
            city = "istanbul"
        if city is None:
            continue
        official = str(meta.get("is_official")).lower() == "true"
        urls = meta.get("urls") or {}
        selected.append(
            {
                "id": f"mdb-{meta.get('mdb_source_id')}",
                "city": city,
                "provider": meta.get("provider") or meta.get("name") or path,
                "official": official,
                "latest": urls.get("latest") or "",
                "direct": urls.get("direct_download") or "",
                "catalog": path,
            }
        )
        print(
            f"   {city}: {selected[-1]['provider']} "
            f"resmi={official} id={selected[-1]['id']}"
        )
    return selected


def download_file(url: str, dest: Path) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        with requests.get(url, headers=HEADERS, stream=True, timeout=180) as response:
            if not response.ok:
                print(f"   indirme HTTP {response.status_code}: {url}")
                return False
            total = 0
            with dest.open("wb") as handle:
                for chunk in response.iter_content(chunk_size=1024 * 256):
                    if not chunk:
                        continue
                    handle.write(chunk)
                    total += len(chunk)
            print(f"   indirildi {dest.name} ({total / 1024**2:.1f} MB)")
    except requests.RequestException as exc:
        print(f"   indirme hatası: {exc}")
        dest.unlink(missing_ok=True)
        return False
    if dest.stat().st_size < 200:
        dest.unlink(missing_ok=True)
        return False
    return True


def zip_is_valid(path: Path) -> bool:
    if not path.exists() or path.stat().st_size < 200:
        return False
    try:
        with zipfile.ZipFile(path) as archive:
            names = [name.lower() for name in archive.namelist()]
        return any(name.endswith("stops.txt") or name.endswith("stops.csv") for name in names)
    except zipfile.BadZipFile:
        return False


def ckan_package_id(url: str) -> str | None:
    match = re.search(r"/dataset/([^/?#]+)", url)
    if not match:
        return None
    return match.group(1)


def download_ckan_package(page_url: str, dest: Path) -> bool:
    package_id = ckan_package_id(page_url)
    if package_id is None:
        return False
    origin = page_url.split("/dataset/")[0]
    if origin.endswith("/en"):
        origin = origin[:-3]
    status, payload, error = request_json(
        origin + "/api/3/action/package_show",
        {"id": package_id},
    )
    if not payload or not payload.get("success"):
        print(f"   CKAN paketi okunamadı ({status or error})")
        return False
    wanted = {"agency", "routes", "stops", "trips", "stop_times", "shapes", "calendar"}
    blobs: dict[str, bytes] = {}
    for resource in payload["result"].get("resources") or []:
        name = Path(str(resource.get("name") or "")).stem.lower()
        url = resource.get("url") or ""
        if name not in wanted:
            continue
        print(f"   CKAN dosyası: {name}")
        try:
            response = requests.get(url, headers=HEADERS, timeout=180)
            response.raise_for_status()
        except requests.RequestException as exc:
            print(f"   {name} indirilemedi: {exc}")
            continue
        content = response.content
        if url.lower().endswith(".zip") or content[:2] == b"PK":
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                for info in archive.infolist():
                    inner = Path(info.filename).name
                    if inner:
                        blobs[Path(inner).stem.lower() + ".txt"] = archive.read(info)
            continue
        blobs[name + ".txt"] = content
    if "stops.txt" not in blobs or "routes.txt" not in blobs:
        print("   CKAN paketinde stops/routes yok")
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in blobs.items():
            archive.writestr(name, content)
    print(f"   paketlendi {dest.name} ({dest.stat().st_size / 1024**2:.1f} MB)")
    return True


def download_feed(feed: dict) -> Path | None:
    dest = GTFS_DIR / f"{feed['city']}-{feed['id']}.zip"
    if zip_is_valid(dest):
        print(f"   yerel paket kullanılacak: {dest.name}")
        return dest
    if feed.get("latest") and download_file(feed["latest"], dest) and zip_is_valid(dest):
        return dest
    if dest.exists() and not zip_is_valid(dest):
        dest.unlink()
    if feed.get("direct") and download_ckan_package(feed["direct"], dest) and zip_is_valid(dest):
        return dest
    dest.unlink(missing_ok=True)
    print(f"   zip yok: {feed['provider']}")
    return None


def read_table(archive: zipfile.ZipFile, stem: str) -> pd.DataFrame | None:
    for name in archive.namelist():
        base = Path(name).name.lower()
        if base not in {f"{stem}.txt", f"{stem}.csv"}:
            continue
        raw = archive.read(name)
        header = raw[:1500].decode("utf-8-sig", errors="replace").splitlines()[0]
        separator = ";" if header.count(";") > header.count(",") else ","
        return pd.read_csv(
            io.BytesIO(raw),
            dtype=str,
            encoding="utf-8-sig",
            sep=separator,
            low_memory=False,
        )
    return None


# cp1252'nin 0x80-0x9F aralığında latin-1'den ayrılan karakterler.
CP1252_EXTRA = {
    0x20AC: 0x80,
    0x201A: 0x82,
    0x0192: 0x83,
    0x201E: 0x84,
    0x2026: 0x85,
    0x2020: 0x86,
    0x2021: 0x87,
    0x02C6: 0x88,
    0x2030: 0x89,
    0x0160: 0x8A,
    0x2039: 0x8B,
    0x0152: 0x8C,
    0x017D: 0x8E,
    0x2018: 0x91,
    0x2019: 0x92,
    0x201C: 0x93,
    0x201D: 0x94,
    0x2022: 0x95,
    0x2013: 0x96,
    0x2014: 0x97,
    0x02DC: 0x98,
    0x2122: 0x99,
    0x0161: 0x9A,
    0x203A: 0x9B,
    0x0153: 0x9C,
    0x017E: 0x9E,
    0x0178: 0x9F,
}


def repair_text(value: object) -> str:
    text = "" if value is None else str(value).strip()
    if text.lower() in {"", "nan", "none"}:
        return ""
    if "Ã" not in text and "Ä" not in text and "Å" not in text:
        return text
    current = text
    for _ in range(2):
        raw = bytearray()
        for char in current:
            code = ord(char)
            if code < 256:
                raw.append(code)
            elif code in CP1252_EXTRA:
                raw.append(CP1252_EXTRA[code])
            else:
                return text
        try:
            fixed = raw.decode("utf-8")
        except UnicodeDecodeError:
            return text
        if fixed == current:
            break
        current = fixed
        if "Ã" not in current and "Ä" not in current and "Å" not in current:
            break
    return current


def parse_coord(value: object) -> float | None:
    text = "" if value is None else str(value).strip()
    if not text or text.lower() == "nan":
        return None
    if text.count(".") > 1:
        digits = text.replace(".", "")
        if not digits.isdigit() or len(digits) < 4:
            return None
        number = float(digits[:2] + "." + digits[2:])
    else:
        try:
            number = float(text)
        except ValueError:
            return None
    if not -180 <= number <= 180:
        return None
    return number


def route_mode(route_type: object, short_name: object, long_name: object) -> str:
    short = "" if short_name is None else str(short_name).strip()
    if re.fullmatch(r"34[A-Za-z]{0,3}", short):
        return "metrobus"
    text = fold(f"{short} {long_name}")
    try:
        code = int(float(str(route_type)))
    except (TypeError, ValueError):
        code = -1
    if code in {0, 900, 901, 902, 903, 904, 905, 906} or "tramvay" in text:
        return "tramvay"
    if code in {1, 400, 401, 402, 403, 404, 405} or "metro" in text or "ankaray" in text:
        return "metro"
    if code in {2, 100, 101, 102, 103, 106, 107, 108} or "marmaray" in text or "banliyo" in text:
        return "banliyo"
    if code in {5, 6, 7, 1300, 1301, 1400} or "funikuler" in text or "teleferik" in text:
        return "funikuler"
    if code in {3, 11, 700, 701, 702, 703, 704, 705, 706, 707, 708, 709, 710, 711, 712, 713, 714, 715, 716, 800} or "otobus" in text:
        return "otobus"
    if "metro" in text:
        return "metro"
    return "diger"


def direction_label(value: object) -> str:
    text = fold(value)
    if text in {"0", "gidig", "gidis", "outbound"}:
        return "GİDİŞ"
    if text in {"1", "donus", "inbound"}:
        return "DÖNÜŞ"
    return ""


def parse_feed(path: Path, city: str) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame, dict]:
    print(f"2. Ayrıştırılıyor: {path.name}")
    info = {"stops": 0, "routes": 0, "shapes": False, "source_rows": {}}
    with zipfile.ZipFile(path) as archive:
        stops = read_table(archive, "stops")
        routes = read_table(archive, "routes")
        shapes = read_table(archive, "shapes")
        trips = read_table(archive, "trips")
        stop_times = read_table(archive, "stop_times")
    if stops is None or routes is None:
        raise RuntimeError(f"{path.name} içinde stops/routes yok")
    info["shapes"] = shapes is not None
    info["source_rows"] = {
        "stops": len(stops),
        "routes": len(routes),
        "shapes": 0 if shapes is None else len(shapes),
        "trips": 0 if trips is None else len(trips),
    }
    print(
        f"   satır stops {len(stops):,} routes {len(routes):,} "
        f"shapes {'yok' if shapes is None else f'{len(shapes):,}'} "
        f"trips {'yok' if trips is None else f'{len(trips):,}'}"
    )
    routes["mod"] = [
        route_mode(route_type, short_name, long_name)
        for route_type, short_name, long_name in zip(
            routes.get("route_type", pd.Series(dtype=str)),
            routes.get("route_short_name", pd.Series(dtype=str)),
            routes.get("route_long_name", pd.Series(dtype=str)),
        )
    ]
    routes["kod"] = routes.get("route_short_name", pd.Series("", index=routes.index)).map(repair_text)
    empty_code = routes["kod"] == ""
    if "route_id" in routes:
        routes.loc[empty_code, "kod"] = routes.loc[empty_code, "route_id"]
    routes["ad"] = routes.get("route_long_name", pd.Series("", index=routes.index)).map(repair_text)
    missing_name = routes["ad"] == ""
    routes.loc[missing_name, "ad"] = routes.loc[missing_name, "kod"]

    stop_mode = {}
    if trips is not None and stop_times is not None and "trip_id" in trips and "stop_id" in stop_times:
        mode_by_route = routes.drop_duplicates("route_id").set_index("route_id")["mod"]
        trip_mode = trips[["trip_id", "route_id"]].drop_duplicates()
        trip_mode["mod"] = trip_mode["route_id"].map(mode_by_route)
        pairs = stop_times[["trip_id", "stop_id"]].drop_duplicates().merge(
            trip_mode[["trip_id", "mod"]],
            on="trip_id",
            how="inner",
        )
        pairs["rank"] = pairs["mod"].map(MODE_RANK).fillna(0)
        best = pairs.sort_values("rank").drop_duplicates("stop_id", keep="last")
        stop_mode = dict(zip(best["stop_id"], best["mod"]))

    if "location_type" in stops.columns:
        kind = stops["location_type"].fillna("").str.strip()
        platforms = stops[kind.isin({"", "0"})]
        if not platforms.empty:
            stops = platforms
    lon = stops["stop_lon"].map(parse_coord)
    lat = stops["stop_lat"].map(parse_coord)
    keep = lon.notna() & lat.notna()
    stops = stops.loc[keep].copy()
    stops["stop_lon"] = lon.loc[keep].to_numpy()
    stops["stop_lat"] = lat.loc[keep].to_numpy()
    lon = stops["stop_lon"]
    lat = stops["stop_lat"]
    codes = stops["stop_code"] if "stop_code" in stops.columns else pd.Series("", index=stops.index)
    codes = codes.fillna("").str.strip()
    fallback = stops["stop_id"].fillna("").str.strip() if "stop_id" in stops.columns else codes
    codes = codes.where(codes != "", fallback)
    names = stops["stop_name"].fillna("").str.strip() if "stop_name" in stops.columns else codes
    stop_ids = stops["stop_id"] if "stop_id" in stops.columns else codes
    stop_frame = gpd.GeoDataFrame(
        {
            "sehir": city,
            "ad": names.to_numpy(),
            "kod": codes.to_numpy(),
            "mod": [stop_mode.get(stop_id, "otobus") for stop_id in stop_ids],
            "yon": None,
            "asama": None,
            "kaynak": "gtfs",
            "kaynak_dosya": path.name,
            "geometry": [Point(x, y) for x, y in zip(lon, lat)],
        },
        geometry="geometry",
        crs=4326,
    )
    route_frame = build_routes(
        city,
        path.name,
        routes,
        trips,
        shapes,
        stop_times,
        stops,
    )
    info["stops"] = len(stop_frame)
    info["routes"] = len(route_frame)
    minx, miny, maxx, maxy = stop_frame.total_bounds
    print(
        f"   durak {len(stop_frame):,}  hat çizgisi {len(route_frame):,}  "
        f"sınır {minx:.4f},{miny:.4f} / {maxx:.4f},{maxy:.4f}"
    )
    return stop_frame, route_frame, info


def build_routes(city, filename, routes, trips, shapes, stop_times, stops) -> gpd.GeoDataFrame:
    rows = []
    route_lookup = routes.drop_duplicates("route_id").set_index("route_id")
    if shapes is not None and trips is not None and "shape_id" in trips.columns:
        shapes["shape_pt_lat"] = pd.to_numeric(shapes["shape_pt_lat"], errors="coerce")
        shapes["shape_pt_lon"] = pd.to_numeric(shapes["shape_pt_lon"], errors="coerce")
        shapes["shape_pt_sequence"] = pd.to_numeric(shapes["shape_pt_sequence"], errors="coerce")
        shapes = shapes.dropna(subset=["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"])
        chosen = (
            trips.assign(direction_id=trips.get("direction_id", pd.Series("0", index=trips.index)).fillna("0"))
            .groupby(["route_id", "direction_id", "shape_id"], dropna=False)
            .size()
            .reset_index(name="n")
            .sort_values("n", ascending=False)
            .drop_duplicates(["route_id", "direction_id"])
        )
        grouped = {key: frame.sort_values("shape_pt_sequence") for key, frame in shapes.groupby("shape_id")}
        for item in chosen.itertuples(index=False):
            frame = grouped.get(item.shape_id)
            if frame is None or len(frame) < 2 or item.route_id not in route_lookup.index:
                continue
            line = LineString(zip(frame["shape_pt_lon"], frame["shape_pt_lat"]))
            rows.append(route_row(city, filename, route_lookup.loc[item.route_id], item.direction_id, line))
    elif trips is not None and stop_times is not None:
        print("   shapes.txt yok; güzergah, seferlerdeki durak sırasından çiziliyor")
        stop_times = stop_times.copy()
        stop_times["stop_sequence"] = pd.to_numeric(stop_times["stop_sequence"], errors="coerce")
        counts = stop_times.groupby("trip_id").size()
        work = trips.copy()
        work["direction_id"] = work.get("direction_id", pd.Series("0", index=work.index)).fillna("0")
        work["n"] = work["trip_id"].map(counts).fillna(0)
        chosen = work.sort_values("n", ascending=False).drop_duplicates(["route_id", "direction_id"])
        xy = stops.drop_duplicates("stop_id").set_index("stop_id")[["stop_lon", "stop_lat"]]
        chosen_ids = set(chosen["trip_id"])
        sequenced = (
            stop_times[stop_times["trip_id"].isin(chosen_ids)]
            .dropna(subset=["stop_sequence"])
            .sort_values(["trip_id", "stop_sequence"])
        )
        order_by_trip = {trip_id: frame for trip_id, frame in sequenced.groupby("trip_id", sort=False)}
        for item in chosen.itertuples(index=False):
            if item.route_id not in route_lookup.index:
                continue
            order = order_by_trip.get(item.trip_id)
            if order is None:
                continue
            coords = []
            for stop_id in order["stop_id"]:
                if stop_id not in xy.index:
                    continue
                point = xy.loc[stop_id]
                if isinstance(point, pd.DataFrame):
                    point = point.iloc[0]
                if pd.isna(point["stop_lon"]) or pd.isna(point["stop_lat"]):
                    continue
                pair = (float(point["stop_lon"]), float(point["stop_lat"]))
                if not coords or coords[-1] != pair:
                    coords.append(pair)
            if len(coords) < 2:
                continue
            rows.append(route_row(city, filename, route_lookup.loc[item.route_id], item.direction_id, LineString(coords)))
    if not rows:
        return gpd.GeoDataFrame(columns=COLUMNS, geometry="geometry", crs=4326)
    frame = gpd.GeoDataFrame(rows, geometry="geometry", crs=4326)
    frame["_kod"] = frame["kod"].map(norm_code)
    frame["_yon"] = frame["yon"].map(fold)
    metric = frame.to_crs(METRIC[city])
    frame["_len"] = metric.geometry.length
    frame = frame.sort_values("_len", ascending=False).drop_duplicates(["_kod", "_yon"])
    return frame.drop(columns=["_kod", "_yon", "_len"])


def route_row(city: str, filename: str, route, direction, line: LineString) -> dict:
    if isinstance(route, pd.DataFrame):
        route = route.iloc[0]
    name = str(route.get("ad") or route.get("kod") or "").strip()
    code = str(route.get("kod") or "").strip()
    return {
        "sehir": city,
        "ad": name,
        "kod": code,
        "mod": route.get("mod") or "otobus",
        "yon": direction_label(direction) or None,
        "asama": None,
        "kaynak": "gtfs",
        "kaynak_dosya": filename,
        "geometry": line,
    }


def load_existing(city: str, kind: str) -> gpd.GeoDataFrame:
    path = DATA / f"{city}_{kind}.parquet"
    frame = gpd.read_parquet(path)
    if frame.crs is None or frame.crs.to_epsg() != 4326:
        frame = frame.set_crs(4326) if frame.crs is None else frame.to_crs(4326)
    return frame


def project(frame: gpd.GeoDataFrame, city: str) -> gpd.GeoDataFrame:
    return frame.to_crs(METRIC[city])


def dedupe_stops(city: str, existing: gpd.GeoDataFrame, incoming: gpd.GeoDataFrame) -> tuple[gpd.GeoDataFrame, dict]:
    stats = {"gelen": len(incoming), "kod": 0, "yakin": 0, "eklenen": 0}
    if incoming.empty:
        return incoming, stats
    existing_codes = {norm_code(value) for value in existing["kod"] if norm_code(value)}
    work = incoming.copy()
    work["_kod"] = [norm_code(value) for value in work["kod"]]
    code_hit = work["_kod"].isin(existing_codes) & work["_kod"].ne("")
    stats["kod"] = int(code_hit.sum())
    work = work.loc[~code_hit].copy()
    if work.empty:
        stats["eklenen"] = 0
        return work.drop(columns="_kod"), stats
    existing_m = project(existing, city)
    new_m = project(work, city)
    tree = shapely.STRtree(np.asarray(existing_m.geometry.values))
    pairs = tree.query(np.asarray(new_m.geometry.values), predicate="dwithin", distance=15)
    near = set(pairs[0].tolist()) if len(pairs) else set()
    stats["yakin"] = len(near)
    keep = [index not in near for index in range(len(work))]
    added = work.loc[keep].drop(columns="_kod")
    added = added.drop_duplicates(subset=["kod", "ad"]).copy()
    stats["eklenen"] = len(added)
    return added, stats


def line_samples(line, step: float = 200.0, limit: int = 80):
    length = float(line.length)
    if length <= 0:
        return shapely.points([line.interpolate(0)])
    count = min(limit, max(2, int(length / step) + 1))
    distances = np.linspace(0, length, count)
    return shapely.line_interpolate_point(line, distances)


def same_shape(candidate, current) -> bool:
    left = line_samples(candidate)
    right = line_samples(current)
    if len(left) == 0 or len(right) == 0:
        return False
    left_near = float(np.mean(shapely.distance(left, current) <= 15))
    right_near = float(np.mean(shapely.distance(right, candidate) <= 15))
    return left_near >= 0.9 and right_near >= 0.9


def dedupe_routes(city: str, existing: gpd.GeoDataFrame, incoming: gpd.GeoDataFrame) -> tuple[gpd.GeoDataFrame, dict]:
    stats = {"gelen": len(incoming), "kod": 0, "yakin": 0, "eklenen": 0}
    if incoming.empty:
        return incoming, stats
    existing = existing.copy()
    existing["_kod"] = [norm_code(value) for value in existing["kod"]]
    existing["_yon"] = [fold(value) for value in existing["yon"]]
    by_code: dict[str, list[int]] = {}
    for index, code in enumerate(existing["_kod"]):
        if code:
            by_code.setdefault(code, []).append(index)
    existing_m = project(existing, city)
    simple = shapely.simplify(np.asarray(existing_m.geometry.values), 8)
    tree = shapely.STRtree(simple)
    incoming_m = project(incoming, city)
    incoming_simple = shapely.simplify(np.asarray(incoming_m.geometry.values), 8)
    keep_positions = []
    for position, row in enumerate(incoming.itertuples(index=False)):
        code = norm_code(row.kod)
        yon = fold(row.yon)
        code_indexes = by_code.get(code, [])
        if code_indexes:
            directions = {existing["_yon"].iloc[index] for index in code_indexes}
            known = {item for item in directions if item}
            if not known or (yon and yon in directions) or (not yon):
                stats["kod"] += 1
                continue
        line = incoming_simple[position]
        if line is None or line.is_empty:
            continue
        hits = tree.query(line, predicate="dwithin", distance=15)
        duplicate = False
        for hit in np.atleast_1d(hits)[:25]:
            if same_shape(simple[int(hit)], line):
                duplicate = True
                break
        if duplicate:
            stats["yakin"] += 1
            continue
        keep_positions.append(position)
    added = incoming.iloc[keep_positions].copy()
    stats["eklenen"] = len(added)
    return added, stats


def write_frame(frame: gpd.GeoDataFrame, path: Path) -> None:
    temporary = path.with_suffix(".parquet.tmp")
    frame.to_parquet(temporary)
    os.replace(temporary, path)


def combine(existing: gpd.GeoDataFrame, added: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    if added.empty:
        return existing
    added = added[COLUMNS]
    existing = existing[COLUMNS]
    return pd.concat([existing, added], ignore_index=True).pipe(gpd.GeoDataFrame, geometry="geometry", crs=4326)


def main() -> None:
    GTFS_DIR.mkdir(parents=True, exist_ok=True)
    portal_hits = check_ankara_portal()
    print("   kataloglar")
    transitland_feeds()
    feeds = mobility_feeds()
    official = [feed for feed in feeds if feed["official"]]
    skipped = [feed for feed in feeds if not feed["official"]]
    for feed in skipped:
        print(f"   resmi değil, indirilmedi: {feed['provider']}")
    if portal_hits:
        print(f"   portal ek kaynak sayısı: {len(portal_hits)}")
    downloaded = []
    for feed in official:
        print(f"   indiriliyor: {feed['city']} / {feed['provider']}")
        path = download_feed(feed)
        if path is not None:
            downloaded.append((feed, path))
    if not downloaded:
        print("Resmi GTFS zip bulunamadı. Mevcut parquet dosyaları değiştirilmedi.")
        return

    parsed: dict[str, dict] = {}
    for feed, path in downloaded:
        stops, routes, info = parse_feed(path, feed["city"])
        bucket = parsed.setdefault(feed["city"], {"stops": [], "routes": [], "info": []})
        bucket["stops"].append(stops)
        bucket["routes"].append(routes)
        bucket["info"].append((feed, info))

    print("3. Tekilleştirme ve ekleme")
    report = []
    for city in ("ankara", "istanbul"):
        bucket = parsed.get(city)
        for kind, key in (("duraklar", "stops"), ("hatlar", "routes")):
            existing = load_existing(city, kind)
            before = len(existing)
            before_codes = existing["kod"].map(norm_code)
            before_unique = int(before_codes[before_codes != ""].nunique())
            if bucket is None:
                report.append((city, kind, before, before, 0, before_unique, before_unique, {}))
                print(f"   {city} {kind}: yeni kaynak yok")
                continue
            incoming = pd.concat(bucket[key], ignore_index=True).pipe(gpd.GeoDataFrame, geometry="geometry", crs=4326)
            if kind == "duraklar":
                added, stats = dedupe_stops(city, existing, incoming)
            else:
                added, stats = dedupe_routes(city, existing, incoming)
            merged = combine(existing, added)
            path = DATA / f"{city}_{kind}.parquet"
            write_frame(merged, path)
            after_codes = merged["kod"].map(norm_code)
            after_unique = int(after_codes[after_codes != ""].nunique())
            report.append((city, kind, before, len(merged), len(added), before_unique, after_unique, stats))
            print(
                f"   {city}_{kind}: {before:,} -> {len(merged):,} "
                f"(+{len(added):,}; kod eşleşmesi {stats['kod']:,}, 15 m {stats['yakin']:,})"
            )

    print()
    print("4. Rapor")
    print(f"{'Dosya':<28} {'Önce':>8} {'Sonra':>8} {'Eklenen':>8} {'Kod önce':>10} {'Kod sonra':>10}")
    for city, kind, before, after, added, codes_before, codes_after, _stats in report:
        print(
            f"{city + '_' + kind + '.parquet':<28} {before:8,} {after:8,} {added:8,} "
            f"{codes_before:10,} {codes_after:10,}"
        )
    for city, bucket in parsed.items():
        for feed, info in bucket["info"]:
            shapes = "shapes.txt var" if info["shapes"] else "shapes.txt yok, çizgi durak sırasından"
            print(f"   kaynak {feed['id']}: {shapes}; ham {info['source_rows']}")


if __name__ == "__main__":
    main()
