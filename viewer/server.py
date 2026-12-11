"""Yerel parquet haritası. Yalnızca 127.0.0.1:8050 üzerinde çalışır."""

from __future__ import annotations

import math
import re
from pathlib import Path

import geopandas as gpd
import orjson
import shapely
import uvicorn
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from shapely.geometry import box
from shapely.ops import nearest_points

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
STATIC_DIR = Path(__file__).resolve().parent / "static"

CITIES = ("ankara", "istanbul")
LAYERS = ("duraklar", "hatlar", "places")
POINT_LIMIT = 20000
LINE_LIMIT = 8000

SCHOOLS = {
    "school",
    "elementary_school",
    "middle_school",
    "high_school",
    "preschool",
    "kindergarten",
    "specialty_school",
    "college_university",
}
HOSPITALS = {"hospital", "general_hospital", "specialty_hospital"}

TRANSIT_COLUMNS = ["ad", "kod", "mod", "yon", "kaynak", "kaynak_dosya"]
STORE: dict[tuple[str, str], gpd.GeoDataFrame] = {}
SEARCH: dict[str, list[dict]] = {}
MAHALLE: dict[str, gpd.GeoDataFrame] = {}
SOKAK: dict[str, gpd.GeoDataFrame] = {}
SOKAK_GRUPLARI: dict[str, dict[str, dict]] = {}
# Hareket saatleri (scripts/parse_ego_schedules.py çıktısı): şehir -> {bilgi, saatler, duraklar, durak_hatlari}
SCHEDULES: dict[str, dict] = {}
GEOMETRY_LABELS = {
    "yola_oturtuldu": "yola oturtuldu (yol ağından hesaplandı)",
    "durak_sirasi": "durakları düz çizgiyle birleştirir (güzergâh yaklaşık)",
    "geometri_yok": "güzergâh bilinmiyor (bu hattın durak konumları kaynak veride eksik)",
}
DAY_LABELS = {"hafta_ici": "Hafta içi", "cumartesi": "Cumartesi", "pazar": "Pazar"}

MODE_LABELS = {
    "otobus": "Otobüs",
    "metrobus": "Metrobüs",
    "metro": "Metro",
    "tramvay": "Tramvay",
    "banliyo": "Banliyö",
    "funikuler": "Füniküler",
    "diger": "Diğer",
}
SOURCE_LABELS = {
    "overpass": "OpenStreetMap",
    "ckan": "İBB açık veri",
    "ego": "EGO Genel Müdürlüğü (arşiv)",
}

app = FastAPI(title="Yerel harita")


def _text(value: object) -> str | None:
    if value is None or isinstance(value, bool):
        return None if value is None else str(value)
    try:
        if value != value:
            return None
    except TypeError:
        pass
    text = str(value).strip()
    if not text or text.lower() == "nan":
        return None
    return text


def _tokens(category: object, taxonomy: object) -> set[str]:
    found: set[str] = set()
    if isinstance(category, str) and category:
        found.add(category)
    if isinstance(taxonomy, dict):
        primary = taxonomy.get("primary")
        if isinstance(primary, str) and primary:
            found.add(primary)
        hierarchy = taxonomy.get("hierarchy")
        if hierarchy is not None:
            found.update(str(item) for item in hierarchy)
    return found


def _place_name(names: object) -> str | None:
    if isinstance(names, dict):
        return _text(names.get("primary"))
    return None


def _load_transit(city: str, layer: str) -> gpd.GeoDataFrame:
    path = DATA_DIR / f"{city}_{layer}.parquet"
    frame = gpd.read_parquet(path)
    if frame.crs is None or frame.crs.to_epsg() != 4326:
        frame = frame.set_crs(4326) if frame.crs is None else frame.to_crs(4326)
    keep = [column for column in TRANSIT_COLUMNS if column in frame.columns]
    slim = frame[keep + ["geometry"]].copy()
    slim = slim[~slim.geometry.is_empty & slim.geometry.notna()]
    for column in keep:
        slim[column] = slim[column].map(_text)
    return slim.reset_index(drop=True)


def _load_places(city: str) -> gpd.GeoDataFrame:
    path = DATA_DIR / f"{city}_places.parquet"
    frame = gpd.read_parquet(path, columns=["basic_category", "taxonomy", "names", "geometry"])
    if frame.crs is None or frame.crs.to_epsg() != 4326:
        frame = frame.set_crs(4326) if frame.crs is None else frame.to_crs(4326)
    kinds = []
    names = []
    categories = []
    for category, taxonomy, raw_name in zip(frame["basic_category"], frame["taxonomy"], frame["names"]):
        tokens = _tokens(category, taxonomy)
        if tokens & HOSPITALS:
            kinds.append("hastane")
        elif tokens & SCHOOLS:
            kinds.append("okul")
        else:
            kinds.append(None)
        names.append(_place_name(raw_name))
        categories.append(_text(category) or _text(next(iter(tokens), None)))
    frame = frame.assign(tur=kinds, ad=names, kategori=categories)
    frame = frame.loc[frame["tur"].notna(), ["ad", "kategori", "tur", "geometry"]]
    frame = frame[~frame.geometry.is_empty & frame.geometry.notna()]
    return frame.reset_index(drop=True)


def _clean(value: object) -> object:
    text = _text(value)
    return text if text is not None else None


def _load_schedules(city: str) -> None:
    import pandas as pd

    paths = {name: DATA_DIR / f"{city}_{name}.parquet" for name in ("hat_bilgi", "saatler", "hat_duraklar")}
    if not all(path.exists() for path in paths.values()):
        return
    bilgi = pd.read_parquet(paths["hat_bilgi"])
    saatler = pd.read_parquet(paths["saatler"])
    duraklar = pd.read_parquet(paths["hat_duraklar"])
    info = {
        str(row["kod"]): {
            "ad": _clean(row.get("ad")),
            "kalkis": _clean(row.get("kalkis")),
            "varis": _clean(row.get("varis")),
            "mesafe_km": None if pd.isna(row.get("mesafe_km")) else float(row["mesafe_km"]),
            "sure_dk": None if pd.isna(row.get("sure_dk")) else float(row["sure_dk"]),
        }
        for row in bilgi.to_dict("records")
    }
    times: dict[str, dict[str, list[dict]]] = {}
    for row in saatler.sort_values(["kod", "gun", "sira"]).to_dict("records"):
        times.setdefault(str(row["kod"]), {}).setdefault(row["gun"], []).append(
            {"saat": row["saat"], "not": _clean(row.get("not")) or ""}
        )
    stops: dict[str, list[dict]] = {}
    by_stop: dict[str, list[str]] = {}
    for row in duraklar.sort_values(["kod", "sira"]).to_dict("records"):
        kod = str(row["kod"])
        no = str(row["durak_no"])
        stops.setdefault(kod, []).append({"no": no, "ad": _clean(row.get("durak_ad")) or no, "adres": _clean(row.get("adres"))})
        by_stop.setdefault(no, [])
        if kod not in by_stop[no]:
            by_stop[no].append(kod)
    SCHEDULES[city] = {"bilgi": info, "saatler": times, "duraklar": stops, "durak_hatlari": by_stop}
    print(f"  {city} hareket saatleri: {len(info):,} hat, {len(saatler):,} sefer")


def load_store() -> None:
    for city in CITIES:
        _load_schedules(city)
        for layer in ("duraklar", "hatlar"):
            frame = _load_transit(city, layer)
            _ = frame.sindex
            STORE[(city, layer)] = frame
            print(f"  {city} {layer}: {len(frame):,}")
        places = _load_places(city)
        _ = places.sindex
        STORE[(city, "places")] = places
        print(f"  {city} places (okul/hastane): {len(places):,}")
        SEARCH[city] = _catalog(city)
        _attach_address(city)
        print(f"  {city} arama: {len(SEARCH[city]):,}")


def _subset(frame: gpd.GeoDataFrame, min_lng: float, min_lat: float, max_lng: float, max_lat: float) -> gpd.GeoDataFrame:
    window = box(min_lng, min_lat, max_lng, max_lat)
    indexes = frame.sindex.query(window, predicate="intersects")
    if len(indexes) == 0:
        return frame.iloc[0:0]
    return frame.iloc[indexes]


def _fold(value: str) -> str:
    text = value.casefold().replace("i\u0307", "i")
    return text.translate(str.maketrans({"ı": "i", "ş": "s", "ğ": "g", "ü": "u", "ö": "o", "ç": "c"}))


def _join(*parts: object) -> str:
    return " · ".join(text for text in (_text(part) for part in parts) if text)


def _mode_label(mode: str | None) -> str:
    return MODE_LABELS.get(mode or "", "Ulaşım")


def _center(geom) -> tuple[float, float]:
    if geom.geom_type == "Point":
        return float(geom.x), float(geom.y)
    point = geom.representative_point()
    return float(point.x), float(point.y)


def _bounds_of(geoms) -> list[float]:
    minx, miny, maxx, maxy = shapely.total_bounds(geoms)
    return [float(minx), float(miny), float(maxx), float(maxy)]


def _meters(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    radius = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    arc = math.sin(dlat / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlon / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(arc))


def _catalog(city: str) -> list[dict]:
    entries: list[dict] = []
    stops = STORE[(city, "duraklar")]
    for idx in stops.index:
        row = stops.loc[idx]
        ad = _text(row["ad"])
        kod = _text(row["kod"])
        title = ad or kod or "Durak"
        lng, lat = _center(row.geometry)
        entries.append(
            {
                "id": f"durak:{int(idx)}",
                "kind": "durak",
                "title": title,
                "subtitle": _join(_mode_label(_text(row["mod"])) + " durağı", None if kod in {None, title} else kod),
                "fold": _fold(f"{title} {kod or ''}"),
                "code": _fold(kod or ""),
                "lng": lng,
                "lat": lat,
            }
        )
    routes = STORE[(city, "hatlar")]
    grouped: dict[str, list[int]] = {}
    for idx in routes.index:
        kod = _text(routes.at[idx, "kod"])
        grouped.setdefault(kod or f"@{int(idx)}", []).append(int(idx))
    for key, indexes in grouped.items():
        first = routes.loc[indexes[0]]
        names = [_text(routes.at[item, "ad"]) for item in indexes]
        names = [name for name in names if name]
        kod = _text(first["kod"])
        title = kod or _text(first["ad"]) or "Hat"
        lng, lat = _center(first.geometry)
        entries.append(
            {
                "id": f"hat:{key}",
                "kind": "hat",
                "title": title,
                "subtitle": _join(_mode_label(_text(first["mod"])) + " hattı", names[0] if names and names[0] != title else None),
                "fold": _fold(" ".join([title, kod or "", *names])),
                "code": _fold(kod or ""),
                "lng": lng,
                "lat": lat,
            }
        )
    places = STORE[(city, "places")]
    for idx in places.index:
        row = places.loc[idx]
        if not row.ad:
            continue
        lng, lat = _center(row.geometry)
        label = "Hastane" if row.tur == "hastane" else "Okul"
        entries.append(
            {
                "id": f"places:{int(idx)}",
                "kind": "places",
                "title": row.ad,
                "subtitle": _join(label, row.kategori),
                "fold": _fold(f"{row.ad} {row.kategori or ''}"),
                "code": "",
                "lng": lng,
                "lat": lat,
            }
        )
    return entries


def _attach_address(city: str) -> None:
    mahalle_path = DATA_DIR / f"{city}_mahalle.parquet"
    if mahalle_path.is_file():
        mahalle = gpd.read_parquet(mahalle_path, columns=["ad", "geometry"])
        if mahalle.crs is None or mahalle.crs.to_epsg() != 4326:
            mahalle = mahalle.set_crs(4326) if mahalle.crs is None else mahalle.to_crs(4326)
        mahalle["ad"] = mahalle["ad"].map(_text)
        mahalle = mahalle[mahalle["ad"].notna() & mahalle.geometry.notna() & ~mahalle.geometry.is_empty]
        mahalle = mahalle.reset_index(drop=True)
        MAHALLE[city] = mahalle
        for idx, row in mahalle.iterrows():
            lng, lat = _center(row.geometry)
            name = row.ad
            SEARCH[city].append(
                {
                    "id": f"mahalle:{int(idx)}",
                    "kind": "mahalle",
                    "title": name,
                    "subtitle": "Mahalle",
                    "fold": _fold(name),
                    "code": "",
                    "lng": lng,
                    "lat": lat,
                }
            )
    else:
        MAHALLE[city] = gpd.GeoDataFrame(columns=["ad", "geometry"], geometry="geometry", crs=4326)
    sokak_path = DATA_DIR / f"{city}_sokak.parquet"
    groups: dict[str, dict] = {}
    if sokak_path.is_file():
        sokak = gpd.read_parquet(sokak_path, columns=["ad", "mahalle", "geometry"])
        if sokak.crs is None or sokak.crs.to_epsg() != 4326:
            sokak = sokak.set_crs(4326) if sokak.crs is None else sokak.to_crs(4326)
        sokak["ad"] = sokak["ad"].map(_text)
        sokak["mahalle"] = sokak["mahalle"].map(lambda value: _text(value) or "")
        sokak = sokak[sokak["ad"].notna() & sokak.geometry.notna() & ~sokak.geometry.is_empty]
        sokak = sokak.reset_index(drop=True)
        grouped: dict[tuple[str, str], list[int]] = {}
        for index, name, place in zip(sokak.index, sokak["ad"], sokak["mahalle"]):
            grouped.setdefault((name, place), []).append(int(index))
        for number, ((name, place), indexes) in enumerate(grouped.items()):
            lng, lat = _center(sokak.geometry.iloc[indexes[0]])
            item = {
                "id": f"sokak:{number}",
                "kind": "sokak",
                "title": name,
                "subtitle": _join("Sokak", place),
                "fold": _fold(f"{name} {place}"),
                "code": "",
                "lng": lng,
                "lat": lat,
                "indexes": indexes,
            }
            groups[item["id"]] = item
            SEARCH[city].append(item)
        SOKAK[city] = sokak
    else:
        SOKAK[city] = gpd.GeoDataFrame(columns=["ad", "mahalle", "geometry"], geometry="geometry", crs=4326)
    SOKAK_GRUPLARI[city] = groups
    print(f"  {city} mahalle {len(MAHALLE[city]):,} sokak grubu {len(groups):,}")


def _score(entry: dict, query: str) -> tuple[int, int, str] | None:
    code = entry["code"]
    title = _fold(entry["title"])
    if code and code == query:
        rank = 0
    elif code and code.startswith(query):
        rank = 1
    elif len(query) >= 2 and title.startswith(query):
        rank = 2
    elif len(query) >= 2 and query in entry["fold"]:
        rank = 3
    else:
        return None
    return (rank, len(entry["title"]), entry["title"])


def _fid(layer: str, idx: int, properties: dict) -> str:
    if layer == "hatlar":
        kod = properties.get("kod")
        return f"hat:{kod}" if kod else f"hat:@{idx}"
    if layer == "duraklar":
        return f"durak:{idx}"
    return f"places:{idx}"


def _features(frame: gpd.GeoDataFrame, columns: list[str], layer: str, role: str | None = None) -> list[dict]:
    if frame.empty:
        return []
    geometries = shapely.set_precision(frame.geometry.to_numpy(), 0.00001)
    encoded = shapely.to_geojson(geometries)
    features = []
    records = frame[columns].to_dict("records")
    for idx, geometry_json, properties in zip(frame.index, encoded, records):
        if not geometry_json:
            continue
        clean = {key: text for key, value in properties.items() if (text := _text(value))}
        clean["fid"] = _fid(layer, int(idx), clean)
        if role:
            clean["role"] = role
        features.append({"type": "Feature", "geometry": orjson.loads(geometry_json), "properties": clean})
    return features


def _nearby_lines(city: str, lng: float, lat: float, radius_m: float) -> list[dict]:
    frame = STORE[(city, "hatlar")]
    pad = radius_m / 100_000
    indexes = frame.sindex.query(box(lng - pad, lat - pad, lng + pad, lat + pad), predicate="intersects")
    point = shapely.Point(lng, lat)
    found: dict[str, dict] = {}
    for idx in indexes:
        row = frame.iloc[int(idx)]
        nearest = nearest_points(row.geometry, point)[0]
        kod = _text(row["kod"])
        distance = _meters(float(nearest.x), float(nearest.y), lng, lat)
        if distance > radius_m or not kod:
            continue
        current = found.get(kod)
        if current is None or distance < current["distance"]:
            found[kod] = {
                "id": f"hat:{kod}",
                "kod": kod,
                "label": _join(kod, _mode_label(_text(row["mod"]))),
                "distance": distance,
            }
    ranked = sorted(found.values(), key=lambda item: (item["distance"], item["kod"].casefold()))
    return [{key: value for key, value in item.items() if key != "distance"} for item in ranked[:12]]


def _nearby_stops(city: str, lng: float, lat: float, limit: int = 5, radius_m: float = 1500) -> list[dict]:
    frame = STORE[(city, "duraklar")]
    if frame.empty:
        return []
    pad_lat = radius_m / 111_320
    pad_lon = radius_m / (111_320 * max(0.25, math.cos(math.radians(lat))))
    window = box(lng - pad_lon, lat - pad_lat, lng + pad_lon, lat + pad_lat)
    ranked = []
    for pos in frame.sindex.query(window, predicate="intersects"):
        row = frame.iloc[int(pos)]
        stop_lng, stop_lat = _center(row.geometry)
        distance = _meters(stop_lng, stop_lat, lng, lat)
        if distance > radius_m:
            continue
        ranked.append(
            {
                "id": f"durak:{int(frame.index[int(pos)])}",
                "title": _text(row["ad"]) or _text(row["kod"]) or "Durak",
                "mode": _mode_label(_text(row["mod"])),
                "distance": int(round(distance)),
            }
        )
    ranked.sort(key=lambda item: (item["distance"], item["title"].casefold()))
    return ranked[:limit]


def _geometry_label(value: str | None) -> str | None:
    if not value:
        return None
    return GEOMETRY_LABELS.get(value, "arşiv güzergâhı")


def _schedule_of(city: str, kod: str | None) -> dict | None:
    data = SCHEDULES.get(city)
    if not data or not kod or kod not in data["bilgi"]:
        return None
    times = data["saatler"].get(kod, {})
    return {
        "info": data["bilgi"][kod],
        "days": [{"key": key, "label": label, "times": times.get(key, [])} for key, label in DAY_LABELS.items()],
        "stops": data["duraklar"].get(kod, []),
    }


def _exact_lines(city: str, stop_no: str | None) -> list[dict]:
    data = SCHEDULES.get(city)
    if not data or not stop_no:
        return []
    known = set(STORE[(city, "hatlar")]["kod"].dropna())
    return [
        {"id": f"hat:{kod}", "kod": kod, "label": kod}
        for kod in data["durak_hatlari"].get(stop_no, [])
        if kod in known
    ]


def _detail(city: str, item: str) -> dict:
    if ":" not in item:
        raise HTTPException(status_code=404, detail="Kayıt yok")
    kind, key = item.split(":", 1)
    if kind == "durak":
        frame = STORE[(city, "duraklar")]
        try:
            row = frame.loc[int(key)]
        except (KeyError, ValueError) as error:
            raise HTTPException(status_code=404, detail="Durak yok") from error
        lng, lat = _center(row.geometry)
        ad = _text(row["ad"])
        kod = _text(row["kod"])
        kaynak = _text(row["kaynak"])
        return {
            "id": item,
            "title": ad or kod or "Durak",
            "kind": "durak",
            "kind_label": _mode_label(_text(row["mod"])) + " durağı",
            "kod": kod,
            "yon": _text(row["yon"]),
            "kategori": None,
            "lines": _exact_lines(city, kod) or _nearby_lines(city, lng, lat, 45),
            "source": SOURCE_LABELS.get(kaynak or "", kaynak or "Yerel kayıt"),
            "lng": lng,
            "lat": lat,
            "bounds": None,
            "geometry": {"type": "FeatureCollection", "features": _features(frame.loc[[int(key)]], ["ad", "kod", "mod", "yon", "kaynak"], "duraklar", "point")},
        }
    if kind == "places":
        frame = STORE[(city, "places")]
        try:
            row = frame.loc[int(key)]
        except (KeyError, ValueError) as error:
            raise HTTPException(status_code=404, detail="Yer yok") from error
        lng, lat = _center(row.geometry)
        label = "Hastane" if row.tur == "hastane" else "Okul"
        return {
            "id": item,
            "title": _text(row["ad"]) or label,
            "kind": "places",
            "kind_label": label,
            "kod": None,
            "yon": None,
            "kategori": _text(row["kategori"]),
            "lines": _nearby_lines(city, lng, lat, 140),
            "source": "Overture Maps",
            "lng": lng,
            "lat": lat,
            "bounds": None,
            "geometry": {"type": "FeatureCollection", "features": _features(frame.loc[[int(key)]], ["ad", "kategori", "tur"], "places", "point")},
        }
    if kind == "mahalle":
        frame = MAHALLE.get(city)
        if frame is None or frame.empty:
            raise HTTPException(status_code=404, detail="Mahalle yok")
        try:
            row = frame.loc[int(key)]
        except (KeyError, ValueError) as error:
            raise HTTPException(status_code=404, detail="Mahalle yok") from error
        lng, lat = _center(row.geometry)
        chosen = frame.loc[[int(key)]]
        return {
            "id": item,
            "title": row.ad,
            "kind": "mahalle",
            "kind_label": "Mahalle",
            "kod": None,
            "yon": None,
            "kategori": None,
            "lines": [],
            "source": "OpenStreetMap",
            "lng": lng,
            "lat": lat,
            "bounds": _bounds_of(chosen.geometry.to_numpy()),
            "geometry": {"type": "FeatureCollection", "features": _features(chosen, ["ad"], "mahalle", "area")},
        }
    if kind == "sokak":
        group = SOKAK_GRUPLARI.get(city, {}).get(item)
        frame = SOKAK.get(city)
        if group is None or frame is None or frame.empty:
            raise HTTPException(status_code=404, detail="Sokak yok")
        chosen = frame.iloc[group["indexes"]]
        merged = shapely.simplify(shapely.union_all(chosen.geometry.to_numpy()), 0.00008, preserve_topology=False)
        highlight = gpd.GeoDataFrame({"ad": [group["title"]]}, geometry=[merged], crs=4326)
        lng, lat = _center(merged)
        return {
            "id": item,
            "title": group["title"],
            "kind": "sokak",
            "kind_label": "Sokak",
            "kod": None,
            "yon": None,
            "kategori": group["subtitle"].split(" · ")[-1] if " · " in group["subtitle"] else None,
            "lines": [],
            "source": "OpenStreetMap",
            "lng": lng,
            "lat": lat,
            "bounds": _bounds_of(chosen.geometry.to_numpy()),
            "geometry": {"type": "FeatureCollection", "features": _features(highlight, ["ad"], "sokak", "line")},
        }
    if kind != "hat":
        raise HTTPException(status_code=404, detail="Kayıt yok")
    frame = STORE[(city, "hatlar")]
    if key.startswith("@"):
        try:
            chosen = frame.loc[[int(key[1:])]]
        except (KeyError, ValueError) as error:
            raise HTTPException(status_code=404, detail="Hat yok") from error
    else:
        chosen = frame[frame["kod"] == key]
        if chosen.empty:
            raise HTTPException(status_code=404, detail="Hat yok")
    first = chosen.iloc[0]
    names = [name for name in (_text(value) for value in chosen["ad"].tolist()) if name]
    kod = _text(first["kod"])
    kaynak = _text(first["kaynak"])
    directions = list(dict.fromkeys(text for text in (_text(value) for value in chosen["yon"].tolist()) if text))
    lng, lat = _center(shapely.union_all(chosen.geometry.to_numpy()))
    return {
        "id": item,
        "title": kod or _text(first["ad"]) or "Hat",
        "kind": "hat",
        "kind_label": _mode_label(_text(first["mod"])) + " hattı",
        "kod": kod,
        "yon": " · ".join(directions),
        "kategori": names[0] if names else None,
        "geometri": _geometry_label(_text(first.get("kaynak_dosya"))),
        "lines": [{"id": f"hat:{kod}", "kod": kod, "label": _join(kod, _mode_label(_text(first["mod"])))}] if kod else [],
        "schedule": _schedule_of(city, kod),
        "source": SOURCE_LABELS.get(kaynak or "", kaynak or "Yerel kayıt"),
        "lng": lng,
        "lat": lat,
        "bounds": _bounds_of(chosen.geometry.to_numpy()),
        "geometry": {"type": "FeatureCollection", "features": _features(chosen, ["ad", "kod", "mod", "yon", "kaynak"], "hatlar", "line")},
    }


@app.on_event("startup")
def startup() -> None:
    print("Parquet dosyaları belleğe alınıyor")
    load_store()
    print("Harita hazır: http://127.0.0.1:8050")


@app.get("/api/features")
def features(
    city: str = Query(...),
    layer: str = Query(...),
    min_lng: float = Query(...),
    min_lat: float = Query(...),
    max_lng: float = Query(...),
    max_lat: float = Query(...),
) -> Response:
    if city not in CITIES or layer not in LAYERS:
        raise HTTPException(status_code=404, detail="Bilinmeyen şehir veya katman")
    if min_lng >= max_lng or min_lat >= max_lat:
        raise HTTPException(status_code=400, detail="Geçersiz bbox")
    frame = _subset(STORE[(city, layer)], min_lng, min_lat, max_lng, max_lat)
    matched = len(frame)
    truncated = False
    if layer == "hatlar":
        span = max(max_lng - min_lng, max_lat - min_lat)
        tolerance = max(span / 900, 0.00002)
        frame = frame.copy()
        frame["geometry"] = frame.geometry.simplify(tolerance, preserve_topology=False)
        frame = frame[~frame.geometry.is_empty]
        if len(frame) > LINE_LIMIT:
            frame = frame.iloc[:LINE_LIMIT]
            truncated = True
        columns = [column for column in ("ad", "kod", "mod", "yon") if column in frame.columns]
    else:
        if len(frame) > POINT_LIMIT:
            frame = frame.iloc[:POINT_LIMIT]
            truncated = True
        columns = [column for column in frame.columns if column != "geometry"]
    payload = {
        "type": "FeatureCollection",
        "features": _features(frame, columns, layer),
        "matched": matched,
        "truncated": truncated,
    }
    return Response(content=orjson.dumps(payload), media_type="application/geo+json")


@app.get("/api/search")
def search(city: str, q: str = "") -> Response:
    if city not in CITIES:
        raise HTTPException(status_code=404, detail="Bilinmeyen şehir")
    query = _fold(q.strip())
    ranked: list[tuple[tuple[int, int, str], dict]] = []
    if query:
        for entry in SEARCH[city]:
            score = _score(entry, query)
            if score is not None:
                ranked.append((score, entry))
        ranked.sort(key=lambda item: item[0])
    results = [
        {
            "id": entry["id"],
            "kind": entry["kind"],
            "title": entry["title"],
            "subtitle": entry["subtitle"],
            "lng": entry["lng"],
            "lat": entry["lat"],
        }
        for _, entry in ranked[:8]
    ]
    return Response(content=orjson.dumps({"results": results}), media_type="application/json")


@app.get("/api/nearby-stops")
def nearby_stops(city: str, lng: float, lat: float, limit: int = 5) -> Response:
    if city not in CITIES:
        raise HTTPException(status_code=404, detail="Bilinmeyen şehir")
    if not math.isfinite(lng) or not math.isfinite(lat):
        raise HTTPException(status_code=400, detail="Koordinat yok")
    payload = {"stops": _nearby_stops(city, lng, lat, min(8, max(1, limit)))}
    return Response(content=orjson.dumps(payload), media_type="application/json")


@app.get("/api/detail")
def detail(city: str, item: str) -> Response:
    if city not in CITIES:
        raise HTTPException(status_code=404, detail="Bilinmeyen şehir")
    return Response(content=orjson.dumps(_detail(city, item)), media_type="application/json")


@app.get("/{city}_basemap.pmtiles")
def basemap(city: str) -> FileResponse:
    if city not in CITIES:
        raise HTTPException(status_code=404, detail="Bilinmeyen şehir")
    path = DATA_DIR / f"{city}_basemap.pmtiles"
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"{city} altlığı yok")
    return FileResponse(path, media_type="application/vnd.pmtiles")


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8050, log_level="info")
