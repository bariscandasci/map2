"""Durak sırasından çizilen hatları yol ağına oturtur (A*/Dijkstra en kısa yol).

Girdi : data/ankara_roads.parquet            (Overture yol parçaları)
        data/ankara_hatlar.parquet            (import_ego_network.py çıktısı)
        data/ankara_duraklar.parquet          (konum = gercek|tahmini sütunuyla)
        data/ankara_hat_duraklar.parquet      (parse_ego_schedules.py: resmi durak sırası)
Çıktı : data/ankara_hatlar.parquet            (oturtulan hatların geometrisi değişir,
                                               kaynak_dosya = "yola_oturtuldu")

Yalnızca kaynak_dosya == "durak_sirasi" olan hatlar işlenir (--hepsi ile arşiv
geometrisi olanlar da). Yalnızca konumu GERÇEK olan duraklar ara nokta olur;
tahmini (enterpolasyon) duraklar zaten düz çizgi üzerinde olduğundan atlanır.
Yol bulunamayan durak çiftleri düz çizgiyle bırakılır ve raporlanır.

Kullanım:
  python scripts/snap_lines_to_roads.py [--hepsi] [--limit N] [--hat 525]
"""

from __future__ import annotations

import argparse
import heapq
import math
import shutil
import sys
from collections import Counter, defaultdict
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely
from shapely.geometry import LineString, MultiLineString, Point
from shapely.ops import substring

sys.path.insert(0, str(Path(__file__).resolve().parent))
from import_ego_network import clean_points  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
CITY = "ankara"
UTM = 32636  # UTM 36N: Ankara (32.85°D)
# Otobüsün kullanabileceği yol sınıfları ve maliyet çarpanı (küçük = tercih edilir)
CLASS_COST = {
    "motorway": 0.85, "trunk": 0.85, "primary": 0.9, "secondary": 0.95, "tertiary": 1.0,
    "residential": 1.05, "unclassified": 1.05, "living_street": 1.3, "service": 2.5, "unknown": 1.5,
}
MIN_FACTOR = min(CLASS_COST.values())
SNAP_MAX_M = 200          # durak en yakın yola bundan uzaksa oturtma
DETOUR = 8.0              # yol, kuş uçuşunun bu katından uzunsa vazgeç (düz çizgi bırak)
DETOUR_SLACK_M = 3000
MAX_EXPAND = 300_000


def key(x: float, y: float) -> tuple[int, int]:
    return (round(x * 100), round(y * 100))  # 1 cm duyarlık: Overture bağlantı noktaları birebir aynı


class Graph:
    def __init__(self, roads: gpd.GeoDataFrame):
        self.coords: list[np.ndarray] = []        # segment id -> (n,2) UTM
        self.cost_factor: list[float] = []
        self.adj: dict[tuple[int, int], list[tuple[tuple[int, int], float, int, bool]]] = defaultdict(list)
        self.node_xy: dict[tuple[int, int], tuple[float, float]] = {}
        geoms = []
        for geom, cls in zip(roads.geometry.to_numpy(), roads["class"].to_numpy()):
            factor = CLASS_COST.get(cls if isinstance(cls, str) else "unknown")
            if factor is None:
                continue
            parts = geom.geoms if geom.geom_type == "MultiLineString" else [geom]
            for part in parts:
                if part.length < 0.5:
                    continue
                arr = np.asarray(part.coords)[:, :2]
                sid = len(self.coords)
                self.coords.append(arr)
                self.cost_factor.append(factor)
                a, b = key(*arr[0]), key(*arr[-1])
                if a == b:
                    continue
                self.node_xy[a] = (float(arr[0][0]), float(arr[0][1]))
                self.node_xy[b] = (float(arr[-1][0]), float(arr[-1][1]))
                cost = part.length * factor
                self.adj[a].append((b, cost, sid, True))
                self.adj[b].append((a, cost, sid, False))
                geoms.append((sid, LineString(arr)))
        # Yalnızca en büyük bağlı yol ağı: kopuk küçük parçalara (rampa, servis ucu) oturtma
        main = self._largest_component()
        geoms = [
            (sid, g) for sid, g in geoms
            if key(*self.coords[sid][0]) in main
        ]
        self.sids = np.array([sid for sid, _ in geoms])
        self.tree = shapely.STRtree([g for _, g in geoms])
        self.lines = {sid: g for sid, g in geoms}

    def _largest_component(self) -> set:
        seen: set = set()
        best: set = set()
        for root in self.adj:
            if root in seen:
                continue
            comp = {root}
            stack = [root]
            while stack:
                node = stack.pop()
                for nbr, *_ in self.adj[node]:
                    if nbr not in comp:
                        comp.add(nbr)
                        stack.append(nbr)
            seen |= comp
            if len(comp) > len(best):
                best = comp
        return best

    # --- durak oturtma -------------------------------------------------
    def snap(self, x: float, y: float):
        """(sid, mesafe_boyunca, snap_uzaklığı_m, nokta) ya da None."""
        pt = Point(x, y)
        idx = self.tree.query_nearest(pt, max_distance=SNAP_MAX_M, all_matches=False)
        if len(idx) == 0:
            return None
        sid = int(self.sids[idx[0]])
        line = self.lines[sid]
        along = line.project(pt)
        return sid, along, line.distance(pt), line.interpolate(along)

    # --- yol arama -------------------------------------------------------
    def route(self, waypoints: list[tuple[float, float]], stats: Counter):
        """UTM nokta listesi -> UTM koordinat listeleri (bölünmüş parçalar)."""
        virtual: dict = defaultdict(list)  # sanal düğüm ve gerçek uç düğümlere eklenen kenarlar
        snapped = []
        for n, (x, y) in enumerate(waypoints):
            info = self.snap(x, y)
            if info is None:
                stats["durak_yola_uzak"] += 1
                snapped.append(None)
                continue
            sid, along, _, point = info
            vid = ("v", n)
            line = self.lines[sid]
            total = line.length
            arr = self.coords[sid]
            a, b = key(*arr[0]), key(*arr[-1])
            factor = self.cost_factor[sid]
            toa = np.asarray(substring(line, along, 0).coords)[:, :2] if along > 0.01 else np.asarray([point.coords[0]])
            tob = np.asarray(substring(line, along, total).coords)[:, :2] if total - along > 0.01 else np.asarray([point.coords[0]])
            virtual[vid].append((a, along * factor, toa))
            virtual[a].append((vid, along * factor, toa[::-1]))
            virtual[vid].append((b, (total - along) * factor, tob))
            virtual[b].append((vid, (total - along) * factor, tob[::-1]))
            snapped.append((vid, sid, along, (point.x, point.y)))
        # aynı segmentteki iki durak arasında doğrudan kenar
        for i, p in enumerate(snapped):
            for q in snapped[i + 1 : i + 3]:
                if p and q and p[1] == q[1] and p[0] != q[0]:
                    line = self.lines[p[1]]
                    seg = np.asarray(substring(line, p[2], q[2]).coords)[:, :2]
                    cost = abs(p[2] - q[2]) * self.cost_factor[p[1]]
                    virtual[p[0]].append((q[0], cost, seg))
                    virtual[q[0]].append((p[0], cost, seg[::-1]))

        parts: list[list[np.ndarray]] = []
        current: list[np.ndarray] = []
        previous = None
        for item in snapped:
            if item is None:
                continue
            if previous is not None:
                path = self._astar(previous[0], item[0], previous[3], item[3], virtual)
                if path is None:
                    stats["cift_yol_yok"] += 1
                    if current:
                        parts.append(current)
                    current = []  # düz çizgiyle uydurma: boşluk bırak
                else:
                    current.extend(path)
                    stats["cift_oturtuldu"] += 1
            previous = item
        if current:
            parts.append(current)
        out = []
        for part in parts:
            coords = erase_backtracks(np.vstack(part))
            if len(coords) >= 2:
                out.append(coords)
        return out

    def _edges(self, node, virtual):
        for nbr, cost, sid, forward in self.adj.get(node, ()):
            yield nbr, cost, ("s", sid, forward)
        for nbr, cost, arr in virtual.get(node, ()):
            yield nbr, cost, ("v", arr)

    def _astar(self, start, goal, start_xy, goal_xy, virtual):
        gx, gy = goal_xy
        limit = math.hypot(gx - start_xy[0], gy - start_xy[1]) * DETOUR + DETOUR_SLACK_M

        def xy_of(node):
            return node_xy_virtual.get(node) or self.node_xy[node]

        node_xy_virtual = {start: start_xy, goal: goal_xy}
        best = {start: 0.0}
        came: dict = {}
        tick = 0
        heap = [(0.0, 0, 0.0, start)]
        expanded = 0
        while heap:
            _, _, g, node = heapq.heappop(heap)
            if node == goal:
                return self._unwind(came, start, goal)
            if g > best.get(node, math.inf):
                continue
            expanded += 1
            if expanded > MAX_EXPAND:
                return None
            for nbr, cost, via in self._edges(node, virtual):
                ng = g + cost
                if ng > limit or ng >= best.get(nbr, math.inf):
                    continue
                best[nbr] = ng
                came[nbr] = (node, via)
                x, y = (nbr_xy := (node_xy_virtual.get(nbr) or self.node_xy.get(nbr) or (gx, gy)))
                h = math.hypot(gx - x, gy - y) * MIN_FACTOR
                tick += 1
                heapq.heappush(heap, (ng + h, tick, ng, nbr))
        return None

    def _unwind(self, came, start, goal):
        pieces = []
        node = goal
        while node != start:
            prev, via = came[node]
            if via[0] == "s":
                arr = self.coords[via[1]]
                pieces.append(arr if via[2] else arr[::-1])
            else:
                pieces.append(via[1])
            node = prev
        pieces.reverse()
        return pieces


def erase_backtracks(coords: np.ndarray, tol: float = 0.05, max_spur: float = 400.0) -> np.ndarray:
    """Durağa girip aynı yoldan geri dönen KISA (<= max_spur m) sivri çıkıntıları siler.

    Uzun gidiş-dönüş (aynı yoldan dönen hat) korunur."""
    pts = [coords[0]]
    for point in coords[1:]:
        if np.any(np.abs(pts[-1] - point) >= tol):
            pts.append(point)

    def close(p, q) -> bool:
        return bool(np.all(np.abs(p - q) < tol))

    i = 1
    while i < len(pts) - 1:
        if close(pts[i - 1], pts[i + 1]):
            m = 1
            while i - m - 1 >= 0 and i + m + 1 < len(pts) and close(pts[i - m - 1], pts[i + m + 1]):
                m += 1
            length = sum(float(np.hypot(*(pts[k + 1] - pts[k]))) for k in range(i - m, i))
            if length <= max_spur:
                del pts[i - m + 1 : i + m + 1]
                i = max(1, i - m)
                continue
        i += 1
    return np.array(pts)


def waypoints_for(code: str, order: pd.DataFrame, stop_xy: pd.DataFrame, stats: Counter, estimated: bool = False):
    """Resmi sıradaki durak konumları -> (boylam, enlem) parçaları (hatalı noktalar ayıklı).

    estimated=False: yalnızca GERÇEK konumlu duraklar; True: tahmini olanlar da dahil."""
    rows = order[order["kod"] == code].sort_values("sira")
    points = []
    for no in rows["durak_no"]:
        if no in stop_xy.index and (estimated or stop_xy.at[no, "konum"] == "gercek"):
            point = (stop_xy.at[no, "lon"], stop_xy.at[no, "lat"])
            if not points or points[-1] != point:
                points.append(point)
    return clean_points(points, stats)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hepsi", action="store_true", help="arşiv geometrisi olan hatları da yeniden çiz")
    parser.add_argument("--limit", type=int, help="yalnızca ilk N hat (deneme)")
    parser.add_argument("--hat", help="yalnızca bu hat kodu")
    args = parser.parse_args()

    for name in ("roads", "hatlar", "duraklar", "hat_duraklar"):
        if not (DATA / f"{CITY}_{name}.parquet").exists():
            sys.exit(f"Eksik: data/{CITY}_{name}.parquet")

    print("Yol ağı okunuyor…")
    roads = gpd.read_parquet(DATA / f"{CITY}_roads.parquet", columns=["class", "geometry"]).to_crs(UTM)
    graph = Graph(roads)
    print(f"  {len(graph.coords):,} yol parçası, {len(graph.node_xy):,} kavşak")

    lines = gpd.read_parquet(DATA / f"{CITY}_hatlar.parquet")
    stops = gpd.read_parquet(DATA / f"{CITY}_duraklar.parquet")
    if "konum" not in stops.columns:
        sys.exit("duraklar'da 'konum' sütunu yok: önce import_ego_network.py'yi yeniden çalıştırın.")
    stop_xy = stops.drop_duplicates("kod").set_index("kod")
    stop_xy = pd.DataFrame({"konum": stop_xy["konum"], "lon": stop_xy.geometry.x, "lat": stop_xy.geometry.y})
    order = pd.read_parquet(DATA / f"{CITY}_hat_duraklar.parquet")
    order["durak_no"] = order["durak_no"].astype(str)
    order["kod"] = order["kod"].astype(str)

    todo = lines.index[(lines["kaynak_dosya"] == "durak_sirasi") | (args.hepsi & lines["kaynak_dosya"].ne("yola_oturtuldu"))]
    if args.hat:
        todo = [i for i in todo if str(lines.at[i, "kod"]) == args.hat]
    if args.limit:
        todo = list(todo)[: args.limit]
    print(f"{len(todo)} hat işlenecek.")

    stats: Counter = Counter()
    changed = 0
    backup = DATA / "backup" / f"{CITY}_hatlar_oturtma_oncesi.parquet"
    if not backup.exists():
        backup.parent.mkdir(exist_ok=True)
        shutil.copy2(DATA / f"{CITY}_hatlar.parquet", backup)
    for number, idx in enumerate(todo, 1):
        code = str(lines.at[idx, "kod"])
        parts = waypoints_for(code, order, stop_xy, stats)
        if not parts:  # yeterli gerçek durak yok: tahmini konumlu duraklarla dene
            parts = waypoints_for(code, order, stop_xy, stats, estimated=True)
            if parts:
                stats["hat_tahmini_duraklarla"] += 1
        pieces = []
        for part in parts:
            utm = gpd.GeoSeries([Point(p) for p in part], crs=4326).to_crs(UTM)
            routed = graph.route([(p.x, p.y) for p in utm], stats)
            pieces.extend(routed)
        if not pieces:
            stats["hat_degismedi"] += 1
            continue
        back = []
        for coords in pieces:
            series = gpd.GeoSeries([LineString(coords)], crs=UTM).to_crs(4326)
            back.append(series.iloc[0])
        lines.at[idx, "geometry"] = back[0] if len(back) == 1 else MultiLineString([g for g in back])
        lines.at[idx, "kaynak_dosya"] = "yola_oturtuldu"
        changed += 1
        if number % 25 == 0 or number == len(todo):
            print(f"  [{number}/{len(todo)}] {code}")
    # Hâlâ durak sırasından düz çizilmiş hatlar: koordinatlar güvenilmez (hepsi tahmini/yığılmış),
    # uydurma çizgi göstermek yerine ilk durakta küçük bir işaret bırak (hat aranabilir kalır).
    unknown = lines.index[lines["kaynak_dosya"] == "durak_sirasi"] if not (args.hat or args.limit) else []
    for idx in unknown:
        geom = lines.at[idx, "geometry"]
        first = next(iter(geom.geoms)).coords[0] if geom.geom_type == "MultiLineString" else geom.coords[0]
        lines.at[idx, "geometry"] = LineString([first, (first[0] + 0.00003, first[1])])
        lines.at[idx, "kaynak_dosya"] = "geometri_yok"
    stats["hat_guzergah_bilinmiyor"] = len(unknown)
    lines = gpd.GeoDataFrame(lines, geometry="geometry", crs=4326)
    lines.to_parquet(DATA / f"{CITY}_hatlar.parquet")
    print(f"\nBitti: {changed} hat yola oturtuldu.")
    for key_, value in stats.items():
        print(f"  {key_}: {value}")
    print(f"  yedek: {backup}")


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    main()
