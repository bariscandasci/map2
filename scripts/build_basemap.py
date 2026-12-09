"""Yolları, binaları, suyu, yeşil alanı ve yer adlarını PMTiles altlığına çevirir.

Kullanım: python scripts/build_basemap.py [ankara|istanbul]   (varsayılan ankara)

Binalar zoom 14 ve 15'te, ana arterler zoom 7'den itibaren karoya girer.
Su, arazi kullanımı ve etiketler scripts/prepare_base.py çıktısıdır; yoksa
atlanır. Çıktı: data/{şehir}_basemap.pmtiles
"""

from __future__ import annotations

import gzip
import math
import sys
import time
from collections import defaultdict
from pathlib import Path

import geopandas as gpd
import mapbox_vector_tile
import numpy as np
import pandas as pd
import shapely
from mapbox_vector_tile.encoder import on_invalid_geometry_ignore
from pmtiles.tile import Compression, TileType, zxy_to_tileid
from pmtiles.writer import write
from shapely.geometry import box

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
CITIES = {
    "ankara": {"label": "Ankara", "check": (32.854, 39.920, "Kızılay")},
    "istanbul": {"label": "İstanbul", "check": (28.985, 41.037, "Taksim")},
}
CITY = sys.argv[1] if len(sys.argv) > 1 else "ankara"
if CITY not in CITIES:
    raise SystemExit(f"Bilinmeyen şehir: {CITY} (ankara veya istanbul)")
OUTPUT = DATA / f"{CITY}_basemap.pmtiles"
WORLD = 20037508.342789244
MIN_ZOOM = 7
MAX_ZOOM = 15
BUILDING_ZOOM = 14
EXTENT = 4096
BUFFER = 64

ROAD_MIN_ZOOM = {
    "motorway": 7,
    "trunk": 7,
    "primary": 9,
    "secondary": 11,
    "tertiary": 12,
    "residential": 13,
    "living_street": 13,
    "unclassified": 13,
    "unknown": 13,
    "service": 14,
    "pedestrian": 15,
    "footway": 15,
    "path": 15,
    "cycleway": 15,
    "track": 15,
}
ROAD_RANK = {
    "motorway": 90,
    "trunk": 80,
    "primary": 70,
    "secondary": 60,
    "tertiary": 50,
    "residential": 30,
    "living_street": 28,
    "unclassified": 30,
    "unknown": 24,
    "service": 15,
    "pedestrian": 12,
    "footway": 8,
    "path": 8,
    "cycleway": 8,
    "track": 8,
}
ROAD_TYPES = {1, 5}
BUILDING_TYPES = {3, 6}


def primary_name(value: object) -> str | None:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    text = None
    if isinstance(value, dict):
        text = value.get("primary")
    else:
        try:
            text = value["primary"]  # type: ignore[index]
        except (KeyError, TypeError, IndexError):
            text = None
    if not isinstance(text, str):
        return None
    text = text.strip()
    return text or None


def tile_span(zoom: int) -> float:
    return (2 * WORLD) / (1 << zoom)


def tile_bounds(zoom: int, x: int, y: int) -> tuple[float, float, float, float]:
    span = tile_span(zoom)
    left = -WORLD + x * span
    top = WORLD - y * span
    return left, top - span, left + span, top


def tiles_for_bounds(minx: float, miny: float, maxx: float, maxy: float, zoom: int) -> tuple[int, int, int, int]:
    n = 1 << zoom
    span = tile_span(zoom)

    def x_index(coord: float) -> int:
        return min(n - 1, max(0, int((coord + WORLD) / span)))

    def y_index(coord: float) -> int:
        return min(n - 1, max(0, int((WORLD - coord) / span)))

    x0, x1 = x_index(minx), x_index(maxx)
    y0, y1 = y_index(maxy), y_index(miny)
    if x1 < x0:
        x0, x1 = x1, x0
    if y1 < y0:
        y0, y1 = y1, y0
    return x0, y0, x1, y1


def tolerance(zoom: int, pixels: float) -> float:
    return tile_span(zoom) / 256 * pixels


def street_mahalle() -> dict[str, str]:
    path = DATA / f"{CITY}_sokak.parquet"
    if not path.is_file():
        return {}
    frame = pd.read_parquet(path, columns=["id", "mahalle"])
    lookup = {}
    for road_id, place in zip(frame["id"], frame["mahalle"]):
        text = "" if place is None else str(place).strip()
        if text and text.lower() != "nan":
            lookup[str(road_id)] = text
    return lookup


def building_address() -> dict[str, dict]:
    path = DATA / f"{CITY}_bina_adres.parquet"
    if not path.is_file():
        return {}
    frame = pd.read_parquet(path, columns=["id", "mahalle", "sokak", "kapi_no", "adres"])
    lookup = {}
    for row in frame.itertuples(index=False):
        item = {}
        for key, value in (
            ("mahalle", row.mahalle),
            ("sokak", row.sokak),
            ("kapi", row.kapi_no),
            ("adres", row.adres),
        ):
            text = "" if value is None else str(value).strip()
            if text and text.lower() != "nan":
                item[key] = text
        if item:
            lookup[str(row.id)] = item
    return lookup


def load_roads() -> tuple[np.ndarray, np.ndarray, list[dict]]:
    frame = gpd.read_parquet(DATA / f"{CITY}_roads.parquet", columns=["id", "class", "names", "geometry"])
    frame = frame[frame.geometry.notna() & ~frame.geometry.is_empty].copy()
    classes = frame["class"].astype("string").fillna("unknown").to_numpy()
    keep = np.array([ROAD_MIN_ZOOM.get(str(name), 99) <= MAX_ZOOM for name in classes])
    frame = frame.iloc[np.flatnonzero(keep)].reset_index(drop=True)
    classes = classes[keep]
    places = street_mahalle()
    frame = frame.to_crs(3857)
    geoms = np.asarray(frame.geometry.values, dtype=object)
    kind = shapely.get_type_id(geoms)
    valid = np.isin(kind, list(ROAD_TYPES)) & ~shapely.is_empty(geoms)
    ids = frame["id"].astype("string").to_numpy()[valid]
    geoms = geoms[valid]
    classes = classes[valid]
    names = [primary_name(value) for value, ok in zip(frame["names"], valid) if ok]
    props = []
    for road_id, road_class, name in zip(ids, classes, names):
        road_class = str(road_class)
        item = {"class": road_class, "rank": ROAD_RANK.get(road_class, 10)}
        if name:
            item["name"] = name
        place = places.get(str(road_id))
        if place:
            item["mahalle"] = place
        props.append(item)
    order = np.argsort([item["rank"] for item in props], kind="stable")
    return geoms[order], np.array([ROAD_MIN_ZOOM[item["class"]] for item in props])[order], [props[i] for i in order]


def load_buildings() -> tuple[np.ndarray, list[dict], tuple[float, float, float, float]]:
    frame = gpd.read_parquet(
        DATA / f"{CITY}_buildings.parquet",
        columns=["id", "names", "has_parts", "is_underground", "geometry"],
    )
    frame = frame[frame.geometry.notna() & ~frame.geometry.is_empty]
    frame = frame[(frame["has_parts"] != True) & (frame["is_underground"] != True)].copy()  # noqa: E712
    bounds = tuple(float(value) for value in frame.total_bounds)
    addresses = building_address()
    frame = frame.to_crs(3857)
    geoms = shapely.make_valid(np.asarray(frame.geometry.values, dtype=object))
    geoms = shapely.orient_polygons(geoms)
    kind = shapely.get_type_id(geoms)
    valid = np.isin(kind, list(BUILDING_TYPES)) & ~shapely.is_empty(geoms)
    geoms = geoms[valid]
    props = []
    for building_id, value, ok in zip(frame["id"], frame["names"], valid):
        if not ok:
            continue
        prop = dict(addresses.get(str(building_id), {}))
        name = primary_name(value)
        if name:
            prop["name"] = name
        props.append(prop)
    return geoms, props, bounds  # type: ignore[return-value]


def polygon_zoom(area: np.ndarray) -> np.ndarray:
    zoom = np.full(len(area), 14)
    for threshold, level in ((1.5e4, 13), (1e5, 12), (8e5, 11), (5e6, 9), (3e7, 7)):
        zoom = np.where(area >= threshold, level, zoom)
    return zoom


WATER_LINE_ZOOM = {"river": 9, "canal": 12, "stream": 13}
LABEL_ZOOM = {"sehir": 7, "ilce": 8, "semt": 11, "koy": 12, "semt_kucuk": 13}


def load_base() -> list[tuple[str, np.ndarray, np.ndarray, list[dict], set[str]]]:
    """(katman, geometri, min zoom, özellikler, izinli tipler) listesi."""
    layers = []
    for name in ("landuse", "water", "labels"):
        path = DATA / f"{CITY}_{name}.parquet"
        if not path.is_file():
            print(f"  {path.name} yok, {name} katmanı atlanıyor (scripts/prepare_base.py)", flush=True)
            continue
        frame = gpd.read_parquet(path).to_crs(3857)
        geoms = shapely.make_valid(np.asarray(frame.geometry.values, dtype=object))
        kinds = frame["kind"].astype(str).to_numpy()
        names = frame["name"].where(frame["name"].notna(), None).to_numpy()
        type_id = shapely.get_type_id(geoms)
        if name == "labels":
            ok = type_id == 0
            zoom = np.array([LABEL_ZOOM.get(kind, 99) for kind in kinds])
            rank = frame["rank"].to_numpy()
            props = [{"kind": k, "name": n, "rank": float(r)} for k, n, r in zip(kinds, names, rank)]
            allowed = {"Point"}
        else:
            is_poly = np.isin(type_id, [3, 6])
            is_line = np.isin(type_id, [1, 5])
            ok = is_poly | is_line
            area = shapely.area(geoms)
            zoom = polygon_zoom(area)
            line_zoom = np.array([WATER_LINE_ZOOM.get(kind, 14) for kind in kinds])
            zoom = np.where(is_line, line_zoom, zoom)
            ok &= ~(is_poly & (area < 400))
            props = [{"kind": k, "name": n} if n else {"kind": k} for k, n in zip(kinds, names)]
            allowed = {"Polygon", "MultiPolygon", "LineString", "MultiLineString"}
        keep = np.flatnonzero(ok)
        layers.append((name, geoms[keep], zoom[keep], [props[i] for i in keep], allowed))
        print(f"  {name}: {len(keep):,}", flush=True)
    return layers


def road_bounds_wgs84() -> tuple[float, float, float, float]:
    frame = gpd.read_parquet(DATA / f"{CITY}_roads.parquet", columns=["geometry"])
    return tuple(float(value) for value in frame.total_bounds)  # type: ignore[return-value]


def flatten(geom, allowed: set[str]) -> list:
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type in allowed:
        return [geom]
    if geom.geom_type == "GeometryCollection":
        found = []
        for part in geom.geoms:
            found.extend(flatten(part, allowed))
        return found
    return []


def clipped_features(geoms: np.ndarray, props: list[dict], indexes: list[int], clip, allowed: set[str]) -> list[dict]:
    if not indexes:
        return []
    chosen = geoms[indexes]
    chosen_props = [props[index] for index in indexes]
    edges = shapely.bounds(chosen)
    clip_bounds = clip.bounds
    inside = (
        (edges[:, 0] >= clip_bounds[0])
        & (edges[:, 1] >= clip_bounds[1])
        & (edges[:, 2] <= clip_bounds[2])
        & (edges[:, 3] <= clip_bounds[3])
    )
    pieces = np.array(chosen, dtype=object)
    if not inside.all():
        pieces[~inside] = shapely.intersection(pieces[~inside], clip)
    features = []
    for geom, prop in zip(pieces, chosen_props):
        for part in flatten(geom, allowed):
            features.append({"geometry": part, "properties": prop})
    return features


def encode_tile(layers: list[tuple[str, list[dict]]], bounds: tuple[float, float, float, float]) -> bytes | None:
    payload = [{"name": name, "features": features} for name, features in layers if features]
    if not payload:
        return None
    raw = mapbox_vector_tile.encode(
        payload,
        default_options={
            "quantize_bounds": bounds,
            "extents": EXTENT,
            "on_invalid_geometry": on_invalid_geometry_ignore,
            "check_winding_order": False,
            "max_geometry_validate_tries": 1,
        },
    )
    if not raw:
        return None
    return gzip.compress(raw, compresslevel=5, mtime=0)


def bucket(geoms: np.ndarray, zoom: int) -> dict[tuple[int, int], list[int]]:
    groups: dict[tuple[int, int], list[int]] = defaultdict(list)
    edges = shapely.bounds(geoms)
    for index, (minx, miny, maxx, maxy) in enumerate(edges):
        if not math.isfinite(minx):
            continue
        x0, y0, x1, y1 = tiles_for_bounds(minx, miny, maxx, maxy, zoom)
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                groups[(x, y)].append(index)
    return groups


def emit_zoom(
    writer,
    zoom: int,
    layers_present: list[tuple[str, np.ndarray, list[dict], set[str]]],
) -> int:
    started = time.perf_counter()
    layers_present = [item for item in layers_present if len(item[1])]
    grouped = [(name, bucket(geoms, zoom), geoms, props, allowed) for name, geoms, props, allowed in layers_present]
    keys = set()
    for _, groups, _, _, _ in grouped:
        keys.update(groups)
    written = 0
    pad_ratio = BUFFER / EXTENT
    for x, y in sorted(keys, key=lambda item: zxy_to_tileid(zoom, item[0], item[1])):
        left, bottom, right, top = tile_bounds(zoom, x, y)
        pad_x = (right - left) * pad_ratio
        pad_y = (top - bottom) * pad_ratio
        clip = box(left - pad_x, bottom - pad_y, right + pad_x, top + pad_y)
        encoded_layers = []
        for name, groups, geoms, props, allowed in grouped:
            encoded_layers.append((name, clipped_features(geoms, props, groups.get((x, y), []), clip, allowed)))
        payload = encode_tile(encoded_layers, (left, bottom, right, top))
        if payload is None:
            continue
        writer.write_tile(zxy_to_tileid(zoom, x, y), payload)
        written += 1
        if written % 400 == 0:
            print(f"    z{zoom} {written} karo", flush=True)
    elapsed = time.perf_counter() - started
    print(f"  z{zoom}: {written} karo, {elapsed:.1f} sn", flush=True)
    return written


def main() -> None:
    print("Yollar okunuyor", flush=True)
    road_geoms, road_min_zoom, road_props = load_roads()
    print(f"  yol: {len(road_geoms):,}", flush=True)
    print("Binalar okunuyor", flush=True)
    building_geoms, building_props, building_bounds = load_buildings()
    building_geoms = shapely.simplify(building_geoms, tolerance(MAX_ZOOM, 0.35), preserve_topology=True)
    empty = shapely.is_empty(building_geoms)
    building_geoms = building_geoms[~empty]
    building_props = [prop for prop, gone in zip(building_props, empty) if not gone]
    print(f"  bina: {len(building_geoms):,}", flush=True)
    base_layers = load_base()
    west, south, east, north = road_bounds_wgs84()
    bwest, bsouth, beast, bnorth = building_bounds
    west, south = min(west, bwest), min(south, bsouth)
    east, north = max(east, beast), max(north, bnorth)
    header = {
        "tile_compression": Compression.GZIP,
        "tile_type": TileType.MVT,
        "min_zoom": MIN_ZOOM,
        "max_zoom": MAX_ZOOM,
        "min_lon_e7": int(round(west * 1e7)),
        "min_lat_e7": int(round(south * 1e7)),
        "max_lon_e7": int(round(east * 1e7)),
        "max_lat_e7": int(round(north * 1e7)),
        "center_zoom": 12,
        "center_lon_e7": int(round((west + east) / 2 * 1e7)),
        "center_lat_e7": int(round((south + north) / 2 * 1e7)),
    }
    metadata = {
        "name": CITIES[CITY]["label"],
        "description": f"{CITIES[CITY]['label']} yolları, binaları, suyu, yeşil alanı ve yer adları",
        "attribution": "Overture Maps, OpenStreetMap",
        "vector_layers": [
            {
                "id": "roads",
                "description": "Yollar",
                "minzoom": MIN_ZOOM,
                "maxzoom": MAX_ZOOM,
                "fields": {"class": "String", "name": "String", "rank": "Number"},
            },
            {
                "id": "buildings",
                "description": "Binalar",
                "minzoom": BUILDING_ZOOM,
                "maxzoom": MAX_ZOOM,
                "fields": {"name": "String"},
            },
            {"id": "landuse", "description": "Arazi kullanımı", "minzoom": MIN_ZOOM, "maxzoom": MAX_ZOOM,
             "fields": {"kind": "String", "name": "String"}},
            {"id": "water", "description": "Su", "minzoom": MIN_ZOOM, "maxzoom": MAX_ZOOM,
             "fields": {"kind": "String", "name": "String"}},
            {"id": "labels", "description": "Yer adları", "minzoom": MIN_ZOOM, "maxzoom": MAX_ZOOM,
             "fields": {"kind": "String", "name": "String", "rank": "Number"}},
        ],
    }
    temporary = OUTPUT.with_suffix(".pmtiles.tmp")
    if temporary.exists():
        temporary.unlink()
    total = 0
    with write(temporary) as writer:
        for zoom in range(MIN_ZOOM, MAX_ZOOM + 1):
            mask = road_min_zoom <= zoom
            selected = shapely.simplify(road_geoms[mask], tolerance(zoom, 0.85), preserve_topology=False)
            alive = ~shapely.is_empty(selected)
            selected = selected[alive]
            selected_props = [prop for prop, ok in zip([road_props[i] for i in np.flatnonzero(mask)], alive) if ok]
            layers = [("roads", selected, selected_props, {"LineString", "MultiLineString"})]
            if zoom >= BUILDING_ZOOM:
                layers.append(("buildings", building_geoms, building_props, {"Polygon", "MultiPolygon"}))
            for name, geoms, min_zoom, props, allowed in base_layers:
                mask = min_zoom <= zoom
                chosen = geoms[mask]
                chosen_props = [props[i] for i in np.flatnonzero(mask)]
                if name != "labels" and len(chosen):
                    chosen = shapely.simplify(chosen, tolerance(zoom, 0.6), preserve_topology=True)
                    alive = ~shapely.is_empty(chosen)
                    chosen = chosen[alive]
                    chosen_props = [prop for prop, ok in zip(chosen_props, alive) if ok]
                layers.append((name, chosen, chosen_props, allowed))
            total += emit_zoom(writer, zoom, layers)
        writer.finalize(header, metadata)
    temporary.replace(OUTPUT)
    print(f"Toplam {total} karo, {OUTPUT.stat().st_size / (1024 * 1024):.1f} MB", flush=True)
    verify()


def verify() -> None:
    import mercantile
    from pmtiles.reader import MmapSource, Reader

    with OUTPUT.open("rb") as handle:
        reader = Reader(MmapSource(handle))
        header = reader.header()
        print(
            f"Kontrol zoom {header['min_zoom']}-{header['max_zoom']}, "
            f"tip {header['tile_type']}, sıkıştırma {header['tile_compression']}",
            flush=True,
        )
        for zoom in (12, 14, 15):
            check_lng, check_lat, check_name = CITIES[CITY]["check"]
            tile = mercantile.tile(check_lng, check_lat, zoom)
            raw = reader.get(zoom, tile.x, tile.y)
            if not raw:
                raise SystemExit(f"{check_name} z{zoom} karosu boş")
            decoded = mapbox_vector_tile.decode(gzip.decompress(raw))
            counts = {name: len(layer["features"]) for name, layer in decoded.items()}
            print(f"  {check_name} z{zoom}/{tile.x}/{tile.y}: {counts}", flush=True)
            if zoom >= BUILDING_ZOOM and "buildings" not in counts:
                raise SystemExit(f"z{zoom} karosunda bina yok")
            if "roads" not in counts:
                raise SystemExit(f"z{zoom} karosunda yol yok")


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    main()
