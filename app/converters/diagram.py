"""Diagram files -> Markdown: draw.io, BPMN 2.0 and Visio (.vsdx).

A diagram's meaning is its boxes and the arrows between them. A picture of it loses the
arrows (a VLM reads labels well and edges badly), but these formats are XML, so the boxes,
their labels, the groups/lanes they sit in and every connection can be read exactly.

Output per page: the shapes (with the group, pool or lane they sit in) and a table of
connections (from | to | label). BPMN also gets its steps in flow order. No model is called.
"""

from __future__ import annotations

import base64
import html
import re
import zlib
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import unquote

from app.registry import register_converter

from .base import PDFConverter

SUPPORTED_SUFFIXES = {".drawio", ".bpmn", ".vsdx"}
_TAG = re.compile(r"<[^>]+>")


def _text(s: str | None) -> str:
    """A label as plain text: draw.io labels are often HTML."""
    s = _TAG.sub(" ", (s or "").replace("<br>", " ").replace("<br/>", " "))
    return " ".join(html.unescape(s).split())


def _cell(s: str) -> str:
    return s.replace("|", "\\|") or "—"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _table(edges: list[tuple[str, str, str]]) -> list[str]:
    if not edges:
        return []
    out = ["", "| From | To | Label |", "|---|---|---|"]
    out += [f"| {_cell(a)} | {_cell(b)} | {_cell(lbl)} |" for a, b, lbl in edges]
    return out


# ---------- draw.io ----------

def _drawio_model(diagram: ET.Element) -> ET.Element | None:
    model = diagram.find("mxGraphModel")
    if model is not None:
        return model
    raw = (diagram.text or "").strip()
    if not raw:
        return None
    # draw.io's default save: base64 of raw-deflated, URL-encoded XML.
    xml = unquote(zlib.decompress(base64.b64decode(raw), -15).decode("utf-8"))
    return ET.fromstring(xml)


def drawio_markdown(path: Path) -> str:
    root = ET.parse(path).getroot()
    diagrams = root.findall("diagram") if _local(root.tag) == "mxfile" else []
    pages = [(d.get("name") or f"Page {i}", _drawio_model(d)) for i, d in enumerate(diagrams, 1)]
    if _local(root.tag) == "mxGraphModel":
        pages = [("Page 1", root)]
    out = [f"# {path.stem} (draw.io diagram)"]
    for name, model in pages:
        if model is None:
            continue
        cells = list(model.iter("mxCell"))
        label = {c.get("id"): _text(c.get("value")) for c in cells}
        vertex = {c.get("id"): c for c in cells if c.get("vertex") == "1"}
        out += ["", f"## {name}", "", "### Shapes"]
        for cid, c in vertex.items():
            if not label[cid]:
                continue
            parent = c.get("parent")
            group = f" (in: {label[parent]})" if parent in vertex and label.get(parent) else ""
            out.append(f"- {label[cid]}{group}")
        edges = [(label.get(c.get("source"), "") or c.get("source") or "?",
                  label.get(c.get("target"), "") or c.get("target") or "?", label[c.get("id")])
                 for c in cells if c.get("edge") == "1"]
        if edges:
            out += ["", "### Connections", *_table(edges)]
    return "\n".join(out) + "\n"


# ---------- BPMN 2.0 ----------

_FLOW_NODES = ("task", "userTask", "serviceTask", "manualTask", "scriptTask", "sendTask", "receiveTask",
               "businessRuleTask", "callActivity", "subProcess", "startEvent", "endEvent",
               "intermediateCatchEvent", "intermediateThrowEvent", "boundaryEvent",
               "exclusiveGateway", "parallelGateway", "inclusiveGateway", "eventBasedGateway", "complexGateway")


def bpmn_markdown(path: Path) -> str:
    root = ET.parse(path).getroot()
    names = {e.get("id"): _text(e.get("name")) for e in root.iter() if e.get("id")}
    pool_of = {p.get("processRef"): names.get(p.get("id")) for p in root.iter() if _local(p.tag) == "participant"}
    out = [f"# {path.stem} (BPMN diagram)"]
    for proc in (e for e in root.iter() if _local(e.tag) == "process"):
        title = names.get(proc.get("id")) or pool_of.get(proc.get("id")) or proc.get("id")
        out += ["", f"## Process: {title}"]
        if pool_of.get(proc.get("id")) and pool_of[proc.get("id")] != title:
            out.append(f"Pool: {pool_of[proc.get('id')]}")
        lane_of = {}
        lanes = [e for e in proc.iter() if _local(e.tag) == "lane"]
        for lane in lanes:
            for ref in lane.iter():
                if _local(ref.tag) == "flowNodeRef" and ref.text:
                    lane_of[ref.text.strip()] = names.get(lane.get("id")) or lane.get("id")
        nodes = {e.get("id"): e for e in proc.iter() if _local(e.tag) in _FLOW_NODES}
        flows = [e for e in proc.iter() if _local(e.tag) == "sequenceFlow"]
        nxt: dict[str, list[str]] = {}
        for f in flows:
            nxt.setdefault(f.get("sourceRef"), []).append(f.get("targetRef"))
        # Steps in flow order: breadth-first from the start events, then anything unreached.
        order, seen = [], set()
        queue = [i for i, e in nodes.items() if _local(e.tag) == "startEvent"]
        while queue:
            i = queue.pop(0)
            if i in seen or i not in nodes:
                continue
            seen.add(i)
            order.append(i)
            queue += nxt.get(i, [])
        order += [i for i in nodes if i not in seen]
        # Start/end events are not steps: numbering them would make "step 3" the second task.
        steps = [i for i in order if _local(nodes[i].tag) not in ("startEvent", "endEvent")
                 and (not _local(nodes[i].tag).endswith("Event") or names.get(i))]
        if lanes:
            out += ["", "### Lanes"]
            for lane in lanes:
                ln = names.get(lane.get("id")) or lane.get("id")
                members = [names.get(i) or i for i in order if lane_of.get(i) == ln and names.get(i)]
                out.append(f"- {ln}: {', '.join(members) or '—'}")
        out += ["", "### Steps"]
        for n, i in enumerate(steps, 1):
            kind = _local(nodes[i].tag)
            lane = f" — {lane_of[i]}" if i in lane_of else ""
            out.append(f"{n}. {names.get(i) or kind}{lane} ({kind})")
        edges = [(names.get(f.get("sourceRef")) or f.get("sourceRef"), names.get(f.get("targetRef")) or f.get("targetRef"),
                  names.get(f.get("id")) or "") for f in flows]
        if edges:
            out += ["", "### Flows", *_table(edges)]
    msgs = [(names.get(m.get("sourceRef")) or m.get("sourceRef"), names.get(m.get("targetRef")) or m.get("targetRef"),
             names.get(m.get("id")) or "") for m in root.iter() if _local(m.tag) == "messageFlow"]
    if msgs:
        out += ["", "## Message flows", *_table(msgs)]
    return "\n".join(out) + "\n"


# ---------- Visio .vsdx ----------

def vsdx_markdown(path: Path) -> str:
    out = [f"# {path.stem} (Visio diagram)"]
    with zipfile.ZipFile(path) as z:
        names = {}
        if "visio/pages/pages.xml" in z.namelist():
            pages_xml = ET.fromstring(z.read("visio/pages/pages.xml"))
            rels = {}
            if "visio/pages/_rels/pages.xml.rels" in z.namelist():
                for r in ET.fromstring(z.read("visio/pages/_rels/pages.xml.rels")):
                    rels[r.get("Id")] = r.get("Target")
            for p in pages_xml:
                rel = next((v for x in p if _local(x.tag) == "Rel" for k, v in x.attrib.items() if k.endswith("}id")), None)
                if rel in rels:
                    names[rels[rel]] = p.get("Name") or p.get("NameU")
        page_files = sorted((n for n in z.namelist() if re.match(r"visio/pages/page\d+\.xml$", n)),
                            key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[-1])[1]))
        for pf in page_files:
            page = ET.fromstring(z.read(pf))
            shapes = {}
            for s in page.iter():
                if _local(s.tag) == "Shape":
                    t = next((x for x in s if _local(x.tag) == "Text"), None)
                    shapes[s.get("ID")] = " ".join("".join(t.itertext()).split()) if t is not None else ""
            ends: dict[str, dict[str, str]] = {}
            for c in page.iter():
                if _local(c.tag) == "Connect":
                    side = "from" if c.get("FromCell", "").startswith("Begin") else "to"
                    ends.setdefault(c.get("FromSheet"), {})[side] = c.get("ToSheet")
            connectors = set(ends)
            out += ["", f"## {names.get(pf.rsplit('/', 1)[-1]) or pf.rsplit('/', 1)[-1]}", "", "### Shapes"]
            out += [f"- {lbl}" for sid, lbl in shapes.items() if lbl and sid not in connectors]
            edges = [(shapes.get(e.get("from"), "") or "?", shapes.get(e.get("to"), "") or "?", shapes.get(cid, ""))
                     for cid, e in ends.items()]
            if edges:
                out += ["", "### Connections", *_table(edges)]
    return "\n".join(out) + "\n"


@register_converter(
    name="diagram",
    label="Diagram (draw.io, BPMN, Visio)",
    description="Boxes, groups/lanes and every connection read from the diagram file itself; BPMN steps in flow order. No model.",
)
class DiagramConverter(PDFConverter):
    def convert(self, pdf_path: Path) -> str:
        path = Path(pdf_path)
        self.validate_path(path)
        suffix = path.suffix.lower()
        if suffix == ".drawio":
            return drawio_markdown(path)
        if suffix == ".bpmn":
            return bpmn_markdown(path)
        if suffix == ".vsdx":
            return vsdx_markdown(path)
        raise ValueError(f"diagram converter handles {sorted(SUPPORTED_SUFFIXES)}, got {suffix!r}")
