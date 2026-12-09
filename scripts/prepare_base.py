"""Ankara altlığı için Overture su, arazi kullanımı ve yer adı katmanları.

Overture'ün herkese açık S3 deposundan doğrudan okur (STAC kataloğu
gerekmez). Çıktı yalnızca data/ klasörüne yazılır, EPSG:4326:
  data/ankara_water.parquet     kind, name, geometry
  data/ankara_landuse.parquet   kind, name, geometry
  data/ankara_labels.parquet    kind, name, rank, geometry
"""

from __future__ import annotations

import sys
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pyarrow.compute as pc
import pyarrow.dataset as ds
import pyarrow.fs as pafs
import requests
import shapely

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
BBOX = (32.50, 39.75, 33.05, 40.12)  # prepare_overture.py ile aynı Ankara kutusu
FALLBACK_RELEASE = "2026-11-18.0"
BUCKET = "overturemaps-us-west-2/release"

WATER_SKIP = {"swimming_pool", "reflecting_pool", "wastewater", "basin", "drain", "ditch"}

LAND_USE_KIND = {
    "park": "park",
    "garden": "park",
    "playground": "park",
    "golf_course": "park",
    "recreation_ground": "park",
    "nature_reserve": "park",
    "dog_park": "park",
    "pitch": "sports",
    "track": "sports",
    "stadium": "sports",
    "grass": "grass",
    "meadow": "grass",
    "greenfield": "grass",
    "village_green": "grass",
    "cemetery": "cemetery",
    "grave_yard": "cemetery",
    "farmland": "farm",
    "orchard": "farm",
    "vineyard": "farm",
    "farmyard": "farm",
    "plant_nursery": "farm",
    "greenhouse_horticulture": "farm",
    "industrial": "industrial",
    "quarry": "industrial",
    "landfill": "industrial",
    "railway": "industrial",
    "brownfield": "industrial",
    "commercial": "commercial",
    "retail": "commercial",
    "school": "campus",
    "university": "campus",
    "college": "campus",
    "kindergarten": "campus",
    "hospital": "campus",
    "military": "military",
}
LAND_COVER_KIND = {"forest": "forest", "wetland": "wetland", "grass": "grass", "crop": "farm"}


def release() -> str:
    try:
        response = requests.get("https://stac.overturemaps.org/catalog.json", timeout=20)
        response.raise_for_status()
        latest = response.json().get("latest")
        if latest:
            return str(latest)
    except Exception as error:  # noqa: BLE001
        print(f"  STAC erişilemedi ({type(error).__name__}); {FALLBACK_RELEASE} kullanılıyor")
    return FALLBACK_RELEASE


def fetch(theme: str, kind: str, rel: str, columns: list[str]) -> gpd.GeoDataFrame:
    west, south, east, north = BBOX
    system = pafs.S3FileSystem(anonymous=True, region="us-west-2")
    dataset = ds.dataset(f"{BUCKET}/{rel}/theme={theme}/type={kind}/", filesystem=system, partitioning="hive")
    box = (
        (pc.field("bbox", "xmin") <= east)
        & (pc.field("bbox", "xmax") >= west)
        & (pc.field("bbox", "ymin") <= north)
        & (pc.field("bbox", "ymax") >= south)
    )
    table = dataset.to_table(filter=box, columns=columns + ["geometry"])
    frame = table.to_pandas()
    geometry = gpd.GeoSeries.from_wkb(frame.pop("geometry"), crs="EPSG:4326")
    result = gpd.GeoDataFrame(frame, geometry=geometry, crs="EPSG:4326")
    result = result[result.geometry.notna() & ~result.geometry.is_empty]
    # Bazı arazi örtüsü poligonları kutunun çok dışına taşar; karo sayısı patlamasın.
    return gpd.clip(result, shapely.box(west, south, east, north), keep_geom_type=result.geom_type.str.replace("Multi", "").nunique() == 1)


def primary(value: object) -> str | None:
    if isinstance(value, dict):
        text = value.get("primary")
        if isinstance(text, str) and text.strip():
            return text.strip()
    return None


def water(rel: str) -> gpd.GeoDataFrame:
    frame = fetch("base", "water", rel, ["names", "subtype", "class"])
    frame = frame[~frame["class"].isin(WATER_SKIP)].copy()
    frame["kind"] = frame["subtype"].fillna("water")
    frame["name"] = frame["names"].map(primary)
    return frame[["kind", "name", "geometry"]]


def landuse(rel: str) -> gpd.GeoDataFrame:
    use = fetch("base", "land_use", rel, ["names", "class"])
    use["kind"] = use["class"].map(LAND_USE_KIND)
    use["name"] = use["names"].map(primary)
    cover = fetch("base", "land_cover", rel, ["subtype"])
    cover["kind"] = cover["subtype"].map(LAND_COVER_KIND)
    cover["name"] = None
    both = [item[["kind", "name", "geometry"]].dropna(subset=["kind"]) for item in (cover, use)]
    return pd.concat(both, ignore_index=True)  # arazi örtüsü altta, kullanımı üstte


def labels(rel: str) -> gpd.GeoDataFrame:
    frame = fetch(
        "divisions", "division", rel,
        ["names", "subtype", "class", "local_type", "population"],
    )
    rows = []
    for row in frame.to_dict("records"):
        name = primary(row["names"])
        if not name:
            continue
        subtype, cls = row["subtype"], row["class"]
        population = float(row["population"]) if pd.notna(row["population"]) else 0.0
        local = " ".join(str(item[1]) for item in (row["local_type"] if row["local_type"] is not None else []))
        if subtype == "county":
            kind = "ilce"
        elif subtype == "locality":
            kind = "sehir" if cls in {"city", "town"} else "koy"
        elif subtype == "macrohood" and not name.endswith("Mahallesi"):
            kind = "semt"
        elif subtype == "microhood" and "quarter" in local:
            kind = "semt_kucuk"
        else:
            continue
        rows.append({"kind": kind, "name": name, "rank": population, "geometry": row["geometry"]})
    result = gpd.GeoDataFrame(rows, geometry="geometry", crs="EPSG:4326")
    result = result.sort_values("rank", ascending=False).drop_duplicates(["kind", "name"], keep="first")
    # İlçe adıyla aynı olan şehir/semt/köy kayıtları haritada çift yazı yaratır.
    counties = set(result.loc[result["kind"] == "ilce", "name"])
    same = (result["kind"] != "ilce") & result["name"].isin(counties)
    result = result[~same]
    # Aynı adlı semt ve küçük semt kaydı da tek yazılsın.
    return result.drop_duplicates("name", keep="first")


def main() -> None:
    DATA.mkdir(exist_ok=True)
    rel = release()
    print(f"Overture sürümü: {rel}")
    for name, builder in (("water", water), ("landuse", landuse), ("labels", labels)):
        print(f"=== {name} ===", flush=True)
        frame = builder(rel)
        path = DATA / f"ankara_{name}.parquet"
        frame.to_parquet(path)
        print(f"  {len(frame):,} kayıt -> {path.name}  {frame['kind'].value_counts().to_dict()}", flush=True)


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    main()
