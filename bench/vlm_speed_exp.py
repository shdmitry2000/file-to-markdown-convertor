"""VLM knobs for dbank's page transcription: render DPI and media resolution.

    python bench/vlm_speed_exp.py [model]

dbank's own prompt (vlm._PROMPT) on the 20 table pages, per setting: s/page (4 pages in
flight) and wrong numbers (not on the page + off their row/column).
"""
from __future__ import annotations

import base64
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(HERE), str(HERE / "bench")]
import pymupdf  # noqa: E402
from hebrew_lanes_bench import OUT, placement, score  # noqa: E402
from app.converters import vlm_lane  # noqa: E402
from app.converters.vlm import _PROMPT  # noqa: E402

MODEL = sys.argv[1] if len(sys.argv) > 1 else "gemini-3.8-flash"
SETTINGS = [(300, None), (300, "high"), (200, None), (150, None), (200, "high")]


def main() -> None:
    items = {k: v for k, v in json.loads((OUT / "corpus.json").read_text()).items() if v["kind"] == "table"}
    rows = []
    for dpi, detail in SETTINGS:
        imgs = {}
        for name, it in items.items():
            with pymupdf.open(it["pdf"]) as d:
                imgs[name] = base64.b64encode(d[0].get_pixmap(dpi=dpi).tobytes("png")).decode()

        def one(name):
            t = time.time()
            md = vlm_lane.client(MODEL).vision_sync(_PROMPT, [imgs[name]], temperature=0.0, detail=detail)
            return name, md, time.time() - t

        t0 = time.time()
        with ThreadPoolExecutor(4) as pool:
            out = list(pool.map(one, items))
        wall = time.time() - t0
        wrong = inv = mis = 0
        for name, md, _s in out:
            sc, pl = score(md, items[name]), placement(md, name, {**items})
            inv += sc["num_invented"]
            mis += pl.get("misplaced", 0)
        row = {"model": MODEL, "dpi": dpi, "detail": detail or "default", "pages": len(out),
               "s_per_call": sum(s for *_, s in out) / len(out), "wall_s_per_page": wall / len(out),
               "png_kb": sum(len(v) * 3 // 4 for v in imgs.values()) // len(imgs) // 1024,
               "wrong_numbers": inv + mis, "invented": inv, "misplaced": mis}
        rows.append(row)
        print(json.dumps(row), flush=True)
    (OUT / f"vlm_speed_{MODEL}.json").write_text(json.dumps(rows, indent=1))


if __name__ == "__main__":
    main()
