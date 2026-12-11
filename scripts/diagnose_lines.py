"""Ankara hat/durak verisinde bozuk koordinatları ve uç değerleri raporlar (yalnızca okur).

Kullanım:  python scripts/diagnose_lines.py
"""
from __future__ import annotations

import math
from pathlib import Path

import geopandas as gpd
import pandas as pd

DATA = Path(__file__).resolve().parents[1] / "data"
KIZILAY = (32.854, 39.921)


def km(lon1, lat1, lon2, lat2) -> float:
    dx = (lon2 - lon1) * 111.32 * math.cos(math.radians((lat1 + lat2) / 2))
    dy = (lat2 - lat1) * 110.57
    return math.hypot(dx, dy)


def main() -> None:
    stops = gpd.read_parquet(DATA / "ankara_duraklar.parquet")
    lines = gpd.read_parquet(DATA / "ankara_hatlar.parquet")
    stops["lon"] = stops.geometry.x
    stops["lat"] = stops.geometry.y
    stops["uzak_km"] = [km(x, y, *KIZILAY) for x, y in zip(stops.lon, stops.lat)]
    print(f"Durak: {len(stops):,}   Hat: {len(lines):,}")
    for limit in (30, 60, 100, 300):
        print(f"  Kızılay'a {limit} km'den uzak durak: {(stops.uzak_km > limit).sum():,}")
    far = stops[stops.uzak_km > 60].sort_values("uzak_km", ascending=False)
    print("\nEn uzak 15 durak (kod, ad, km, lat, lon, kaynak_dosya):")
    for r in far.head(15).itertuples():
        print(f"  {r.kod:>7}  {str(r.ad)[:30]:30}  {r.uzak_km:7.0f}  {r.lat:.4f}  {r.lon:.4f}")

    lines["uzunluk_km"] = [
        sum(km(a[0], a[1], b[0], b[1]) for part in (g.geoms if g.geom_type == "MultiLineString" else [g])
            for a, b in zip(part.coords[:-1], part.coords[1:]))
        for g in lines.geometry
    ]
    print("\nEn uzun 15 hat çizgisi (kod, km, kaynak_dosya):")
    for r in lines.sort_values("uzunluk_km", ascending=False).head(15).itertuples():
        print(f"  {r.kod:>8}  {r.uzunluk_km:7.0f}  {r.kaynak_dosya}")

    def max_jump(g):
        best = 0.0
        for part in (g.geoms if g.geom_type == "MultiLineString" else [g]):
            for a, b in zip(part.coords[:-1], part.coords[1:]):
                best = max(best, km(a[0], a[1], b[0], b[1]))
        return best

    lines["max_atlama_km"] = [max_jump(g) for g in lines.geometry]
    print("\nTek adımda en büyük sıçrama yapan 15 hat (kod, sıçrama km, kaynak_dosya):")
    for r in lines.sort_values("max_atlama_km", ascending=False).head(15).itertuples():
        print(f"  {r.kod:>8}  {r.max_atlama_km:7.1f}  {r.kaynak_dosya}")
    for limit in (3, 5, 10, 20):
        print(f"  >{limit} km sıçrama olan hat: {(lines.max_atlama_km > limit).sum()}")
    print("\nKaynağa göre hat sayısı / medyan uzunluk / >10 km sıçramalı:")
    for name, grp in lines.groupby("kaynak_dosya"):
        print(f"  {name:14} {len(grp):4}  {grp.uzunluk_km.median():6.1f} km  {(grp.max_atlama_km > 10).sum()}")

    hd = DATA / "ankara_hat_duraklar.parquet"
    if hd.exists():
        hd = pd.read_parquet(hd)
        pos = stops.drop_duplicates("kod").set_index("kod")[["lon", "lat"]]
        hd = hd.join(pos, on="durak_no")
        rows = []
        for kod, grp in hd.sort_values(["kod", "sira"]).groupby("kod"):
            g = grp.dropna(subset=["lon"])
            jumps = [km(a.lon, a.lat, b.lon, b.lat) for a, b in zip(g.itertuples(), list(g.itertuples())[1:])]
            rows.append((kod, max(jumps) if jumps else 0, len(grp) - len(g)))
        print("\nEGO durak sırasına göre (resmi sıra) en büyük sıçrama, ilk 10 hat:")
        for kod, j, missing in sorted(rows, key=lambda r: -r[1])[:10]:
            print(f"  {kod:>8}  {j:6.1f} km   koordinatsız durak: {missing}")
        print(f"  >10 km sıçramalı hat (resmi sıra): {sum(1 for r in rows if r[1] > 10)} / {len(rows)}")


if __name__ == "__main__":
    main()
