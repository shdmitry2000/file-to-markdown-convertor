"""Hebrew lanes bench: which PDF->markdown lane invents the fewest numbers and words.

    python bench/hebrew_lanes_bench.py build
    python bench/hebrew_lanes_bench.py run <lane> [model]      (lane: docling dbank vlm_plain page_verified
                                                                 page_glyph table_crop chunk_json)
    python bench/hebrew_lanes_bench.py office
    python bench/hebrew_lanes_bench.py report

Corpus items are small PDFs (1-3 pages). Gold per item:
- numbers: the table_bench gold for the 20 table pages, else the page's glyph-rebuilt
  numbers (digits left to right) — values >= 100, sign ignored;
- Hebrew words: the page's text layer, as a multiset.
"Scanned" items are the same pages rasterised (no text layer), scored against the
original's gold.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
REPO = Path("/Users/dmitrysh/code/rag/rag_eval_bank")
SAMPLES = REPO / "data/vectorless_samples"
GOLD = SAMPLES / "table_bench_2026-10-12/gold.json"
OUT = HERE / "bench_out/hebrew_lanes"
CORPUS = OUT / "corpus"

import pymupdf  # noqa: E402

PROSE = [("nabats/202.pdf", [1, 2, 3]), ("nabats/205.pdf", [2, 3, 4]), ("nabats/221.pdf", [5, 6, 7]),
         ("nabats/221.pdf", [20, 21, 22]), ("nabats/301_31n.pdf", [10, 11, 12]),
         ("nabats/301_31n.pdf", [40, 41, 42]), ("nabats/208.pdf", [3, 4, 5])]
MIXED = [("E062_bidi_mixed_rtl_ltr.pdf", [1, 2, 3])]
BANK = [("duah_hapoalim.pdf", [41, 42, 43]), ("duah_hapoalim.pdf", [100, 101, 102])]
# Whole stretches of finance reports (prose, notes and tables as they come), not picked pages.
FINANCE = [("tempo/tempo_2024_annual.pdf", [20, 21, 22]), ("tempo/tempo_2024_annual.pdf", [45, 46, 47]),
           ("tempo/tempo_2024_annual.pdf", [90, 91, 92]), ("tempo/tempo_2024_annual.pdf", [130, 131, 132]),
           ("amram/amram_annual_2024.pdf", [5, 6, 7]), ("amram/amram_annual_2024.pdf", [15, 16, 17]),
           ("amram/amram_annual_2024.pdf", [60, 61, 62]), ("amram/amram_annual_2024.pdf", [200, 201, 202])]
# PowerPoint / Keynote decks saved as PDF, with a text layer to score against.
DOWNLOADS = Path.home() / "Downloads"
SLIDES = [(DOWNLOADS / "RAGP_3.0.pdf", None), (DOWNLOADS / "מצגת מתחם 10 - אשדוד.pdf", None),
          (DOWNLOADS / "מצגת חלומות ארסוף מאי 2026.pdf", None), (DOWNLOADS / "ashdod_sofi_2.pdf", None)]
SCANNED_TABLES, SCANNED_PROSE = 8, 3

_NUM = re.compile(r"\(?-?\d[\d,]*(?:\.\d+)?\)?")
_HEB = re.compile(r"[א-ת]+")
_COMMENT = re.compile(r"<!--.*?-->", re.S)
_GROUPED = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?")


# ------------------------------------------------------------------ gold

def values(text: str) -> Counter:
    """Numbers >= 100 (integers; sign and separators ignored)."""
    out = Counter()
    for tok in _NUM.findall(text):
        core = tok.strip("()").lstrip("-").strip(",")
        # '3038,3037' is a list, not 30,383,037 (the text layer stores such lists reversed)
        parts = core.split(",") if "," in core and not _GROUPED.fullmatch(core) else [core]
        for part in parts:
            d = part.replace(",", "")
            if re.fullmatch(r"\d+", d) and int(d) >= 100:
                out[int(d)] += 1
    return out


def words(text: str) -> Counter:
    return Counter(_HEB.findall(text))


def pairs(text: str) -> Counter:
    """Adjacent Hebrew word pairs within a line — reading order: a pair written in
    reverse (a table cell's words mirrored) is not on the page."""
    out = Counter()
    for line in text.splitlines():
        for cell in re.split(r"[|\t]", line):
            w = _HEB.findall(cell)
            out.update(zip(w, w[1:]))
    return out


def page_gold(page) -> tuple[Counter, Counter]:
    from app.converters.number_check import numeric_runs
    return values("\n".join(t for t, _x, _y in numeric_runs(page))), words(page.get_text())


def page_groups(page) -> set[str]:
    """Every number on the page as its digits (2+), glyph-rebuilt — the 'verbatim' gold."""
    from app.converters.number_check import digit_groups as groups
    from app.converters.number_check import numeric_runs
    return {d for t, _x, _y in numeric_runs(page) for d in groups(t) if len(d) >= 2}


def build() -> None:
    CORPUS.mkdir(parents=True, exist_ok=True)
    gold_numbers = json.loads(GOLD.read_text())
    items = {}

    def add(name, src, pages, kind, numbers=None):
        with pymupdf.open(src) as doc:
            sub = pymupdf.open()
            for p in pages:
                sub.insert_pdf(doc, from_page=p - 1, to_page=p - 1)
            path = CORPUS / f"{name}.pdf"
            sub.save(path)
            n, w, g = Counter(), Counter(), set()
            for page in sub:
                pn, pw = page_gold(page)
                n += pn
                w += pw
                g |= page_groups(page)
        # numbers: everything on the page (glyph-rebuilt) — what "invented" is measured on;
        # recall_numbers: the table gold where there is one, else the same.
        items[name] = {"kind": kind, "pdf": str(path), "pages": len(pages), "numbers": dict(n),
                       "recall_numbers": dict(Counter(numbers) if numbers else n), "words": dict(w),
                       "text": "\n".join(page.get_text() for page in sub), "groups": sorted(g)}

    for key, nums in gold_numbers.items():
        stem, page = key.rsplit("_p", 1)
        src = SAMPLES / ("amram" if stem.startswith("amram") else "tempo") / f"{stem}.pdf"
        add(f"table_{key}", src, [int(page)], "table", Counter(abs(v) for v in nums if abs(v) >= 100))
    for kind, group in (("prose", PROSE), ("mixed", MIXED), ("bank", BANK)):
        for rel, pages in group:
            add(f"{kind}_{Path(rel).stem}_p{pages[0]}", REPO / "files_to_check" / rel, pages, kind)
    for rel, pages in FINANCE:
        add(f"finance_{Path(rel).stem}_p{pages[0]}", SAMPLES / rel, pages, "finance")
    for i, (path, _) in enumerate(SLIDES, 1):
        with pymupdf.open(path) as d:
            n = len(d)
        add(f"slides_deck{i}", path, list(range(1, n + 1)), "slides")

    scanned = [k for k in items if k.startswith("table_")][:SCANNED_TABLES] + \
              [k for k in items if k.startswith("prose_")][:SCANNED_PROSE]
    for name in scanned:
        with pymupdf.open(items[name]["pdf"]) as doc:
            img = pymupdf.open()
            for page in doc:
                pix = page.get_pixmap(dpi=200)
                new = img.new_page(width=page.rect.width, height=page.rect.height)
                new.insert_image(new.rect, pixmap=pix)
            path = CORPUS / f"scan_{name}.pdf"
            img.save(path)
        items[f"scan_{name}"] = {**items[name], "kind": "scanned", "pdf": str(path)}
    (OUT / "corpus.json").write_text(json.dumps(items, ensure_ascii=False, indent=1))
    print(f"{len(items)} items, {sum(i['pages'] for i in items.values())} pages ->", CORPUS)


# ------------------------------------------------------------------ run

def score(md: str, item: dict) -> dict:
    from app.converters.number_check import digit_groups as groups
    md = _COMMENT.sub("", md)
    out_n = values(md)
    page_n = Counter({int(k): v for k, v in item["numbers"].items()})
    gold_n = Counter({int(k): v for k, v in item["recall_numbers"].items()})
    out_w, gold_w = words(md), Counter(item["words"])
    hit_n, hit_w = sum((out_n & gold_n).values()), sum((out_w & gold_w).values())
    # invented: by value, not by count — a number the page has, written twice, is a
    # duplicate, not an invention
    return {"num_out": sum(out_n.values()), "num_gold": sum(gold_n.values()),
            "num_invented": sum(c for v, c in out_n.items() if v not in page_n),
            "num_missed": sum((gold_n - out_n).values()),
            "num_hit": hit_n, "words_out": sum(out_w.values()), "words_gold": sum(gold_w.values()),
            "words_hit": hit_w,
            # every number (2+ digits) not on the page digit for digit: note refs, years, %
            **({"small_wrong": sum(1 for d in groups(md) if len(d) >= 2 and d not in set(item["groups"]))}
               if item.get("groups") else {}),
            **({"pairs_out": sum(pairs(md).values()),
                                    "pairs_hit": sum((pairs(md) & pairs(item["text"])).values())}
                                   if "text" in item else {})}


def _converter(lane: str):
    if lane == "docling":
        from app.converters.docling import DoclingConverter
        c = DoclingConverter()
        return lambda path: (c.convert(Path(path)), {})
    if lane == "dbank":
        from app.converters.dbank import DbankConverter
        c = DbankConverter()
        return lambda path: (c.convert(Path(path)), {})
    if lane in ("dbank_tf", "dbank_v2"):
        from app.converters.dbank import DbankConverter
        c = DbankConverter(tables_first=True, prose_number_check=lane == "dbank_v2")
        return lambda path: (c.convert(Path(path)), {})
    if lane == "dbank_final":  # the shipped defaults: v2 checks, overlap, docling batches
        from app.converters.dbank import DbankConverter
        c = DbankConverter()
        return lambda path: (c.convert(Path(path)), {})
    if lane == "slides":
        from app.converters.slides import SlidesConverter
        c = SlidesConverter()
        return lambda path: (c.convert(Path(path)), {})
    from bench.lanes.pipeline import convert
    model = sys.argv[3] if len(sys.argv) > 3 else "gemini-3-flash-preview"

    def run(path):
        r = convert(lane, Path(path), model=model, concurrency=15)
        return r.markdown, {"calls": r.calls, "escalations": r.escalations, "warnings": r.warnings,
                            "audit": r.audit}
    return run


def run(lane: str) -> None:
    import logging
    logging.basicConfig(level=logging.WARNING, format="%(name)s %(message)s")
    logging.getLogger("app.converters.dbank").setLevel(logging.INFO)  # routing per page
    items = json.loads((OUT / "corpus.json").read_text())
    tag = lane if lane in ("docling", "dbank", "dbank_tf", "dbank_v2", "dbank_final", "slides") else f"{lane}__{sys.argv[3] if len(sys.argv) > 3 else 'gemini-3-flash-preview'}"
    if lane in ("dbank", "dbank_tf", "dbank_v2", "dbank_final", "slides"):
        tag += f"__{os.getenv('LLM_TYPE', '')}"
    if lane == "slides":  # the deck lane is only for decks
        items = {k: v for k, v in items.items() if v["kind"] == "slides"}
    dest = OUT / "runs" / tag
    dest.mkdir(parents=True, exist_ok=True)
    conv = _converter(lane)
    todo = [k for k in items if not (dest / f"{k}.json").exists()]

    def one(name):
        t = time.time()
        try:
            md, extra = conv(items[name]["pdf"])
            err = ""
        except Exception as exc:  # keep the run going; the item scores as empty
            md, extra, err = "", {}, f"{type(exc).__name__}: {str(exc)[:300]}"
        secs = time.time() - t
        (dest / f"{name}.md").write_text(md)
        rec = {"item": name, "kind": items[name]["kind"], "pages": items[name]["pages"], "secs": secs,
               "error": err, **score(md, items[name]), **{k: v for k, v in extra.items() if k != "audit"}}
        (dest / f"{name}.json").write_text(json.dumps(rec, ensure_ascii=False))
        if extra.get("audit"):
            (dest / f"{name}.audit.json").write_text(json.dumps(extra["audit"], ensure_ascii=False, indent=1))
        print(f"{tag:45} {name:40} {secs:6.1f}s inv={rec['num_invented']:3} miss={rec['num_missed']:3} "
              f"w={rec['words_hit']}/{rec['words_out']}/{rec['words_gold']} {err[:80]}", flush=True)

    serial = lane in ("docling", "dbank", "dbank_tf", "dbank_v2", "dbank_final", "table_crop")  # docling is not thread-safe
    with ThreadPoolExecutor(1 if serial else 4) as pool:
        list(pool.map(one, todo))


_RUNS: dict = {}


def placement(md: str, name: str, items: dict) -> dict:
    """Table numbers in the wrong row / column (table_check against the page's glyph
    positions) — single-page table items, and their scanned copies (positions from the
    original). A wrong cell is a wrong number for the reader even when the value exists."""
    from app.converters.table_check import misplaced
    src = name[5:] if name.startswith("scan_") else name
    if not src.startswith("table_") or src not in items:
        return {}
    if src not in _RUNS:
        from app.converters.number_check import numeric_runs
        with pymupdf.open(items[src]["pdf"]) as d:
            _RUNS[src] = numeric_runs(d[0])
    checked, problems = misplaced(_COMMENT.sub("", md), _RUNS[src])
    return {"placed_checked": checked, "misplaced": sum(1 for p in problems if "not in" in p),
            "order_breaks": sum(1 for p in problems if "order breaks" in p)}


# ------------------------------------------------------------------ office

def office() -> None:
    """Word / PowerPoint through the service's docling path, scored on Hebrew words vs the file's XML."""
    import docx
    import pptx
    from app.converters.docling import DoclingConverter
    files = sorted((REPO / "files_to_check/invastigations_docs").glob("*.[dD][oO][cC][xX]")) + \
        [REPO / "files_to_check/karka_document.docx"] + sorted(REPO.glob("data/projects/*/raw/deck.pptx"))
    conv, dest = DoclingConverter(), OUT / "runs" / "office_docling"
    dest.mkdir(parents=True, exist_ok=True)
    for f in files:
        if f.suffix.lower() == ".docx":
            d = docx.Document(str(f))
            ref = "\n".join([p.text for p in d.paragraphs] +
                            [c.text for t in d.tables for r in t.rows for c in r.cells])
        else:
            ref = "\n".join(sh.text_frame.text for s in pptx.Presentation(str(f)).slides
                            for sh in s.shapes if sh.has_text_frame)
        t = time.time()
        md = conv.convert(f)
        secs = time.time() - t
        o, g = words(_COMMENT.sub("", md)), words(ref)
        rec = {"item": f.name, "secs": secs, "words_out": sum(o.values()), "words_gold": sum(g.values()),
               "words_hit": sum((o & g).values())}
        (dest / f"{f.stem}.md").write_text(md)
        (dest / f"{f.stem}.json").write_text(json.dumps(rec, ensure_ascii=False))
        print(f"{f.name[:50]:52} {secs:5.1f}s w={rec['words_hit']}/{rec['words_out']}/{rec['words_gold']}")


# ------------------------------------------------------------------ report

def report() -> None:
    rows = []
    items = json.loads((OUT / "corpus.json").read_text())
    for run_dir in sorted((OUT / "runs").iterdir()):
        recs = [json.loads(p.read_text()) for p in run_dir.glob("*.json") if not p.name.endswith((".audit.json", ".tables.json"))]
        if not recs or "kind" not in recs[0]:
            continue
        for r in recs:  # re-score from the saved markdown, so a metric added later covers every run
            md = (run_dir / f"{r['item']}.md").read_text() if (run_dir / f"{r['item']}.md").exists() else ""
            r.update(score(md, items[r["item"]]))
            r.update(placement(md, r["item"], items))
        for kind in ("table", "finance", "prose", "mixed", "bank", "slides", "scanned", "ALL"):
            rs = [r for r in recs if kind == "ALL" or r["kind"] == kind]
            if not rs:
                continue
            s = lambda k: sum(r.get(k, 0) for r in rs)  # noqa: E731
            rows.append({"lane": run_dir.name, "set": kind, "items": len(rs), "pages": s("pages"),
                         "num_precision": 1 - s("num_invented") / max(1, s("num_out")),
                         "num_recall": s("num_hit") / max(1, s("num_gold")),
                         "invented": s("num_invented"),
                         "word_precision": s("words_hit") / max(1, s("words_out")),
                         "word_recall": s("words_hit") / max(1, s("words_gold")),
                         "order": s("pairs_hit") / max(1, s("pairs_out")),
                         "misplaced": s("misplaced"), "placed_checked": s("placed_checked"),
                         "wrong_numbers": s("num_invented") + s("misplaced"),
                         "small_wrong": s("small_wrong"),
                         "s_per_page": s("secs") / max(1, s("pages")),
                         "escalations": s("escalations"), "warnings": s("warnings"),
                         "errors": sum(bool(r["error"]) for r in rs)})
    (OUT / "report.json").write_text(json.dumps(rows, indent=1))
    hdr = ("| lane | set | pages | WRONG NUMBERS | all-size wrong | invented | misplaced/checked | num recall | word prec | "
           "word recall | order | s/page | esc | warn | err |")
    lines = [hdr, "|" + "---|" * 15]
    for r in rows:
        lines.append(f"| {r['lane']} | {r['set']} | {r['pages']} | **{r['wrong_numbers']}** | {r['small_wrong']} | {r['invented']} | "
                     f"{r['misplaced']}/{r['placed_checked']} | {r['num_recall']:.3f} | {r['word_precision']:.3f} | {r['word_recall']:.3f} | {r['order']:.3f} | {r['s_per_page']:.1f} | "
                     f"{r['escalations']} | {r['warnings']} | {r['errors']} |")
    (OUT / "REPORT.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    {"build": build, "run": lambda: run(sys.argv[2]), "office": office, "report": report}[sys.argv[1]]()
