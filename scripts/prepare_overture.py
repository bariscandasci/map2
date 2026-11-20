"""Yerel Overture Maps ETL.

Ankara ve İstanbul için binalar, seçili yerler ve yolları indirir.
Çıktı yalnızca data/ klasörüne yazılır. Veritabanı bağlantısı yoktur.
Koordinatlar EPSG:4326 (WGS84, boylam/enlem) olarak kaydedilir.
"""

from __future__ import annotations

import gc
import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import geopandas as gpd
import numpy as np
import orjson
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import requests
import shapely
from pyproj import CRS, Transformer

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
RAW_DIR = DATA_DIR / "raw"
STAC_CATALOG_URL = "https://stac.overturemaps.org/catalog.json"
MIN_FREE_BYTES = 3 * 1024**3

# west, south, east, north (boylam/enlem).
# İstanbul kutusu ilin yerleşik alanını kapsar (Silivri'nin Tekirdağ'a
# dayanan en batı köyleri ve Karadeniz ormanının boş kuzeyi dışarıda).
# Ankara kutusu büyükşehir yerleşik alanıdır. İl sınırı ~25.000 km²
# bozkır içerir; binalar + yollar iki formatta bu diskte sığmaz.
PROVINCES = {
    "istanbul": {
        "label": "İstanbul",
        "bbox": (28.20, 40.80, 29.65, 41.40),
    },
    "ankara": {
        "label": "Ankara",
        "bbox": (32.50, 39.75, 33.05, 40.12),
    },
}

LAYERS = (
    ("buildings", "building", None),
    ("places", "place", "places"),
    ("roads", "segment", "roads"),
)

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
PUBLIC_INSTITUTIONS = {
    "government_office",
    "courthouse",
    "embassy",
    "government_department",
    "police_station",
    "fire_station",
    "jail_or_prison",
    "military_base",
    "military_office",
}
PLACE_CATEGORIES = SCHOOLS | HOSPITALS | PUBLIC_INSTITUTIONS


def latest_release() -> str:
    response = requests.get(STAC_CATALOG_URL, timeout=60)
    response.raise_for_status()
    latest = response.json().get("latest")
    if not latest:
        raise RuntimeError("Overture STAC kataloğu latest sürümünü döndürmedi.")
    return str(latest)


def free_bytes() -> int:
    return shutil.disk_usage(DATA_DIR).free


def ensure_disk_space() -> None:
    free = free_bytes()
    if free < MIN_FREE_BYTES:
        raise RuntimeError(
            f"Boş disk {free / 1024**3:.1f} GB. "
            f"En az {MIN_FREE_BYTES / 1024**3:.0f} GB gerekli; indirme durduruldu."
        )


def download_geoparquet(
    overture_type: str,
    bbox: tuple[float, float, float, float],
    dest: Path,
    release: str,
) -> None:
    ensure_disk_space()
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()
    west, south, east, north = bbox
    command = [
        sys.executable,
        "-m",
        "overturemaps",
        "download",
        f"--bbox={west},{south},{east},{north}",
        "-f",
        "geoparquet",
        "--type",
        overture_type,
        "-o",
        str(dest),
        "--release",
        release,
        "--request_timeout",
        "300",
        "--connect_timeout",
        "60",
    ]
    print(f"  CLI: overturemaps download --type={overture_type} --bbox={west},{south},{east},{north}")
    process = subprocess.Popen(
        command,
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    def pump() -> None:
        assert process.stdout is not None
        for line in process.stdout:
            print(line, end="")

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    while process.poll() is None:
        time.sleep(5)
        free = free_bytes()
        size_mb = dest.stat().st_size / 1024**2 if dest.exists() else 0
        print(f"  indirme: {size_mb:.1f} MB, boş disk {free / 1024**3:.1f} GB", flush=True)
        if free < MIN_FREE_BYTES:
            process.kill()
            reader.join(timeout=5)
            raise RuntimeError("Boş disk 3 GB altına indiği için indirme durduruldu.")
    reader.join(timeout=30)
    if process.returncode != 0:
        raise RuntimeError(f"overturemaps download başarısız (çıkış {process.returncode}).")
    if not dest.exists() or dest.stat().st_size == 0:
        raise RuntimeError(f"İndirme dosyası oluşmadı: {dest}")


def _category_tokens(basic_category: object, taxonomy: object) -> set[str]:
    tokens: set[str] = set()
    if isinstance(basic_category, str) and basic_category:
        tokens.add(basic_category)
    if isinstance(taxonomy, dict):
        primary = taxonomy.get("primary")
        if isinstance(primary, str) and primary:
            tokens.add(primary)
        hierarchy = taxonomy.get("hierarchy")
        if hierarchy is not None:
            tokens.update(str(item) for item in hierarchy)
    return tokens


def geopandas_sample(path: Path, rows: int = 50) -> gpd.GeoDataFrame:
    parquet_file = pq.ParquetFile(path)
    try:
        batch = next(parquet_file.iter_batches(batch_size=rows))
    except StopIteration:
        raise RuntimeError(f"Boş parquet: {path}") from None
    table = pa.Table.from_batches([batch], schema=parquet_file.schema_arrow)
    sample_path = path.with_name(path.stem + ".sample.parquet")
    pq.write_table(table, sample_path)
    try:
        return gpd.read_parquet(sample_path)
    finally:
        sample_path.unlink(missing_ok=True)


def bounds_close(left: tuple[float, ...], right: tuple[float, ...], tolerance: float = 1e-5) -> bool:
    return all(abs(a - b) <= tolerance for a, b in zip(left, right))


def schema_with_epsg4326(schema: pa.Schema) -> pa.Schema:
    metadata = dict(schema.metadata or {})
    geo = json.loads(metadata.get(b"geo", b"{}"))
    geo["version"] = geo.get("version", "1.1.0")
    geo["primary_column"] = "geometry"
    column = geo.setdefault("columns", {}).setdefault("geometry", {})
    column["encoding"] = "WKB"
    column["crs"] = CRS.from_epsg(4326).to_json_dict()
    metadata[b"geo"] = json.dumps(geo).encode("utf-8")
    return schema.with_metadata(metadata)


def filter_batch(batch: pa.RecordBatch, kind: str | None) -> pa.RecordBatch:
    if kind == "roads":
        return batch.filter(pc.equal(batch.column("subtype"), "road"))
    if kind == "places":
        categories = batch.column("basic_category").to_pylist()
        taxonomies = batch.column("taxonomy").to_pylist()
        mask = [
            bool(_category_tokens(category, taxonomy) & PLACE_CATEGORIES)
            for category, taxonomy in zip(categories, taxonomies)
        ]
        return batch.filter(pa.array(mask))
    return batch


def transform_batch(batch: pa.RecordBatch, transformer: Transformer) -> pa.RecordBatch:
    geometries = shapely.from_wkb(batch.column("geometry").to_pylist())

    def reproject(coords: np.ndarray) -> np.ndarray:
        x_values, y_values = transformer.transform(coords[:, 0], coords[:, 1])
        return np.column_stack([x_values, y_values])

    transformed = shapely.to_wkb(shapely.transform(geometries, reproject))
    field_index = batch.schema.get_field_index("geometry")
    return batch.set_column(
        field_index,
        "geometry",
        pa.array(transformed, type=batch.schema.field("geometry").type),
    )


def append_geojson_batch(handle, batch: pa.RecordBatch, first: bool) -> bool:
    geometries = shapely.to_geojson(shapely.from_wkb(batch.column("geometry").to_pylist()))
    property_names = [name for name in batch.schema.names if name not in {"geometry", "bbox"}]
    rows = batch.select(property_names).to_pylist()
    for geometry_json, row in zip(geometries, rows):
        feature_id = row.pop("id", None)
        properties = {key: value for key, value in row.items() if value is not None}
        feature_id_text = (
            f'"id":{orjson.dumps(feature_id).decode()},' if feature_id is not None else ""
        )
        prefix = "" if first else ",\n"
        first = False
        handle.write(
            f"{prefix}{{{feature_id_text}"
            f'"type":"Feature","geometry":{geometry_json},'
            f'"properties":{orjson.dumps(properties).decode()}}}'
        )
    return first


def normalize_layer(source: Path, parquet_path: Path, geojson_path: Path, kind: str | None) -> int:
    sample = geopandas_sample(source)
    print(f"  kaynak CRS: {sample.crs}")
    converted = sample.to_crs(4326)
    if converted.crs is None or converted.crs.to_epsg() != 4326:
        raise RuntimeError(f"EPSG:4326 dönüşümü başarısız. Sonuç CRS: {converted.crs}")
    must_reproject = not bounds_close(tuple(sample.total_bounds), tuple(converted.total_bounds))
    if must_reproject:
        print("  koordinatlar EPSG:4326 sistemine projekte ediliyor")
        transformer = Transformer.from_crs(sample.crs, 4326, always_xy=True)
    else:
        print("  koordinatlar zaten WGS84 boylam/enlem; CRS etiketi EPSG:4326 olarak yazılıyor")
        transformer = None
    del sample, converted
    gc.collect()

    parquet_file = pq.ParquetFile(source)
    output_schema = schema_with_epsg4326(parquet_file.schema_arrow)
    seen = 0
    kept = 0
    first_feature = True
    parquet_path.parent.mkdir(parents=True, exist_ok=True)
    with (
        pq.ParquetWriter(parquet_path, output_schema) as writer,
        geojson_path.open("w", encoding="utf-8", newline="\n") as handle,
    ):
        handle.write('{"type":"FeatureCollection","features":[\n')
        for batch in parquet_file.iter_batches(batch_size=20_000):
            seen += batch.num_rows
            filtered = filter_batch(batch, kind)
            if filtered.num_rows == 0:
                continue
            if transformer is not None:
                filtered = transform_batch(filtered, transformer)
            writer.write_batch(filtered)
            first_feature = append_geojson_batch(handle, filtered, first_feature)
            kept += filtered.num_rows
        handle.write("\n]}")

    if kind == "places":
        print(f"  yer filtresi: {seen:,} kayıttan {kept:,} okul/hastane/kamu kurumu")
    elif kind == "roads":
        print(f"  yol filtresi: {seen:,} segmentten {kept:,} yol (subtype=road)")
    check_output_crs(parquet_path)
    print(f"  yazıldı: {parquet_path.name} ve {geojson_path.name} ({kept:,} kayıt)")
    return kept


def check_output_crs(parquet_path: Path) -> None:
    schema = pq.read_schema(parquet_path)
    metadata = schema.metadata or {}
    raw = metadata.get(b"geo")
    if raw is None:
        raise RuntimeError(f"GeoParquet metadata yok: {parquet_path}")
    geometry_meta = json.loads(raw).get("columns", {}).get("geometry")
    if not geometry_meta:
        raise RuntimeError(f"geometry kolonu yok: {parquet_path}")
    crs_meta = geometry_meta.get("crs")
    crs = CRS.from_user_input(crs_meta) if crs_meta is not None else None
    code = crs.to_epsg() if crs is not None else None
    if code != 4326:
        raise RuntimeError(f"{parquet_path.name} CRS EPSG:{code}, beklenen EPSG:4326")
    parquet_file = pq.ParquetFile(parquet_path)
    try:
        batch = next(parquet_file.iter_batches(batch_size=1, columns=["geometry"]))
    except StopIteration:
        return
    if batch.num_rows == 0:
        return
    minx, miny, maxx, maxy = shapely.from_wkb(batch.column("geometry")[0].as_py()).bounds
    if not (
        -180 <= minx <= 180
        and -180 <= maxx <= 180
        and -90 <= miny <= 90
        and -90 <= maxy <= 90
    ):
        raise RuntimeError(
            f"{parquet_path.name} ilk geometri WGS84 dışında: {minx:.4f}, {miny:.4f}"
        )
    sample = geopandas_sample(parquet_path, rows=20)
    code_gp = sample.crs.to_epsg() if sample.crs is not None else None
    if code_gp != 4326:
        raise RuntimeError(f"GeoPandas {parquet_path.name} için EPSG:{code_gp} okudu")
    west, south, east, north = sample.total_bounds
    print(
        f"  GeoPandas doğrulaması: EPSG:4326 "
        f"(batı {west:.4f}, güney {south:.4f}, doğu {east:.4f}, kuzey {north:.4f})"
    )


def count_geojson_features(path: Path) -> int:
    needle = b'"type":"Feature"'
    overlap = len(needle) - 1
    count = 0
    previous = b""
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            data = previous + chunk
            count += data.count(needle)
            previous = data[-overlap:] if overlap else b""
    return count


def summarize() -> None:
    files = sorted(
        path
        for path in DATA_DIR.iterdir()
        if path.is_file() and path.suffix in {".parquet", ".geojson"}
    )
    print()
    print("data/ özeti")
    header = f"{'Dosya':<36} {'Kayıt':>12} {'MB':>10}  CRS"
    print(header)
    print("-" * len(header))
    total_bytes = 0
    for path in files:
        size = path.stat().st_size
        total_bytes += size
        if path.suffix == ".parquet":
            rows = pq.read_metadata(path).num_rows
            crs = "EPSG:4326"
        else:
            rows = count_geojson_features(path)
            crs = "EPSG:4326 (GeoJSON)"
        print(f"{path.name:<36} {rows:>12,} {size / 1024**2:>10.1f}  {crs}")
    print("-" * len(header))
    print(f"{'TOPLAM':<36} {'':>12} {total_bytes / 1024**2:>10.1f}")


def cleanup_raw() -> None:
    if RAW_DIR.exists():
        shutil.rmtree(RAW_DIR)


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    release = latest_release()
    print(f"Overture sürümü: {release}")
    print(f"Çıktı klasörü: {DATA_DIR}")
    print(f"Boş disk: {free_bytes() / 1024**3:.1f} GB")
    for key, info in PROVINCES.items():
        west, south, east, north = info["bbox"]
        print(
            f"  {info['label']}: bbox {west:.2f},{south:.2f},{east:.2f},{north:.2f}"
        )

    for city_key, info in PROVINCES.items():
        for layer_name, overture_type, kind in LAYERS:
            print()
            print(f"=== {info['label']} / {layer_name} ===")
            raw_path = RAW_DIR / f"{city_key}_{layer_name}.parquet"
            parquet_path = DATA_DIR / f"{city_key}_{layer_name}.parquet"
            geojson_path = DATA_DIR / f"{city_key}_{layer_name}.geojson"
            if (
                parquet_path.exists()
                and geojson_path.exists()
                and parquet_path.stat().st_size > 0
                and geojson_path.stat().st_size > 0
            ):
                ready_rows = pq.read_metadata(parquet_path).num_rows
                print(f"  hazır, atlanıyor ({ready_rows:,} kayıt)")
                continue
            download_geoparquet(overture_type, info["bbox"], raw_path, release)
            raw_rows = pq.read_metadata(raw_path).num_rows
            print(f"  ham GeoParquet: {raw_rows:,} kayıt, {raw_path.stat().st_size / 1024**2:.1f} MB")
            normalize_layer(raw_path, parquet_path, geojson_path, kind)
            raw_path.unlink(missing_ok=True)
            state_path = Path(str(raw_path) + ".state")
            state_path.unlink(missing_ok=True)
            gc.collect()
            print(f"  boş disk: {free_bytes() / 1024**3:.1f} GB")

    cleanup_raw()
    summarize()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"HATA: {exc}", file=sys.stderr)
        raise
