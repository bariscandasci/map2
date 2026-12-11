"""Önceden toplanmış EGO toplu taşıma ağını (transit_network*.json) projeye alır.

Kullanım:
  python scripts/import_ego_network.py KLASOR [--dolmus]

KLASOR içinde şunlar olmalı:
  transit_network.json           {"stops": [...], "lines": [...]}
  transit_network_geometry.json  {"ego_line_101": [[enlem, boylam], ...], ...}
  dolmus_lines.json              (yalnızca --dolmus ile okunur)

Çıktı (EPSG:4326, mevcut dosyaların yerine geçer; eskiler data/backup/ altına
kopyalanır):
  data/ankara_duraklar.parquet
  data/ankara_hatlar.parquet
Geometrisi olmayan hatlar, durak sırasından düz çizgiyle çizilir
(kaynak_dosya = "durak_sirasi"); gerçek güzergah olmadığı için bunu not edin.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import sys
from collections import Counter
from pathlib import Path

import geopandas as gpd
import pandas as pd
from shapely.geometry import LineString, MultiLineString, Point

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
CITY = "ankara"
KNOWN_MODES = {"otobus", "metrobus", "metro", "tramvay", "banliyo", "funikuler", "diger"}
MODE_ALIASES = {
    "bus": "otobus",
    "otobüs": "otobus",
    "rail": "metro",
    "subway": "metro",
    "tram": "tramvay",
    "train": "banliyo",
    "ankaray": "metro",
}
# Bir durak birden çok hatta geçerse en "ağır" modu alır.
MODE_PRIORITY = ["metro", "tramvay", "banliyo", "metrobus", "funikuler", "otobus", "diger"]
KIZILAY = (32.854, 39.921)
MAX_RADIUS_KM = 130   # Ankara il sınırı Kızılay'dan ~120 km'yi geçmez; ötesi başka şehir/hatalı koordinat
MAX_HOP_KM = 25       # iki ardışık durak/nokta arası bundan uzaksa çizgiyi orada kes
SPIKE_KM = 10         # iki komşusundan da bu kadar uzak tek nokta = hatalı koordinat, at
COLUMNS = ["sehir", "ad", "kod", "mod", "yon", "asama", "kaynak", "kaynak_dosya", "konum", "geometry"]
ESTIMATED_SOURCES = {"enterpolasyon", "ekstrapolasyon"}  # iki gerçek durak arasına eşit aralıkla konmuş tahmini konumlar


def load(path: Path):
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def normalize_mode(value: object) -> str:
    text = str(value or "").strip().lower()
    text = MODE_ALIASES.get(text, text)
    return text if text in KNOWN_MODES else "diger"


def as_list(value) -> list[dict]:
    if isinstance(value, dict):
        return [dict(item, id=item.get("id", key)) for key, item in value.items()]
    return list(value or [])


def valid_coord(lat, lng) -> bool:
    try:
        lat, lng = float(lat), float(lng)
    except (TypeError, ValueError):
        return False
    return 35 <= lat <= 43 and 25 <= lng <= 45  # Türkiye kutusu; yer değiştirmiş enlem/boylamı yakalar


def km(a: tuple[float, float], b: tuple[float, float]) -> float:
    """(boylam, enlem) iki nokta arası yaklaşık km."""
    dx = (b[0] - a[0]) * 111.32 * math.cos(math.radians((a[1] + b[1]) / 2))
    dy = (b[1] - a[1]) * 110.57
    return math.hypot(dx, dy)


def in_province(point: tuple[float, float]) -> bool:
    return km(point, KIZILAY) <= MAX_RADIUS_KM


def clean_points(points: list[tuple[float, float]], stats: Counter) -> list[list[tuple[float, float]]]:
    """İl dışı noktaları, tek başına sıçrayan hatalı noktaları atar; çok uzun adımlarda çizgiyi böler."""
    kept = [pt for pt in points if in_province(pt)]
    stats["points_outside"] += len(points) - len(kept)
    changed = True
    while changed and len(kept) >= 3:
        changed = False
        for i in range(1, len(kept) - 1):
            before, after = km(kept[i - 1], kept[i]), km(kept[i], kept[i + 1])
            if before > SPIKE_KM and after > SPIKE_KM and km(kept[i - 1], kept[i + 1]) < min(before, after) * 0.5:
                del kept[i]
                stats["points_spike"] += 1
                changed = True
                break
    parts: list[list[tuple[float, float]]] = []
    current: list[tuple[float, float]] = []
    for pt in kept:
        if current and km(current[-1], pt) > MAX_HOP_KM:
            parts.append(current)
            current = []
            stats["segments_cut"] += 1
        current.append(pt)
    parts.append(current)
    return [part for part in parts if len(part) >= 2]


def to_geometry(parts: list[list[tuple[float, float]]]):
    lines = [LineString(part) for part in parts]
    if not lines:
        return None
    return lines[0] if len(lines) == 1 else MultiLineString(lines)


def line_geometry(raw, stats: Counter | None = None):
    """[[enlem, boylam], ...] ya da bu listelerin listesi -> shapely çizgi."""
    if not raw:
        return None
    stats = stats if stats is not None else Counter()
    parts = raw if isinstance(raw[0][0], (list, tuple)) else [raw]
    pieces: list[list[tuple[float, float]]] = []
    for part in parts:
        points = [(float(lng), float(lat)) for lat, lng in part if valid_coord(lat, lng)]
        pieces.extend(clean_points(points, stats))
    return to_geometry(pieces)


def build(network: dict, geometry: dict, source_label: str) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame, dict]:
    stops = as_list(network.get("stops"))
    lines = as_list(network.get("lines"))
    report: dict = {"stops_in": len(stops), "lines_in": len(lines)}

    stats: Counter = Counter()
    # OSM'den gelen demiryolu ilişkileri ("LINE 123…") EGO hattı değildir; atla.
    osm_lines = [line for line in lines if str(line.get("hatNo") or "").upper().startswith("LINE")]
    lines = [line for line in lines if line not in osm_lines]
    report["lines_osm_dropped"] = len(osm_lines)

    coords: dict[str, tuple[float, float]] = {}
    far = 0
    for stop in stops:
        if valid_coord(stop.get("lat"), stop.get("lng")):
            point = (float(stop["lng"]), float(stop["lat"]))
            if in_province(point):
                coords[str(stop["id"])] = point
            else:
                far += 1
    report["stops_no_coord"] = len(stops) - len(coords) - far
    report["stops_outside_province"] = far

    stop_modes: dict[str, set[str]] = {}
    for line in lines:
        mode = normalize_mode(line.get("mode"))
        for stop_id in line.get("stopIds") or []:
            stop_modes.setdefault(str(stop_id), set()).add(mode)

    osm_only = {str(i) for line in osm_lines for i in line.get("stopIds") or []} - set(stop_modes)
    report["stops_osm_rail_dropped"] = len(osm_only)

    stop_rows = []
    for stop in stops:
        stop_id = str(stop["id"])
        if stop_id not in coords or stop_id in osm_only:
            continue
        modes = stop_modes.get(stop_id, {"otobus"})
        mode = next(item for item in MODE_PRIORITY if item in modes)
        stop_rows.append({
            "sehir": CITY,
            "ad": (stop.get("name") or "").strip() or None,
            "kod": stop_id.removeprefix("ego_"),
            "mod": mode,
            "yon": None,
            "asama": None,
            "kaynak": "ego",
            "kaynak_dosya": source_label,
            "konum": "tahmini" if stop.get("coordSource") in ESTIMATED_SOURCES else "gercek",
            "geometry": Point(coords[stop_id]),
        })
    report["stops_without_line"] = sum(1 for stop in stops if str(stop["id"]) not in stop_modes)

    line_rows = []
    from_geometry = from_stops = skipped = 0
    for line in lines:
        geom = line_geometry(geometry.get(str(line.get("id"))), stats)
        file_note = source_label
        if geom is not None:
            from_geometry += 1
        else:
            points = [coords[str(item)] for item in line.get("stopIds") or [] if str(item) in coords]
            geom = to_geometry(clean_points(points, stats))
            if geom is not None:
                file_note = "durak_sirasi"
                from_stops += 1
            else:
                skipped += 1
                continue
        line_rows.append({
            "sehir": CITY,
            "ad": (line.get("name") or "").strip() or None,
            "kod": str(line.get("hatNo") or str(line.get("id", "")).removeprefix("ego_line_")),
            "mod": normalize_mode(line.get("mode")),
            "yon": None,
            "asama": "dogrulandi" if line.get("verified") else "dogrulanmadi",
            "kaynak": "ego",
            "kaynak_dosya": file_note,
            "konum": None,
            "geometry": geom,
        })
    report.update(lines_geometry=from_geometry, lines_from_stops=from_stops, lines_skipped=skipped)
    report.update(dict(stats))
    stops_frame = gpd.GeoDataFrame(stop_rows, columns=COLUMNS, geometry="geometry", crs=4326)
    lines_frame = gpd.GeoDataFrame(line_rows, columns=COLUMNS, geometry="geometry", crs=4326)
    return stops_frame, lines_frame, report


def backup(path: Path) -> None:
    if not path.is_file():
        return
    target = DATA / "backup"
    target.mkdir(exist_ok=True)
    destination = target / path.name
    if destination.exists():  # ilk yedeği (OSM) ezme
        return
    shutil.copy2(path, destination)
    print(f"  yedek: {destination.relative_to(ROOT)}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path, help="transit_network*.json dosyalarının klasörü")
    parser.add_argument("--dolmus", action="store_true", help="dolmus_lines.json'u da ekle")
    parser.add_argument("--dry-run", action="store_true", help="yazmadan yalnızca rapor ver")
    args = parser.parse_args()

    network = load(args.folder / "transit_network.json")
    geometry = load(args.folder / "transit_network_geometry.json")
    label = "EGO (kullanıcı arşivi)"
    stops, lines, report = build(network, geometry, label)
    if args.dolmus:
        extra = load(args.folder / "dolmus_lines.json")
        extra_stops, extra_lines, extra_report = build(extra, {}, label + " dolmuş")
        extra_stops["mod"] = "diger"
        extra_lines["mod"] = "diger"
        known = set(stops["kod"])
        extra_stops = extra_stops[~extra_stops["kod"].isin(known)]
        stops = gpd.GeoDataFrame(
            pd.concat([stops, extra_stops], ignore_index=True), geometry="geometry", crs=4326
        )
        lines = gpd.GeoDataFrame(
            pd.concat([lines, extra_lines], ignore_index=True), geometry="geometry", crs=4326
        )
        report["dolmus"] = extra_report

    print("Rapor")
    for key, value in report.items():
        print(f"  {key}: {value}")
    print(f"  durak konumu:  {dict(Counter(stops['konum']))}")
    print(f"  durak modları: {dict(Counter(stops['mod']))}")
    print(f"  hat modları:   {dict(Counter(lines['mod']))}")
    print(f"  hat doğrulama: {dict(Counter(lines['asama']))}")
    if args.dry_run:
        print("Dry-run: dosya yazılmadı.")
        return

    DATA.mkdir(exist_ok=True)
    for name, frame in (("duraklar", stops), ("hatlar", lines)):
        path = DATA / f"{CITY}_{name}.parquet"
        backup(path)
        frame.to_parquet(path)
        print(f"  yazıldı: {path.name}  {len(frame):,} kayıt")


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    main()
