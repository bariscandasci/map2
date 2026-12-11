"""collect_ego_schedules.py'nin kaydettiği hat sayfalarını tablolara çevirir.

Kullanım:
  python scripts/parse_ego_schedules.py [data/ego_raw]

Çıktı (data/ altında):
  ankara_hat_bilgi.parquet     kod, ad, kalkis, varis, mesafe_km, sure_dk, tur, kaynak_dosya
  ankara_saatler.parquet       kod, gun (hafta_ici|cumartesi|pazar), sira, saat, not
  ankara_hat_duraklar.parquet  kod, sira, durak_no, durak_ad, adres

Saatler önce HTML tablosundan okunur; tablo bulunamazsa düz yazı dosyasından
(.txt) bloklara ayırarak okunur ve o hat "txt" olarak işaretlenir (daha az güvenilir).
"""

from __future__ import annotations

import re
import sys
from html.parser import HTMLParser
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
DAYS = ("hafta_ici", "cumartesi", "pazar")
DAY_WORDS = ("hafta içi", "cumartesi", "pazar")
TIME = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")


def fold(text: str) -> str:
    return (
        text.replace("İ", "i").replace("I", "ı").lower().replace(" ", " ").strip()
    )


class TableParser(HTMLParser):
    """<table> içeriklerini satır/hücre metni olarak toplar (iç içe tablo yok sayılır)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._rows: list[list[str]] | None = None
        self._cell: list[str] | None = None
        self._row: list[str] | None = None
        self._depth = 0

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._depth += 1
            if self._depth == 1:
                self._rows = []
        elif self._depth == 1:
            if tag == "tr":
                self._row = []
            elif tag in {"td", "th"} and self._row is not None:
                self._cell = []
            elif tag in {"br", "p", "div", "li"} and self._cell is not None:
                self._cell.append("\n")

    def handle_endtag(self, tag):
        if tag == "table":
            if self._depth == 1 and self._rows is not None:
                self.tables.append(self._rows)
                self._rows = None
            self._depth = max(0, self._depth - 1)
        elif self._depth == 1:
            if tag in {"td", "th"} and self._cell is not None and self._row is not None:
                self._row.append("".join(self._cell).strip())
                self._cell = None
            elif tag == "tr" and self._row is not None and self._rows is not None:
                if self._row:
                    self._rows.append(self._row)
                self._row = None
            elif tag in {"p", "div", "li"} and self._cell is not None:
                self._cell.append("\n")

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def tables_of(html: str) -> list[list[list[str]]]:
    parser = TableParser()
    parser.feed(html)
    return parser.tables


def times_in(text: str) -> list[tuple[str, str]]:
    """(HH:MM, not) çiftleri; not = saatin yanındaki açıklama (ör. 'KARAOĞLAN MH.GİDER')."""
    found = list(TIME.finditer(text))
    out = []
    for i, m in enumerate(found):
        end = found[i + 1].start() if i + 1 < len(found) else len(text)
        note = re.sub(r"\s+", " ", text[m.end() : end]).strip(" -–\t\n")
        out.append((f"{int(m.group(1)):02d}:{m.group(2)}", note))
    return out


def schedule_from_tables(tables) -> dict[str, list[tuple[str, str]]] | None:
    for rows in tables:
        for index, row in enumerate(rows):
            folded = [fold(cell) for cell in row]
            if all(any(word in cell for cell in folded) for word in DAY_WORDS):
                columns = {}
                for position, cell in enumerate(folded):
                    for day, word in zip(DAYS, DAY_WORDS):
                        if word in cell and day not in columns:
                            columns[day] = position
                result = {day: [] for day in DAYS}
                for body in rows[index + 1 :]:
                    for day, position in columns.items():
                        if position < len(body):
                            result[day].extend(times_in(body[position]))
                return result
    return None


def schedule_from_text(text: str) -> dict[str, list[tuple[str, str]]] | None:
    """Yedek yol: 'Hafta içi Cumartesi Pazar' başlığından 'Geçtiği Güzergahlar'a kadar
    iki ya da daha çok boş satırla ayrılmış üç blok."""
    match = re.search(r"Hafta\s*i[çc]i\s+Cumartesi\s+Pazar", text)
    if not match:
        return None
    end = text.find("Geçtiği Güzergahlar", match.end())
    body = text[match.end() : end if end != -1 else None]
    blocks = [block for block in re.split(r"\n[ \t]*\n[ \t]*\n+", body) if times_in(block)]
    if len(blocks) != 3:
        return None  # belirsiz: hangi günün boş olduğunu bilemeyiz
    return {day: times_in(block) for day, block in zip(DAYS, blocks)}


def info_from_text(text: str) -> dict:
    def field(label: str) -> str | None:
        match = re.search(rf"^{label}\s*:\s*(.+?)\s*$", text, re.M)
        return match.group(1).strip() if match else None

    distance = field(r"Mesafesi?")
    duration = field(r"Süresi?")
    number = lambda value: (  # noqa: E731
        float(re.search(r"[\d.,]+", value).group().replace(",", ".")) if value and re.search(r"\d", value) else None
    )
    return {
        "kod": field(r"Hat No"),
        "ad": field(r"Hat Adı"),
        "kalkis": field(r"Kalkış Yeri"),
        "varis": field(r"Varış Yeri"),
        "mesafe_km": number(distance),
        "sure_dk": number(duration),
    }


def stops_from_text(text: str) -> list[dict]:
    start = text.find("Geçtiği Güzergahlar")
    if start == -1:
        return []
    rows = []
    for line in text[start:].splitlines():
        parts = [part.strip() for part in line.split("\t")]
        if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit():
            rows.append(
                {
                    "sira": int(parts[0]),
                    "durak_no": parts[1],
                    "durak_ad": parts[2],
                    "adres": parts[3] if len(parts) > 3 and parts[3] not in {"", "-"} else None,
                }
            )
    return rows


def stops_from_tables(tables) -> list[dict]:
    for rows in tables:
        header = [fold(cell) for cell in rows[0]] if rows else []
        if any("durak no" in cell for cell in header):
            result = []
            for row in rows[1:]:
                if len(row) >= 3 and row[0].strip().isdigit():
                    result.append(
                        {
                            "sira": int(row[0].strip()),
                            "durak_no": row[1].strip(),
                            "durak_ad": row[2].strip(),
                            "adres": row[3].strip() if len(row) > 3 and row[3].strip() not in {"", "-"} else None,
                        }
                    )
            return result
    return []


def parse_one(html_path: Path) -> dict:
    html = html_path.read_text(encoding="utf-8", errors="replace")
    txt_path = html_path.with_suffix(".txt")
    text = txt_path.read_text(encoding="utf-8", errors="replace") if txt_path.exists() else ""
    tables = tables_of(html)
    info = info_from_text(text) if text else {}
    schedule, method = schedule_from_tables(tables), "html"
    if not schedule or not any(schedule.values()):
        schedule, method = (schedule_from_text(text) if text else None), "txt"
    stops = stops_from_tables(tables) or stops_from_text(text)
    return {"info": info, "schedule": schedule, "method": method if schedule else "yok", "stops": stops}


def main() -> None:
    raw = Path(sys.argv[1]) if len(sys.argv) > 1 else DATA / "ego_raw"
    files = sorted(raw.glob("*.html"))
    if not files:
        raise SystemExit(f"{raw} içinde .html yok. Önce collect_ego_schedules.py çalıştırın.")
    info_rows, time_rows, stop_rows = [], [], []
    problems: list[str] = []
    methods: dict[str, int] = {}
    for path in files:
        kind = path.name.split("_", 1)[0]
        result = parse_one(path)
        info = result["info"]
        code = info.get("kod")
        if not code:
            problems.append(f"{path.name}: Hat No okunamadı")
            continue
        methods[result["method"]] = methods.get(result["method"], 0) + 1
        info_rows.append({**info, "tur": kind, "kaynak_dosya": path.name})
        schedule = result["schedule"] or {}
        total = 0
        for day in DAYS:
            for order, (hhmm, note) in enumerate(schedule.get(day, []), 1):
                time_rows.append({"kod": code, "gun": day, "sira": order, "saat": hhmm, "not": note})
                total += 1
        if total == 0:
            problems.append(f"{path.name}: saat bulunamadı ({result['method']})")
        if not result["stops"]:
            problems.append(f"{path.name}: durak listesi boş")
        for stop in result["stops"]:
            stop_rows.append({"kod": code, **stop})

    DATA.mkdir(exist_ok=True)
    outputs = {
        "ankara_hat_bilgi": pd.DataFrame(info_rows),
        "ankara_saatler": pd.DataFrame(time_rows),
        "ankara_hat_duraklar": pd.DataFrame(stop_rows),
    }
    for name, frame in outputs.items():
        frame.to_parquet(DATA / f"{name}.parquet", index=False)
        print(f"  yazıldı: {name}.parquet  {len(frame):,} kayıt")
    print(f"Hat sayısı: {len(info_rows)}  ayrıştırma yöntemi: {methods}")

    stops_file = DATA / "ankara_duraklar.parquet"
    if stops_file.exists() and stop_rows:
        known = set(pd.read_parquet(stops_file, columns=["kod"])["kod"].astype(str))
        used = {row["durak_no"] for row in stop_rows}
        print(f"Durak no eşleşmesi: {len(used & known):,}/{len(used):,} ({len(used & known) / len(used):.0%}) ankara_duraklar'da var")
    if problems:
        print(f"Sorunlar ({len(problems)}):")
        for line in problems[:15]:
            print("  -", line)


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    main()
