"""Benchmark a screen-reading vision model against Zoro's current OCR, on real UI screenshots.

Question it answers: can Cactus Compute's Mirage (51M, on-device) close Zoro's main gap —
reading canvas-style screens (Canva editor, seat maps) where the page structure is useless?

For each page it screenshots at desktop size (1366x768) and takes the ground truth from the
DOM: every visible labelled control/text and its box. Then for each model:
  found     = share of labels whose text the model reported
  located   = share it reported at the right place (needed to CLICK it)
  latency   = median of 3 runs (CPU)

Run on the server (Linux; this Windows dev PC's Application Control blocks Mirage's native
library, and RapidOCR is only installed on the server):

  cd /opt/autonomous-agent            # repo root
  python3 -m venv /tmp/mirage-venv && /tmp/mirage-venv/bin/pip install -U cactus-compute
  backend/.venv/bin/python deploy/bench/bench_vision.py --mirage-python /tmp/mirage-venv/bin/python

It uses the backend venv (Playwright + RapidOCR) for screenshots and our OCR, and runs Mirage
in its own venv so the backend's dependencies are untouched. Nothing here is used by Zoro.
"""
from __future__ import annotations

import argparse
import base64
import json
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SITE = ROOT / "backend" / "tests" / "site"
W, H = 1366, 768
PAGES = {
    "wikipedia": "https://en.wikipedia.org/wiki/Mount_Everest",      # dense real page
    "canva_templates": "https://www.canva.com/templates/?query=birthday%20card",  # real app UI
    "seatmap": (SITE / "seats.html").as_uri(),                        # seat-map test page
    "movies": (SITE / "index.html").as_uri(),
}
GT_JS = """() => {
  const out = [];
  for (const el of document.querySelectorAll('a,button,input,select,h1,h2,h3,[role=button],label,td,th,span,div,p')) {
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4 || r.bottom < 0 || r.right < 0 || r.top > innerHeight || r.left > innerWidth) continue;
    const own = [...el.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent).join(' ').trim();
    const t = (el.tagName === 'INPUT' ? (el.value || el.placeholder)
              : (own || (['A','BUTTON'].includes(el.tagName) ? el.innerText : ''))).trim();
    if (!t || t.length > 40) continue;
    const st = getComputedStyle(el);
    if (st.visibility === 'hidden' || st.display === 'none' || +st.opacity === 0) continue;
    out.push({text: t.replace(/\\s+/g, ' '), box: [r.left, r.top, r.right, r.bottom].map(Math.round)});
  }
  return out;
}"""

MIRAGE_RUNNER = r"""
import json, sys, time
import cactus
m = cactus.Mirage()
res = {}
for path in sys.argv[1:]:
    times, out = [], None
    for _ in range(3):
        t = time.perf_counter()
        try:
            out = m.describe(path)
        except Exception as e:
            out = {"error": repr(e)}
        times.append(time.perf_counter() - t)
    res[path] = {"out": out, "ms": sorted(times)[1] * 1000}
print(json.dumps(res, default=str))
"""


def capture(out: Path) -> dict[str, list]:
    from playwright.sync_api import sync_playwright
    truth = {}
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": W, "height": H})
        for name, url in PAGES.items():
            try:
                pg.goto(url, wait_until="load", timeout=45000)
                pg.wait_for_timeout(2500)
                pg.screenshot(path=str(out / f"{name}.png"))
                seen, uniq = set(), []
                for g in pg.evaluate(GT_JS):
                    if g["text"].lower() not in seen:
                        seen.add(g["text"].lower())
                        uniq.append(g)
                truth[name] = uniq
            except Exception as e:
                print(f"  {name}: capture failed ({e})", file=sys.stderr)
        b.close()
    return truth


def score(gt: list, items: list[dict]) -> tuple[float, float]:
    """items: [{text, x, y}] with x, y = 0..1 centre (None if the model gave no position)."""
    found = located = 0
    for g in gt:
        want = g["text"].lower()
        hits = [i for i in items if want in i["text"].lower()
                or (len(i["text"]) >= 3 and i["text"].lower() in want)]
        if hits:
            found += 1
            x1, y1, x2, y2 = g["box"]
            if any(i.get("x") is not None and x1 - 15 <= i["x"] * W <= x2 + 15
                   and y1 - 15 <= i["y"] * H <= y2 + 15 for i in hits):
                located += 1
    n = max(len(gt), 1)
    return found / n, located / n


def mirage_items(out) -> list[dict]:
    """Every string Mirage reported; with a position when it came with a 0-1000 bbox."""
    items: list[dict] = []

    def walk(o, box=None):
        if isinstance(o, dict):
            b = o.get("bbox") if isinstance(o.get("bbox"), (list, tuple)) and len(o.get("bbox")) == 4 else box
            for k, v in o.items():
                if k in ("bbox", "mask"):
                    continue
                walk(v, b)
        elif isinstance(o, list):
            for v in o:
                walk(v, box)
        elif isinstance(o, str) and o.strip():
            for part in o.replace("\n", " | ").split(" | "):
                if part.strip():
                    x = y = None
                    if box:
                        x = (box[0] + box[2]) / 2000
                        y = (box[1] + box[3]) / 2000
                    items.append({"text": part.strip(), "x": x, "y": y})
    walk(out)
    return items


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mirage-python", help="python of a venv with cactus-compute installed")
    ap.add_argument("--keep", action="store_true", help="keep screenshots + raw outputs")
    a = ap.parse_args()
    out = Path(tempfile.mkdtemp(prefix="bench_vision_"))
    print(f"working in {out}")
    truth = capture(out)
    rows = []

    sys.path.insert(0, str(ROOT / "backend"))
    from app.vision.ocr import ocr_items
    for name, gt in truth.items():
        b64 = base64.b64encode((out / f"{name}.png").read_bytes()).decode()
        times = []
        for _ in range(3):
            t = time.perf_counter()
            items = ocr_items(b64, max_items=500, min_conf=0.3)
            times.append((time.perf_counter() - t) * 1000)
        f, loc = score(gt, items)
        rows.append((name, "current OCR (RapidOCR)", len(gt), f, loc, statistics.median(times)))

    if a.mirage_python:
        r = subprocess.run([a.mirage_python, "-I", "-c", MIRAGE_RUNNER,
                            *[str(out / f"{n}.png") for n in truth]],
                           capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            print("Mirage failed:\n" + r.stderr[-2000:], file=sys.stderr)
        else:
            res = json.loads(r.stdout.strip().splitlines()[-1])
            for name, gt in truth.items():
                got = res[str(out / f"{name}.png")]
                (out / f"{name}.mirage.json").write_text(json.dumps(got["out"], indent=1, default=str))
                f, loc = score(gt, mirage_items(got["out"]))
                rows.append((name, "Mirage 51M", len(gt), f, loc, got["ms"]))

    print(f"\n{'page':16s} {'model':24s} {'labels':>6s} {'found':>7s} {'located':>8s} {'ms':>7s}")
    for name, model, n, f, loc, ms in sorted(rows):
        print(f"{name:16s} {model:24s} {n:6d} {f:7.1%} {loc:8.1%} {ms:7.0f}")
    print("\nfound = label text reported; located = reported at the right place (needed to click).")
    if a.keep:
        print(f"screenshots + raw outputs kept in {out}")


if __name__ == "__main__":
    main()
