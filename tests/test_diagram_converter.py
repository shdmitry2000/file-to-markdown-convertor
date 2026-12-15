"""Diagram converter: draw.io (plain + compressed), BPMN, Visio .vsdx -> boxes and connections."""

import base64
import zipfile
import zlib
from urllib.parse import quote

import pytest

from app.converters.diagram import DiagramConverter
from app.format_routes import converter_for

MODEL = ('<mxGraphModel><root><mxCell id="0"/><mxCell id="1" parent="0"/>'
         '<mxCell id="g" value="Payments" vertex="1" parent="1"/>'
         '<mxCell id="a" value="&lt;b&gt;PAYHUB&lt;/b&gt;" vertex="1" parent="g"/>'
         '<mxCell id="b" value="SWIFTLINK" vertex="1" parent="1"/>'
         '<mxCell id="e1" value="INT-006 MQ" edge="1" parent="1" source="a" target="b"/>'
         '</root></mxGraphModel>')


def _check_drawio(md: str) -> None:
    assert "## Map" in md
    assert "- PAYHUB (in: Payments)" in md          # HTML label stripped, group kept
    assert "| PAYHUB | SWIFTLINK | INT-006 MQ |" in md


def test_drawio_plain(tmp_path):
    p = tmp_path / "land.drawio"
    p.write_text(f'<mxfile><diagram name="Map">{MODEL}</diagram></mxfile>', encoding="utf-8")
    _check_drawio(DiagramConverter().convert(p))


def test_drawio_compressed(tmp_path):
    c = zlib.compressobj(9, zlib.DEFLATED, -15)
    raw = base64.b64encode(c.compress(quote(MODEL).encode()) + c.flush()).decode()
    p = tmp_path / "land.drawio"
    p.write_text(f'<mxfile><diagram name="Map">{raw}</diagram></mxfile>', encoding="utf-8")
    _check_drawio(DiagramConverter().convert(p))


BPMN = """<?xml version="1.0" encoding="UTF-8"?>
<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL" id="d">
  <bpmn:collaboration id="c"><bpmn:participant id="p" name="Ofek bank" processRef="PR"/></bpmn:collaboration>
  <bpmn:process id="PR" name="העברה בינלאומית">
    <bpmn:laneSet id="ls">
      <bpmn:lane id="L1" name="PAYHUB"><bpmn:flowNodeRef>T1</bpmn:flowNodeRef><bpmn:flowNodeRef>G</bpmn:flowNodeRef></bpmn:lane>
      <bpmn:lane id="L2" name="SENTINEL"><bpmn:flowNodeRef>T2</bpmn:flowNodeRef></bpmn:lane>
    </bpmn:laneSet>
    <bpmn:startEvent id="S"/>
    <bpmn:task id="T2" name="סינון סנקציות"/>
    <bpmn:serviceTask id="T1" name="ולידציה"/>
    <bpmn:exclusiveGateway id="G" name="תקין?"/>
    <bpmn:endEvent id="E"/>
    <bpmn:sequenceFlow id="f1" sourceRef="S" targetRef="T1"/>
    <bpmn:sequenceFlow id="f2" sourceRef="T1" targetRef="G"/>
    <bpmn:sequenceFlow id="f3" name="כן" sourceRef="G" targetRef="T2"/>
    <bpmn:sequenceFlow id="f4" sourceRef="T2" targetRef="E"/>
  </bpmn:process>
</bpmn:definitions>"""


def test_bpmn(tmp_path):
    p = tmp_path / "PR-02.bpmn"
    p.write_text(BPMN, encoding="utf-8")
    md = DiagramConverter().convert(p)
    assert "## Process: העברה בינלאומית" in md and "Pool: Ofek bank" in md
    assert "- PAYHUB: ולידציה, תקין?" in md
    # flow order, not document order (T2 is declared first)
    assert md.index("1. ולידציה — PAYHUB (serviceTask)") < md.index("3. סינון סנקציות — SENTINEL (task)")
    assert "| תקין? | סינון סנקציות | כן |" in md


def test_vsdx(tmp_path):
    p = tmp_path / "landscape.vsdx"
    ns = 'xmlns="http://schemas.microsoft.com/office/visio/2012/main" ' \
         'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    page = (f'<PageContents {ns}><Shapes>'
            '<Shape ID="1"><Text>ORION</Text></Shape><Shape ID="2"><Text>DWH-ATLAS</Text></Shape>'
            '<Shape ID="3"><Text>INT-023 DB-LINK</Text></Shape></Shapes>'
            '<Connects><Connect FromSheet="3" FromCell="BeginX" ToSheet="1"/>'
            '<Connect FromSheet="3" FromCell="EndX" ToSheet="2"/></Connects></PageContents>')
    pages = f'<Pages {ns}><Page ID="0" Name="Integration"><Rel r:id="rId1"/></Page></Pages>'
    rels = ('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Target="page1.xml"/></Relationships>')
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("visio/pages/page1.xml", page)
        z.writestr("visio/pages/pages.xml", pages)
        z.writestr("visio/pages/_rels/pages.xml.rels", rels)
    md = DiagramConverter().convert(p)
    assert "## Integration" in md
    assert "- ORION" in md and "- INT-023 DB-LINK" not in md      # a connector is not a shape
    assert "| ORION | DWH-ATLAS | INT-023 DB-LINK |" in md


@pytest.mark.parametrize("name", ["a.drawio", "b.BPMN", "c.vsdx"])
def test_routed_to_diagram(name):
    assert converter_for(name) == "diagram"
