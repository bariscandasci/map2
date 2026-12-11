"""EGO "Hareket Saatleri" sayfasından hat bilgilerini sırayla toplar.

Sayfayı bir kişi gibi kullanır: listeden hattı seçer, "Hat Bilgilerini Göster"e
basar, sonucu kaydeder. Yalnızca herkese açık sayfayı okur; uygulamanın özel
API'sine dokunmaz.

Kurulum (bir kez):
  pip install playwright
  python -m playwright install chromium
  (ya da indirmeden: --browser-path "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe")

Kullanım:
  python scripts/collect_ego_schedules.py --limit 3 --show     # önce 3 hatla dene
  python scripts/collect_ego_schedules.py                      # tüm otobüs hatları
  python scripts/collect_ego_schedules.py --kind metro

Çıktı (data/ego_raw/ altında, hat başına):
  {kod}.html   sayfanın tam HTML'i
  {kod}.txt    sayfanın düz yazı hali (kısa; incelemek için)
  _index.json  listedeki hatlar ve durum

Nazik çalışır: robots.txt'e uyar, istekler arasında bekler, bir hat
kaydedildiyse yeniden indirmez (kaldığı yerden devam eder) ve art arda hata
alırsa durur. Ctrl+C ile istediğin an durdurabilirsin.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from pathlib import Path
from urllib import robotparser
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASE = "https://www.ego.gov.tr"
PAGE_PATH = "/tr/hareketsaatleri"
USER_AGENT = "map2-schedule-collector/1.0 (kişisel araştırma, düşük hız)"
KIND_INDEX = {"otobus": 0, "metro": 1, "ankaray": 2}
RESULT_MARKER = "Hat Bilgileri"
MAX_CONSECUTIVE_FAILURES = 5


def safe_name(value: str) -> str:
    return re.sub(r"[^0-9A-Za-zÇĞİÖŞÜçğıöşü._-]+", "_", value).strip("_") or "hat"


def robots_allows(base: str) -> bool:
    parser = robotparser.RobotFileParser()
    parser.set_url(base + "/robots.txt")
    try:
        parser.read()
    except Exception as error:  # noqa: BLE001
        print(f"robots.txt okunamadı ({type(error).__name__}); devam edilmiyor, güvenli tarafta kalıyoruz.")
        return False
    allowed = parser.can_fetch(USER_AGENT, base + PAGE_PATH)
    delay = parser.crawl_delay(USER_AGENT)
    print(f"robots.txt: {PAGE_PATH} {'serbest' if allowed else 'YASAK'}" + (f", crawl-delay {delay}" if delay else ""))
    return allowed


def find_line_select(page, kind: str):
    """Sayfadaki seçim kutularından istenen türdekini döndürür (OTOBÜS/METRO/ANKARAY sırası)."""
    selects = page.locator("select")
    count = selects.count()
    if count == 0:
        raise RuntimeError("Sayfada hiç <select> bulunamadı; sayfa yapısı değişmiş olabilir.")
    index = min(KIND_INDEX[kind], count - 1)
    return selects.nth(index)


def read_options(select) -> list[tuple[str, str]]:
    raw = select.evaluate(
        "el => Array.from(el.options).map(o => [o.value, (o.textContent || '').trim()])"
    )
    return [(value, text) for value, text in raw if value and value.strip() and value.strip() != "0"]


def collect(args: argparse.Namespace) -> int:
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    from playwright.sync_api import sync_playwright

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    page_url = args.base.rstrip("/") + PAGE_PATH
    if not args.skip_robots and not robots_allows(args.base.rstrip("/")):
        print("Otomatik toplama için izin yok. Çıkılıyor.")
        return 2

    done = failed = skipped = 0
    index: dict[str, dict] = {}
    consecutive = 0
    with sync_playwright() as p:
        launch = {"headless": not args.show}
        if args.browser_path:
            launch["executable_path"] = args.browser_path
        browser = p.chromium.launch(**launch)
        context = browser.new_context(user_agent=USER_AGENT, locale="tr-TR")
        page = context.new_page()
        page.set_default_timeout(20000)
        page.goto(page_url, wait_until="domcontentloaded")
        select = find_line_select(page, args.kind)
        options = read_options(select)
        if not options:
            print("Listede hat seçeneği bulunamadı.")
            browser.close()
            return 3
        print(f"{len(options)} {args.kind} hattı listede.")
        if args.limit:
            options = options[: args.limit]

        for position, (value, label) in enumerate(options, 1):
            name = safe_name(value if len(value) < 40 else label)
            html_path, txt_path = out / f"{args.kind}_{name}.html", out / f"{args.kind}_{name}.txt"
            if html_path.exists() and not args.force:
                skipped += 1
                index[value] = {"label": label, "status": "var"}
                continue
            try:
                page.goto(page_url, wait_until="domcontentloaded")
                select = find_line_select(page, args.kind)
                select.evaluate(
                    "(el, v) => { el.value = v; el.dispatchEvent(new Event('change', {bubbles: true})); }", value
                )
                page.get_by_text("Hat Bilgilerini Göster").first.click()
                page.wait_for_selector(f"text={RESULT_MARKER}", timeout=20000)
                page.wait_for_load_state("networkidle")
                html_path.write_text(page.content(), encoding="utf-8")
                txt_path.write_text(page.inner_text("body"), encoding="utf-8")
                done += 1
                consecutive = 0
                index[value] = {"label": label, "status": "tamam"}
                print(f"[{position}/{len(options)}] {label}  kaydedildi")
            except (PlaywrightTimeout, RuntimeError, Exception) as error:  # noqa: BLE001
                failed += 1
                consecutive += 1
                index[value] = {"label": label, "status": f"hata: {type(error).__name__}"}
                print(f"[{position}/{len(options)}] {label}  HATA: {type(error).__name__}: {str(error)[:120]}")
                if consecutive >= MAX_CONSECUTIVE_FAILURES:
                    print(f"Art arda {MAX_CONSECUTIVE_FAILURES} hata; site ya da sayfa yapısı değişmiş olabilir. Duruyorum.")
                    break
            time.sleep(args.delay + random.uniform(0, args.delay / 2))
        browser.close()

    (out / "_index.json").write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"Bitti: {done} yeni, {skipped} zaten vardı, {failed} hata. Çıktı: {out}")
    return 0 if not failed else 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--kind", choices=sorted(KIND_INDEX), default="otobus")
    parser.add_argument("--limit", type=int, default=0, help="yalnızca ilk N hat (deneme için)")
    parser.add_argument("--delay", type=float, default=2.0, help="istekler arası saniye (varsayılan 2)")
    parser.add_argument("--out", default=str(ROOT / "data" / "ego_raw"))
    parser.add_argument("--base", default=DEFAULT_BASE, help="yalnızca test için değiştir")
    parser.add_argument("--show", action="store_true", help="tarayıcıyı görünür aç")
    parser.add_argument("--browser-path", help="kurulu Chrome/Edge yolu (playwright install yapmadan kullanmak için)")
    parser.add_argument("--force", action="store_true", help="kayıtlı hatları da yeniden indir")
    parser.add_argument("--skip-robots", action="store_true", help="yalnızca yerel test için")
    args = parser.parse_args()
    if urlparse(args.base).hostname not in {"www.ego.gov.tr", "ego.gov.tr", "127.0.0.1", "localhost"}:
        raise SystemExit("Bu betik yalnızca ego.gov.tr (ve yerel test) için yazıldı.")
    sys.exit(collect(args))


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    main()
