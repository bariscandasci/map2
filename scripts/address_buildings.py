"""Binaları mahalle, sokak ve kapı numarasıyla adresler.

Mahalle sınırları OpenStreetMap Overpass'tan gelir (Türkiye'de mahalle
admin_level=8; admin_level=10 da sorgulanır). Kapı numaraları Geofabrik
turkey-latest.osm.pbf içindeki addr:housenumber etiketleridir. Sokak
çizgileri, haritadaki isimli yol katmanıdır. Çıktı EPSG:4326:
  data/{sehir}_mahalle.parquet
  data/{sehir}_kapi.parquet
  data/{sehir}_sokak.parquet
  data/{sehir}_bina_adres.parquet
"""

from __future__ import annotations

import json
import struct
import time
import zlib
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import requests
import shapely
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box
from shapely.ops import linemerge, polygonize, unary_union

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
RAW = DATA / "address_raw"
HEADERS = {"User-Agent": "mymap-address/1.0 (local research)"}
ENDPOINTS = (
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.openstreetmap.fr/api/interpreter",
)
BBOX = {
    "ankara": (32.50, 39.75, 33.05, 40.12),
    "istanbul": (28.20, 40.80, 29.65, 41.40),
}
METRIC = {"ankara": 32636, "istanbul": 32635}
STREET_SKIP = {"motorway", "motorway_link", "footway", "path", "cycleway", "track", "bridleway", "steps", "service"}
STEP = {"ankara": 0.12, "istanbul": 0.10}


def primary_name(value: object) -> str:
    if value is None or (isinstance(value, float) and value != value):
        return ""
    text = None
    if isinstance(value, dict):
        text = value.get("primary")
    else:
        try:
            text = value["primary"]  # type: ignore[index]
        except (KeyError, TypeError, IndexError):
            text = None
    if not isinstance(text, str):
        return ""
    return text.strip()


def clean(value: object) -> str:
    text = "" if value is None else str(value).strip()
    if text.lower() in {"", "nan", "none"}:
        return ""
    return text


def tiles(bounds: tuple[float, float, float, float], step: float) -> list[tuple[float, float, float, float]]:
    west, south, east, north = bounds
    found = []
    x = west
    while x < east - 1e-9:
        x2 = min(east, x + step)
        y = south
        while y < north - 1e-9:
            y2 = min(north, y + step)
            found.append((x, y, x2, y2))
            y = y2
        x = x2
    return found


def overpass(query: str, cache: Path) -> dict:
    if cache.exists() and cache.stat().st_size > 80:
        return json.loads(cache.read_text(encoding="utf-8"))
    cache.parent.mkdir(parents=True, exist_ok=True)
    last = "yanıt yok"
    for attempt in range(3):
        endpoint = ENDPOINTS[attempt % len(ENDPOINTS)]
        try:
            print(f"    {endpoint.split('/')[2]}", flush=True)
            response = requests.post(endpoint, data={"data": query}, headers=HEADERS, timeout=150)
        except requests.RequestException as exc:
            last = f"{type(exc).__name__}: {exc}"
            print(f"    {last}", flush=True)
            time.sleep(2)
            continue
        if response.status_code == 200 and response.text.startswith("{"):
            payload = response.json()
            stamp = str((payload.get("osm3s") or {}).get("timestamp_osm_base") or "")
            if payload.get("elements") is not None and stamp.startswith("20"):
                cache.write_text(response.text, encoding="utf-8")
                return payload
            last = f"bozuk yanıt {stamp or response.status_code}"
        else:
            last = f"HTTP {response.status_code} {response.text[:160]}"
        print(f"    {last}", flush=True)
        time.sleep(4)
    raise RuntimeError(f"Overpass başarısız: {last}")


def relation_polygon(element: dict):
    rings = []
    lines = []
    for member in element.get("members") or []:
        if member.get("type") != "way" or member.get("role") == "inner":
            continue
        coords = [(point["lon"], point["lat"]) for point in member.get("geometry") or [] if "lon" in point]
        if len(coords) < 2:
            continue
        if len(coords) >= 4 and coords[0] == coords[-1]:
            polygon = Polygon(coords)
            if polygon.is_valid and not polygon.is_empty:
                rings.append(polygon)
            continue
        lines.append(LineString(coords))
    if lines:
        merged = linemerge(lines)
        for polygon in polygonize(merged):
            if not polygon.is_empty:
                rings.append(polygon)
    if not rings:
        return None
    geom = unary_union(rings)
    if geom.geom_type == "Polygon":
        return geom
    if geom.geom_type == "MultiPolygon":
        return geom
    polygons = [part for part in getattr(geom, "geoms", []) if part.geom_type == "Polygon"]
    if not polygons:
        return None
    return polygons[0] if len(polygons) == 1 else MultiPolygon(polygons)


def fetch_mahalle(city: str) -> gpd.GeoDataFrame:
    west, south, east, north = BBOX[city]
    cache = RAW / f"{city}_mahalle.json"
    print(f"  mahalle: {city}")
    if not (cache.exists() and cache.stat().st_size > 80):
        frame = _mahalle_from_pbf(city)
        path = DATA / f"{city}_mahalle.parquet"
        frame.to_parquet(path)
        print(f"  mahalle {len(frame):,} -> {path.name}")
        return frame
    print("  Overpass önbelleği")
    payload = json.loads(cache.read_text(encoding="utf-8"))
    rows = []
    for element in payload.get("elements") or []:
        tags = element.get("tags") or {}
        name = clean(tags.get("name:tr") or tags.get("name") or tags.get("official_name"))
        level = clean(tags.get("admin_level"))
        if not name:
            continue
        if level != "10" and "mahalle" not in name.casefold():
            continue
        geom = relation_polygon(element)
        if geom is None or geom.is_empty:
            continue
        rows.append({"ad": name, "geometry": geom})
    print(f"  relation {len(payload.get('elements') or [])} poligon {len(rows)}")
    if payload.get("elements") and not rows:
        raise RuntimeError("Mahalle geometrisi ayrıştırılamadı")
    if rows:
        frame = gpd.GeoDataFrame(rows, geometry="geometry", crs=4326)
    else:
        frame = gpd.GeoDataFrame(columns=["ad", "geometry"], geometry="geometry", crs=4326)
    if not frame.empty:
        frame["geometry"] = shapely.make_valid(frame.geometry.to_numpy())
        frame = frame[~frame.geometry.is_empty]
        clip = box(west, south, east, north)
        frame = frame[frame.intersects(clip)].copy()
        points = frame.geometry.representative_point()
        frame = frame.assign(_key=frame["ad"].str.casefold() + "|" + points.x.round(3).astype(str) + "|" + points.y.round(3).astype(str))
        frame = frame.drop_duplicates("_key").drop(columns="_key")
    path = DATA / f"{city}_mahalle.parquet"
    frame.to_parquet(path)
    print(f"  mahalle {len(frame):,} -> {path.name}")
    return frame


def _varint(data: bytes, index: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while True:
        byte = data[index]
        index += 1
        value |= (byte & 0x7F) << shift
        if byte < 128:
            return value, index
        shift += 7


def _zigzag(value: int) -> int:
    return (value >> 1) ^ -(value & 1)


def _fields(data: bytes) -> dict[int, list]:
    index = 0
    size = len(data)
    found: dict[int, list] = {}
    while index < size:
        key, index = _varint(data, index)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, index = _varint(data, index)
            found.setdefault(number, []).append(value)
        elif wire == 1:
            found.setdefault(number, []).append(data[index : index + 8])
            index += 8
        elif wire == 2:
            length, index = _varint(data, index)
            found.setdefault(number, []).append(data[index : index + length])
            index += length
        elif wire == 5:
            found.setdefault(number, []).append(data[index : index + 4])
            index += 4
        else:
            raise RuntimeError(f"PBF alan türü okunamadı: {wire}")
    return found


def _packed_ints(blob: bytes) -> list[int]:
    index = 0
    values = []
    size = len(blob)
    while index < size:
        value, index = _varint(blob, index)
        values.append(value)
    return values


def _as_zigzag(values: list) -> list[int]:
    numbers = []
    for value in values:
        if isinstance(value, bytes):
            numbers.extend(_zigzag(item) for item in _packed_ints(value))
        else:
            numbers.append(_zigzag(value))
    return numbers


def _undelta(values: list[int]) -> list[int]:
    total = 0
    decoded = []
    for value in values:
        total += value
        decoded.append(total)
    return decoded


def _iter_blobs(path: Path):
    with path.open("rb") as handle:
        while True:
            raw = handle.read(4)
            if len(raw) < 4:
                return
            length = struct.unpack(">I", raw)[0]
            header_bytes = handle.read(length)
            if len(header_bytes) < length:
                return
            header = _fields(header_bytes)
            datasize = header[3][0]
            blob_bytes = handle.read(datasize)
            if len(blob_bytes) < datasize:
                return
            blob = _fields(blob_bytes)
            kind = header[1][0]
            if 3 in blob:
                payload = zlib.decompress(blob[3][0])
            elif 1 in blob:
                payload = blob[1][0]
            else:
                continue
            yield kind, payload


def _string_table(block: dict[int, list]) -> list[str]:
    table = _fields(block[1][0])
    return [value.decode("utf-8", "replace") for value in table.get(1, [])]


def _city_of(lon: float, lat: float) -> str | None:
    for city, (west, south, east, north) in BBOX.items():
        if west - 0.02 <= lon <= east + 0.02 and south - 0.02 <= lat <= north + 0.02:
            return city
    return None


def _door_record(tags: dict[str, str], lon: float, lat: float) -> dict | None:
    number = clean(tags.get("addr:housenumber"))
    if not number or len(number) > 24 or _city_of(lon, lat) is None:
        return None
    return {
        "kapi": number,
        "sokak": clean(tags.get("addr:street") or tags.get("addr:place")),
        "mahalle": clean(tags.get("addr:neighbourhood") or tags.get("addr:suburb") or tags.get("addr:quarter")),
        "lon": lon,
        "lat": lat,
    }


def _scan_group(group: dict[int, list], strings: list[str], granularity: int, lat_offset: int, lon_offset: int, wanted: set[int], ways: list, collect_coords: dict[int, tuple[int, int]] | None):
    rows = []
    if collect_coords is not None:
        for raw in group.get(2, []):
            dense = _fields(raw)
            ids = _undelta(_as_zigzag(dense.get(1, [])))
            lats = _undelta(_as_zigzag(dense.get(8, [])))
            lons = _undelta(_as_zigzag(dense.get(9, [])))
            for index, node_id in enumerate(ids):
                if node_id in wanted:
                    collect_coords[node_id] = (
                        lon_offset + lons[index] * granularity,
                        lat_offset + lats[index] * granularity,
                    )
        for raw in group.get(1, []):
            node = _fields(raw)
            node_id = _zigzag(node[1][0])
            if node_id in wanted:
                collect_coords[node_id] = (
                    lon_offset + _zigzag(node[9][0]) * granularity,
                    lat_offset + _zigzag(node[8][0]) * granularity,
                )
        return rows
    for raw in group.get(2, []):
        dense = _fields(raw)
        ids = _undelta(_as_zigzag(dense.get(1, [])))
        lats = _undelta(_as_zigzag(dense.get(8, [])))
        lons = _undelta(_as_zigzag(dense.get(9, [])))
        packed = []
        for value in dense.get(10, []):
            packed.extend(_packed_ints(value) if isinstance(value, bytes) else [value])
        cursor = 0
        for index, node_id in enumerate(ids):
            tags = {}
            while cursor + 1 < len(packed) and packed[cursor] != 0:
                key = strings[packed[cursor]]
                value = strings[packed[cursor + 1]]
                tags[key] = value
                cursor += 2
            if cursor < len(packed) and packed[cursor] == 0:
                cursor += 1
            lat_i = lat_offset + lats[index] * granularity
            lon_i = lon_offset + lons[index] * granularity
            if collect_coords is not None and node_id in wanted:
                collect_coords[node_id] = (lon_i, lat_i)
            if "addr:housenumber" in tags:
                record = _door_record(tags, lon_i * 1e-9, lat_i * 1e-9)
                if record is not None:
                    rows.append(record)
    for raw in group.get(1, []):
        node = _fields(raw)
        node_id = _zigzag(node[1][0])
        lat_i = lat_offset + _zigzag(node[8][0]) * granularity
        lon_i = lon_offset + _zigzag(node[9][0]) * granularity
        if collect_coords is not None and node_id in wanted:
            collect_coords[node_id] = (lon_i, lat_i)
        keys = _packed_ints(node[2][0]) if 2 in node and isinstance(node[2][0], bytes) else node.get(2, [])
        vals = _packed_ints(node[3][0]) if 3 in node and isinstance(node[3][0], bytes) else node.get(3, [])
        tags = {strings[key]: strings[val] for key, val in zip(keys, vals)}
        if "addr:housenumber" in tags:
            record = _door_record(tags, lon_i * 1e-9, lat_i * 1e-9)
            if record is not None:
                rows.append(record)
    for raw in group.get(3, []):
        if collect_coords is not None:
            continue
        way = _fields(raw)
        keys = _packed_ints(way[2][0]) if 2 in way and isinstance(way[2][0], bytes) else []
        vals = _packed_ints(way[3][0]) if 3 in way and isinstance(way[3][0], bytes) else []
        tags = {strings[key]: strings[val] for key, val in zip(keys, vals)}
        if "addr:housenumber" not in tags:
            continue
        refs = _undelta(_as_zigzag(way.get(8, [])))
        wanted.update(refs)
        ways.append((tags, refs))
    return rows


def _scan_block(payload: bytes, wanted: set[int], ways: list, collect_coords: dict[int, tuple[int, int]] | None) -> list[dict]:
    block = _fields(payload)
    strings = _string_table(block)
    granularity = block.get(17, [100])[0]
    lat_offset = block.get(19, [0])[0]
    lon_offset = block.get(20, [0])[0]
    rows = []
    for raw in block.get(2, []):
        rows.extend(_scan_group(_fields(raw), strings, granularity, lat_offset, lon_offset, wanted, ways, collect_coords))
    return rows


def _message_tags(message: dict[int, list], strings: list[str]) -> dict[str, str]:
    keys = _packed_ints(message[2][0]) if 2 in message and isinstance(message[2][0], bytes) else []
    vals = _packed_ints(message[3][0]) if 3 in message and isinstance(message[3][0], bytes) else []
    tags = {}
    for key, val in zip(keys, vals):
        if key < len(strings) and val < len(strings):
            tags[strings[key]] = strings[val]
    return tags


def _packed_list(message: dict[int, list], number: int) -> list[int]:
    values = []
    for value in message.get(number, []):
        if isinstance(value, bytes):
            values.extend(_packed_ints(value))
        else:
            values.append(value)
    return values


def _polygon_from_members(members: list[tuple[str, int]], way_refs: dict[int, list[int]], coords: dict[int, tuple[int, int]]):
    rings = []
    lines = []
    for role, way_id in members:
        if role == "inner":
            continue
        refs = way_refs.get(way_id)
        if not refs or len(refs) < 2:
            continue
        if any(ref not in coords for ref in refs):
            continue
        points = [(coords[ref][0] * 1e-9, coords[ref][1] * 1e-9) for ref in refs]
        if len(points) >= 4 and points[0] == points[-1]:
            polygon = Polygon(points)
            if not polygon.is_valid:
                polygon = shapely.make_valid(polygon)
            if polygon.is_empty:
                continue
            if polygon.geom_type == "Polygon":
                rings.append(polygon)
            elif polygon.geom_type == "MultiPolygon":
                rings.extend(part for part in polygon.geoms if not part.is_empty)
            continue
        lines.append(LineString(points))
    if lines:
        merged = linemerge(lines)
        for polygon in polygonize(merged):
            if not polygon.is_empty:
                rings.append(polygon)
    if not rings:
        return None
    geom = unary_union(rings)
    if geom.geom_type in {"Polygon", "MultiPolygon"} and not geom.is_empty:
        return geom
    polygons = [part for part in getattr(geom, "geoms", []) if part.geom_type == "Polygon" and not part.is_empty]
    if not polygons:
        return None
    return polygons[0] if len(polygons) == 1 else MultiPolygon(polygons)


def _mahalle_from_pbf(city: str) -> gpd.GeoDataFrame:
    path = RAW / "turkey-latest.osm.pbf"
    if not path.is_file() or path.stat().st_size < 50_000_000:
        raise RuntimeError("Geofabrik PBF henüz yok: data/address_raw/turkey-latest.osm.pbf")
    print("  mahalle sınırları Geofabrik PBF içinden ayrılıyor")
    relations: list[tuple[str, list[tuple[str, int]]]] = []
    wanted_ways: set[int] = set()
    blocks = 0
    for kind, payload in _iter_blobs(path):
        if kind != b"OSMData":
            continue
        block = _fields(payload)
        strings = _string_table(block)
        for raw_group in block.get(2, []):
            group = _fields(raw_group)
            for raw in group.get(4, []):
                relation = _fields(raw)
                tags = _message_tags(relation, strings)
                if tags.get("boundary") != "administrative":
                    continue
                level = clean(tags.get("admin_level"))
                name = clean(tags.get("name:tr") or tags.get("name") or tags.get("official_name"))
                if not name or (level != "10" and "mahalle" not in name.casefold()):
                    continue
                memids = _undelta(_as_zigzag(relation.get(9, [])))
                types = _packed_list(relation, 10)
                roles = _packed_list(relation, 8)
                members = []
                for index, way_id in enumerate(memids):
                    if index >= len(types) or types[index] != 1:
                        continue
                    role = strings[roles[index]] if index < len(roles) and roles[index] < len(strings) else ""
                    members.append((role, way_id))
                    wanted_ways.add(way_id)
                if members:
                    relations.append((name, members))
        blocks += 1
        if blocks % 400 == 0:
            print(f"    relation geçişi blok {blocks:,} mahalle {len(relations):,}")
    print(f"    mahalle relation {len(relations):,} yol {len(wanted_ways):,}")
    way_refs: dict[int, list[int]] = {}
    blocks = 0
    for kind, payload in _iter_blobs(path):
        if kind != b"OSMData":
            continue
        block = _fields(payload)
        for raw_group in block.get(2, []):
            group = _fields(raw_group)
            for raw in group.get(3, []):
                way = _fields(raw)
                if 1 not in way:
                    continue
                way_id = way[1][0]
                if way_id not in wanted_ways:
                    continue
                way_refs[way_id] = _undelta(_as_zigzag(way.get(8, [])))
        blocks += 1
        if blocks % 400 == 0:
            print(f"    yol geçişi blok {blocks:,} bulunan {len(way_refs):,}")
    wanted_nodes: set[int] = set()
    for refs in way_refs.values():
        wanted_nodes.update(refs)
    print(f"    düğüm {len(wanted_nodes):,}")
    coords: dict[int, tuple[int, int]] = {}
    blocks = 0
    for kind, payload in _iter_blobs(path):
        if kind != b"OSMData":
            continue
        block = _fields(payload)
        granularity = block.get(17, [100])[0]
        lat_offset = block.get(19, [0])[0]
        lon_offset = block.get(20, [0])[0]
        for raw_group in block.get(2, []):
            group = _fields(raw_group)
            for raw in group.get(2, []):
                dense = _fields(raw)
                ids = _undelta(_as_zigzag(dense.get(1, [])))
                lats = _undelta(_as_zigzag(dense.get(8, [])))
                lons = _undelta(_as_zigzag(dense.get(9, [])))
                for index, node_id in enumerate(ids):
                    if node_id in wanted_nodes:
                        coords[node_id] = (
                            lon_offset + lons[index] * granularity,
                            lat_offset + lats[index] * granularity,
                        )
            for raw in group.get(1, []):
                node = _fields(raw)
                node_id = _zigzag(node[1][0])
                if node_id in wanted_nodes:
                    coords[node_id] = (
                        lon_offset + _zigzag(node[9][0]) * granularity,
                        lat_offset + _zigzag(node[8][0]) * granularity,
                    )
        blocks += 1
        if blocks % 400 == 0:
            print(f"    koordinat geçişi blok {blocks:,} bulunan {len(coords):,}")
        if len(coords) >= len(wanted_nodes) and wanted_nodes:
            break
    west, south, east, north = BBOX[city]
    clip = box(west, south, east, north)
    rows = []
    for name, members in relations:
        geom = _polygon_from_members(members, way_refs, coords)
        if geom is None or geom.is_empty or not geom.intersects(clip):
            continue
        rows.append({"ad": name, "geometry": geom})
    print(f"    {city} kesişen mahalle {len(rows):,}")
    if rows:
        frame = gpd.GeoDataFrame(rows, geometry="geometry", crs=4326)
        frame["geometry"] = shapely.make_valid(frame.geometry.to_numpy())
        frame = frame[~frame.geometry.is_empty]
        points = frame.geometry.representative_point()
        frame = frame.assign(_key=frame["ad"].str.casefold() + "|" + points.x.round(3).astype(str) + "|" + points.y.round(3).astype(str))
        frame = frame.drop_duplicates("_key").drop(columns="_key")
    else:
        frame = gpd.GeoDataFrame(columns=["ad", "geometry"], geometry="geometry", crs=4326)
    return frame.reset_index(drop=True)


def extract_doors_from_pbf(path: Path) -> None:
    print("  kapı numaraları Geofabrik PBF içinden ayrılıyor")
    wanted: set[int] = set()
    ways: list[tuple[dict[str, str], list[int]]] = []
    node_rows = []
    blocks = 0
    for kind, payload in _iter_blobs(path):
        if kind != b"OSMData":
            continue
        node_rows.extend(_scan_block(payload, wanted, ways, None))
        blocks += 1
        if blocks % 400 == 0:
            print(f"    ilk geçiş blok {blocks:,} düğüm kapı {len(node_rows):,} hat kapı {len(ways):,}")
    print(f"    hat düğümü {len(wanted):,}")
    coords: dict[int, tuple[int, int]] = {}
    blocks = 0
    for kind, payload in _iter_blobs(path):
        if kind != b"OSMData":
            continue
        _scan_block(payload, wanted, ways, coords)
        blocks += 1
        if blocks % 400 == 0:
            print(f"    ikinci geçiş blok {blocks:,} koordinat {len(coords):,}")
    rows = list(node_rows)
    for tags, refs in ways:
        points = [coords[ref] for ref in refs if ref in coords]
        if not points:
            continue
        lon = sum(point[0] for point in points) / len(points) * 1e-9
        lat = sum(point[1] for point in points) / len(points) * 1e-9
        record = _door_record(tags, lon, lat)
        if record is not None:
            rows.append(record)
    by_city = {city: [] for city in BBOX}
    for record in rows:
        city = _city_of(record["lon"], record["lat"])
        if city is None:
            continue
        by_city[city].append(
            {
                "kapi": record["kapi"],
                "sokak": record["sokak"],
                "mahalle": record["mahalle"],
                "geometry": Point(record["lon"], record["lat"]),
            }
        )
    for city, city_rows in by_city.items():
        if city_rows:
            frame = gpd.GeoDataFrame(city_rows, geometry="geometry", crs=4326)
            frame["x"] = frame.geometry.x.round(6)
            frame["y"] = frame.geometry.y.round(6)
            frame = frame.drop_duplicates(["kapi", "sokak", "x", "y"]).drop(columns=["x", "y"])
        else:
            frame = gpd.GeoDataFrame(columns=["kapi", "sokak", "mahalle", "geometry"], geometry="geometry", crs=4326)
        out = DATA / f"{city}_kapi.parquet"
        frame.to_parquet(out)
        print(f"  kapı {city} {len(frame):,} -> {out.name}")


def fetch_kapi(city: str) -> gpd.GeoDataFrame:
    path = DATA / f"{city}_kapi.parquet"
    ready = all((DATA / f"{name}_kapi.parquet").is_file() for name in BBOX)
    if not ready:
        source = RAW / "turkey-latest.osm.pbf"
        if not source.is_file() or source.stat().st_size < 50_000_000:
            raise RuntimeError("Geofabrik PBF henüz yok: data/address_raw/turkey-latest.osm.pbf")
        extract_doors_from_pbf(source)
    frame = gpd.read_parquet(path)
    if frame.crs is None:
        frame = frame.set_crs(4326)
    print(f"  kapı {len(frame):,}")
    return frame


def load_buildings(city: str) -> gpd.GeoDataFrame:
    frame = gpd.read_parquet(DATA / f"{city}_buildings.parquet", columns=["id", "has_parts", "is_underground", "geometry"])
    if frame.crs is None or frame.crs.to_epsg() != 4326:
        frame = frame.set_crs(4326) if frame.crs is None else frame.to_crs(4326)
    keep = frame.geometry.notna() & ~frame.geometry.is_empty
    if "has_parts" in frame.columns:
        keep &= frame["has_parts"] != True  # noqa: E712
    if "is_underground" in frame.columns:
        keep &= frame["is_underground"] != True  # noqa: E712
    frame = frame.loc[keep, ["id", "geometry"]].copy()
    frame["id"] = frame["id"].astype("string")
    return frame.reset_index(drop=True)


def load_streets(city: str) -> gpd.GeoDataFrame:
    frame = gpd.read_parquet(DATA / f"{city}_roads.parquet", columns=["id", "names", "class", "geometry"])
    if frame.crs is None or frame.crs.to_epsg() != 4326:
        frame = frame.set_crs(4326) if frame.crs is None else frame.to_crs(4326)
    names = [primary_name(value) for value in frame["names"]]
    frame = frame.assign(ad=names)
    frame = frame[(frame["ad"] != "") & ~frame["class"].isin(STREET_SKIP)]
    frame = frame[frame.geometry.notna() & ~frame.geometry.is_empty]
    kinds = frame.geometry.geom_type
    frame = frame[kinds.isin(["LineString", "MultiLineString"])]
    return frame[["id", "ad", "class", "geometry"]].reset_index(drop=True)


def number_key(value: str) -> tuple:
    digits = ""
    for char in value:
        if char.isdigit():
            digits += char
        elif digits:
            break
    return (int(digits) if digits else 10**9, value.casefold())


def join_numbers(values: pd.Series) -> str:
    unique = sorted({clean(value) for value in values if clean(value)}, key=number_key)
    return ", ".join(unique[:8])


def first_text(values: pd.Series) -> str:
    for value in values:
        text = clean(value)
        if text:
            return text
    return ""


def assign_mahalle(points: gpd.GeoDataFrame, mahalle: gpd.GeoDataFrame) -> pd.Series:
    names = pd.Series("", index=points.index, dtype="object")
    if mahalle.empty:
        return names
    work = points[["geometry"]].copy()
    work["row"] = np.arange(len(work))
    areas = mahalle.geometry.area.to_numpy()
    mahalle = mahalle.reset_index(drop=True)
    joined = gpd.sjoin(work, mahalle[["ad", "geometry"]], how="left", predicate="within")
    joined = joined[joined["ad"].notna()].copy()
    if joined.empty:
        return names
    joined["area"] = joined["index_right"].map(lambda index: areas[int(index)])
    joined = joined.sort_values("area").drop_duplicates("row")
    names.iloc[joined["row"].to_numpy()] = joined["ad"].to_numpy()
    return names


def match_doors(buildings: gpd.GeoDataFrame, doors: gpd.GeoDataFrame) -> pd.DataFrame:
    empty = pd.DataFrame({"kapi": "", "sokak": "", "mahalle": ""}, index=buildings.index)
    if doors.empty:
        return empty
    areas = buildings.geometry.area.to_numpy()
    left = doors.reset_index(drop=True)
    right = buildings[["geometry"]].copy()
    right["row"] = np.arange(len(right))
    joined = gpd.sjoin(left, right, how="inner", predicate="intersects")
    if joined.empty:
        return empty
    joined["area"] = joined["row"].map(lambda index: areas[int(index)])
    joined = joined.sort_values("area")
    joined = joined.loc[~joined.index.duplicated(keep="first")]
    grouped = joined.groupby("row").agg(kapi=("kapi", join_numbers), sokak=("sokak", first_text), mahalle=("mahalle", first_text))
    result = empty.copy()
    result.loc[grouped.index, ["kapi", "sokak", "mahalle"]] = grouped[["kapi", "sokak", "mahalle"]]
    return result


def nearest_names(points: gpd.GeoSeries, streets: gpd.GeoDataFrame, city: str) -> np.ndarray:
    names = np.array([""] * len(points), dtype=object)
    if streets.empty or len(points) == 0:
        return names
    metric = METRIC[city]
    street_m = streets.to_crs(metric)
    point_m = gpd.GeoSeries(points, crs=4326).to_crs(metric)
    tree = shapely.STRtree(np.asarray(street_m.geometry.values, dtype=object))
    street_names = street_m["ad"].to_numpy()
    coords = np.asarray(point_m.values, dtype=object)
    for start in range(0, len(coords), 150_000):
        chunk = coords[start : start + 150_000]
        found = tree.query_nearest(chunk, max_distance=150, all_matches=False)
        found = np.asarray(found)
        if found.size == 0:
            continue
        if found.ndim == 1:
            found = found.reshape(2, -1) if found.size % 2 == 0 else np.array([[0], found])
        for src, dst in zip(found[0], found[1]):
            names[start + int(src)] = street_names[int(dst)]
        print(f"    en yakın sokak {min(start + len(chunk), len(coords)):,}/{len(coords):,}")
    return names


def compose(mahalle: str, sokak: str, kapi: str) -> tuple[str, str]:
    place = mahalle
    if place and "mahalle" not in place.casefold():
        place = f"{place} Mahallesi"
    parts = [part for part in (place, sokak) if part]
    if kapi:
        parts.append(f"No: {kapi}")
        kind = "kapi"
    elif mahalle and sokak:
        kind = "sokak"
    elif mahalle:
        kind = "mahalle"
    elif sokak:
        kind = "sokak"
    else:
        kind = ""
    return ", ".join(parts), kind


def address_city(city: str) -> dict[str, int]:
    print(f"=== {city} ===")
    mahalle = fetch_mahalle(city)
    doors = fetch_kapi(city)
    print("  binalar okunuyor")
    buildings = load_buildings(city)
    print(f"  bina {len(buildings):,}")
    points = gpd.GeoDataFrame(geometry=buildings.geometry.representative_point(), crs=4326)
    print("  mahalle eşleşiyor")
    mahalle_name = assign_mahalle(points, mahalle[["ad", "geometry"]] if not mahalle.empty else mahalle)
    print("  kapı numarası eşleşiyor")
    door_match = match_doors(buildings, doors)
    print("  sokaklar okunuyor")
    streets = load_streets(city)
    print(f"  isimli sokak {len(streets):,}")
    print("  sokaklara mahalle yazılıyor")
    street_points = gpd.GeoDataFrame(
        {"id": streets["id"].to_numpy(), "ad": streets["ad"].to_numpy(), "class": streets["class"].to_numpy()},
        geometry=streets.geometry.interpolate(0.5, normalized=True),
        crs=4326,
    )
    street_points["mahalle"] = assign_mahalle(street_points, mahalle[["ad", "geometry"]] if not mahalle.empty else mahalle).to_numpy()
    street_out = streets.drop(columns=["geometry"]).copy()
    street_out["mahalle"] = street_points["mahalle"].to_numpy()
    street_out = gpd.GeoDataFrame(street_out, geometry=streets.geometry, crs=4326)
    street_path = DATA / f"{city}_sokak.parquet"
    street_out.to_parquet(street_path)
    print(f"  sokak katmanı {len(street_out):,} -> {street_path.name}")

    sokak = door_match["sokak"].map(clean)
    missing = sokak == ""
    print(f"  kapıdan sokağı gelen bina {(sokak != '').sum():,}; en yakına kalan {int(missing.sum()):,}")
    nearest = nearest_names(points.geometry[missing], streets[["ad", "geometry"]], city)
    sokak.loc[missing] = nearest
    mahalle_final = mahalle_name.map(clean)
    door_mahalle = door_match["mahalle"].map(clean)
    mahalle_final = mahalle_final.where(mahalle_final != "", door_mahalle)
    kapi = door_match["kapi"].map(clean)
    adres = []
    kinds = []
    for place, street, number in zip(mahalle_final, sokak, kapi):
        text, kind = compose(place, street, number)
        adres.append(text)
        kinds.append(kind)
    enriched = gpd.GeoDataFrame(
        {
            "id": buildings["id"].to_numpy(),
            "mahalle": mahalle_final.to_numpy(),
            "sokak": sokak.to_numpy(),
            "kapi_no": kapi.to_numpy(),
            "adres": adres,
            "adres_tipi": kinds,
        },
        geometry=buildings.geometry,
        crs=4326,
    )
    path = DATA / f"{city}_bina_adres.parquet"
    enriched.to_parquet(path)
    print(f"  adres katmanı -> {path.name}")
    stats = {
        "bina": len(enriched),
        "kapi": int((enriched["adres_tipi"] == "kapi").sum()),
        "sokak": int(((enriched["mahalle"] != "") & (enriched["sokak"] != "") & (enriched["kapi_no"] == "")).sum()),
        "yalniz_mahalle": int(((enriched["mahalle"] != "") & (enriched["sokak"] == "") & (enriched["kapi_no"] == "")).sum()),
        "mahalle": int((enriched["mahalle"] != "").sum()),
    }
    print(
        f"  kapı no {stats['kapi']:,} | mahalle+sokak {stats['sokak']:,} | "
        f"yalnız mahalle {stats['yalniz_mahalle']:,}"
    )
    return stats


def main() -> None:
    RAW.mkdir(parents=True, exist_ok=True)
    print("Adresleme başlıyor")
    report = {city: address_city(city) for city in ("ankara", "istanbul")}
    print()
    print("Rapor")
    print(f"{'Şehir':<12} {'Bina':>10} {'Kapı no':>10} {'Mahalle+sokak':>14} {'Yalnız mahalle':>15}")
    for city, stats in report.items():
        print(
            f"{city:<12} {stats['bina']:10,} {stats['kapi']:10,} "
            f"{stats['sokak']:14,} {stats['yalniz_mahalle']:15,}"
        )


if __name__ == "__main__":
    main()
