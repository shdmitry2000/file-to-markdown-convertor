"""Complicated synthetic Word files, each with a known answer (test_word_complex.py)."""
from docx import Document
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn
W='xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
def p_xml(inner): return parse_xml(f'<w:p {W}>{inner}</w:p>')
def r(t,pr=''): return f'<w:r><w:rPr>{pr}</w:rPr><w:t xml:space="preserve">{t}</w:t></w:r>'
def add(doc,el): doc.element.body.insert(len(doc.element.body)-1,el)
def fill(t,rows):
    for i,row in enumerate(rows):
        for j,v in enumerate(row): t.cell(i,j).text=v
def merged(d):
    t=d.add_table(4,4); t.style='Table Grid'
    fill(t,[['Region','2024','',''],['','Q1','Q2','Q3'],['North','1,234,567','(8,901)','12.5%'],['South','7,654,321','(1,098)','-3.25%']])
    t.cell(0,1).merge(t.cell(0,3)); t.cell(0,0).merge(t.cell(1,0))
def nested(d):
    t=d.add_table(2,2); t.style='Table Grid'; fill(t,[['Outer A','Outer B'],['cell 4,411','']])
    c=t.cell(1,1); c.text='before 5,522'; n=c.add_table(2,2); fill(n,[['InnerK','InnerV'],['key','6,633']])
def hebrew(d):
    d.add_paragraph('הכנסות לשנת 2024 הסתכמו ב-1,482,337 אלפי ש"ח, גידול של 7.4% לעומת 31.12.2023')
    t=d.add_table(3,3); t.style='Table Grid'
    fill(t,[['סעיף','31.12.2024','31.12.2023'],['נכסים שוטפים','28,227','(19,884)'],['הון עצמי','401,556','388,102']])
    t._tbl.tblPr.append(OxmlElement('w:bidiVisual'))
def split_runs(d):
    p=d.add_paragraph('Total '); p.add_run('1,2'); p.add_run('34').bold=True; p.add_run(',567 end')
    t=d.add_table(1,2); t.style='Table Grid'; c=t.cell(0,0).paragraphs[0]; c.add_run('9,8').bold=True; c.add_run('76'); t.cell(0,1).text='side'
def textbox(d):
    body='<w:txbxContent>'+f'<w:p>{r("BOXTEXT 77,701")}</w:p></w:txbxContent>'
    add(d,parse_xml(f'''<w:p {W} xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape" xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:v="urn:schemas-microsoft-com:vml">
<w:r><mc:AlternateContent><mc:Choice Requires="wps"><w:drawing><wp:inline><wp:extent cx="2000000" cy="500000"/><wp:docPr id="5" name="Box"/><a:graphic><a:graphicData uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"><wps:wsp><wps:cNvSpPr txBox="1"/><wps:spPr/><wps:txbx>{body}</wps:txbx><wps:bodyPr/></wps:wsp></a:graphicData></a:graphic></wp:inline></w:drawing></mc:Choice><mc:Fallback><w:pict><v:shape><v:textbox>{body}</v:textbox></v:shape></w:pict></mc:Fallback></mc:AlternateContent></w:r></w:p>'''))
def tracked(d):
    add(d,p_xml(r('Price ')+f'<w:del w:id="1" w:author="a"><w:r><w:delText>11,111</w:delText></w:r></w:del><w:ins w:id="2" w:author="a">{r("22,222")}</w:ins>'+r(' final')))
def controls(d):
    add(d,parse_xml(f'<w:sdt {W}><w:sdtPr/><w:sdtContent><w:p>{r("BLOCKCTRL 33,301")}</w:p></w:sdtContent></w:sdt>'))
    add(d,p_xml(r('Inline ')+f'<w:sdt><w:sdtPr/><w:sdtContent>{r("INLINECTRL 33,302")}</w:sdtContent></w:sdt>'+r(' after')))
    t=d.add_table(2,2); t.style='Table Grid'; fill(t,[['Name','Amount'],['CtrlRow','']])
    pp=t.cell(1,1).paragraphs[0]._p; pp.append(parse_xml(f'<w:sdt {W}><w:sdtPr/><w:sdtContent>{r("33,303")}</w:sdtContent></w:sdt>'))
def ctrl_cell(d):
    t=d.add_table(2,3); t.style='Table Grid'; fill(t,[['A','B','C'],['a1','33,304','c1']])
    tr=t.rows[1]._tr; tc=tr.tc_lst[1]; i=list(tr).index(tc); s=parse_xml(f'<w:sdt {W}><w:sdtPr/><w:sdtContent/></w:sdt>'); tr.remove(tc); s.find(qn('w:sdtContent')).append(tc); tr.insert(i,s)
def ctrl_row(d):
    t=d.add_table(3,2); t.style='Table Grid'; fill(t,[['K','V'],['rowctl','33,305'],['last','33,306']])
    tr=t.rows[1]._tr; tb=t._tbl; i=list(tb).index(tr); s=parse_xml(f'<w:sdt {W}><w:sdtPr/><w:sdtContent/></w:sdt>'); tb.remove(tr); s.find(qn('w:sdtContent')).append(tr); tb.insert(i,s)
def special(d):
    add(d,p_xml(r('Phone 03')+'<w:r><w:noBreakHyphen/></w:r>'+r('6374354 ok')))
    add(d,p_xml(r('Tab 44,401')+'<w:r><w:tab/></w:r>'+r('44,402')+'<w:r><w:br/></w:r>'+r('44,403')))
    t=d.add_table(1,2); t.style='Table Grid'; t.cell(0,0).text='span'
    pp=t.cell(0,1).paragraphs[0]._p
    for x in (r('09'),'<w:r><w:noBreakHyphen/></w:r>',r('7654321')): pp.append(parse_xml(x.replace('<w:r>',f'<w:r {W}>',1)))
def multi_par(d):
    t=d.add_table(2,2); t.style='Table Grid'; fill(t,[['Item','Notes'],['x|y pipe','']]); c=t.cell(1,1); c.text='first 55,501'; c.add_paragraph('second 55,502'); c.add_paragraph('third 55,503',style='List Bullet')
def lists(d):
    for s,x in (('List Number','step 66,601'),('List Number 2','sub 66,602'),('List Number','step 66,603'),('List Bullet','dot 66,604')): d.add_paragraph(x,style=s)
def links(d):
    rid=d.part.relate_to('https://example.com/a','http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink',is_external=True)
    add(d,parse_xml(f'<w:p {W} xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">{r("See ")}<w:hyperlink r:id="{rid}">{r("LINK 88,801")}</w:hyperlink>{r(" and ")}<w:fldSimple w:instr=" REF x ">{r("88,802")}</w:fldSimple><w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText> PAGE </w:instrText></w:r><w:r><w:fldChar w:fldCharType="separate"/></w:r>{r("88,803")}<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'))
def smart(d): add(d,p_xml(r('Smart ')+f'<w:smartTag w:element="x">{r("99,901")}</w:smartTag><w:customXml w:element="y">{r(" 99,902")}</w:customXml>'))
def long_table(d):
    t=d.add_table(301,4); t.style='Table Grid'; rows=t._tbl.tr_lst
    for i,tr in enumerate(rows):
        v=['id','net','gross','rate'] if i==0 else [f'row{i}',f'{i*1013+100000:,}',f'({i*2027+200000:,})',f'{i/8:.3f}%']
        for tc,x in zip(tr.tc_lst,v): tc.p_lst[0].append(parse_xml(r(x).replace('<w:r>',f'<w:r {W}>',1)))
def table_header(d):
    d.sections[0].header.paragraphs[0].text='HEADER 12,121'; d.sections[0].footer.paragraphs[0].text='FOOTER 13,131'
    d.add_paragraph('body 14,141')
def superscript(d):
    p=d.add_paragraph('Area 1,234'); x=p.add_run('2'); x.font.superscript=True; p.add_run(' and 10'); x=p.add_run('3'); x.font.superscript=True; p.add_run(' units, H'); x=p.add_run('2'); x.font.subscript=True; p.add_run('O')
    t=d.add_table(1,2); t.style='Table Grid'; t.cell(0,0).text='note'; c=t.cell(0,1).paragraphs[0]; c.add_run('5,678'); x=c.add_run('1'); x.font.superscript=True
def moved(d):
    add(d,p_xml(f'<w:moveFrom w:id="7" w:author="a">{r("MOVED 21,001")}</w:moveFrom>'+r('old place')))
    add(d,p_xml(f'<w:moveTo w:id="8" w:author="a">{r("MOVED 21,001")}</w:moveTo>'+r(' new place')))
def cell_tracked(d):
    t=d.add_table(1,2); t.style='Table Grid'; t.cell(0,0).text='amount'
    t.cell(0,1).paragraphs[0]._p.extend(list(p_xml(f'<w:del w:id="1" w:author="a"><w:r><w:delText>24,001</w:delText></w:r></w:del><w:ins w:id="2" w:author="a">{r("24,002")}</w:ins>')))
def vmerge_long(d):
    t=d.add_table(4,2); t.style='Table Grid'; fill(t,[['Clause','Value'],['LONGCLAUSE text of the condition 25,001','1,1'],['','1,2'],['','1,3']]); t.cell(1,0).merge(t.cell(3,0))
def strike(d):
    p=d.add_paragraph('Was '); p.add_run('26,001').font.strike=True; p.add_run(' now 26,002; '); p.add_run('hidden 26,003').font.hidden=True
def equation(d):
    add(d,parse_xml(f'<w:p {W} xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">{r("Formula ")}<m:oMath><m:f><m:num><m:r><m:t>27,001</m:t></m:r></m:num><m:den><m:r><m:t>12</m:t></m:r></m:den></m:f></m:oMath>{r(" done")}</w:p>'))
def box_table(d):
    inner=f'<w:tbl><w:tblPr/><w:tblGrid><w:gridCol/><w:gridCol/></w:tblGrid><w:tr><w:tc><w:p>{r("boxkey")}</w:p></w:tc><w:tc><w:p>{r("28,001")}</w:p></w:tc></w:tr></w:tbl><w:p>{r("under 28,002")}</w:p>'
    add(d,parse_xml(f'<w:p {W} xmlns:v="urn:schemas-microsoft-com:vml"><w:r><w:pict><v:shape><v:textbox><w:txbxContent>{inner}</w:txbxContent></v:textbox></v:shape></w:pict></w:r></w:p>'))
def box_in_cell(d):
    t=d.add_table(1,2); t.style='Table Grid'; t.cell(0,0).text='cell 29,001'
    t.cell(0,1).paragraphs[0]._p.append(parse_xml(f'<w:r {W} xmlns:v="urn:schemas-microsoft-com:vml"><w:pict><v:shape><v:textbox><w:txbxContent><w:p>{r("cellbox 29,002")}</w:p></w:txbxContent></v:textbox></v:shape></w:pict></w:r>'))
def grid_before(d):
    t=d.add_table(3,3); t.style='Table Grid'; fill(t,[['A','B','C'],['x','30,001','30,002'],['y','30,003','30,004']])
    tr=t.rows[1]._tr; tr.remove(tr.tc_lst[0]); tr.insert(0,parse_xml(f'<w:trPr {W}><w:gridBefore w:val="1"/></w:trPr>'))
def heb_mixed(d):
    p=d.add_paragraph(); p.add_run('סכום של '); p.add_run('1,482').bold=True; p.add_run(',337').bold=True; p.add_run(' ש"ח ו-'); p.add_run('3'); p.add_run('.75%').italic=True
def cell_heading(d):
    t=d.add_table(2,2); t.style='Table Grid'; fill(t,[['','V'],['k','31,001']]); q=t.cell(0,0).paragraphs[0]; q.style='Heading 2'; q.add_run('Head 31,002')
def one_cell(d):
    t=d.add_table(1,1); t.style='Table Grid'; t.cell(0,0).text='FRAME 32,001'; t.cell(0,0).add_paragraph('second 32,002')
def del_row(d):
    t=d.add_table(3,2); t.style='Table Grid'; fill(t,[['K','V'],['deleted','23,001'],['kept','23,002']])
    tr=t.rows[1]._tr; tr.insert(0,parse_xml(f'<w:trPr {W}><w:del w:id="9" w:author="a"/></w:trPr>'))
    for x in list(tr.iter(qn('w:r'))):
        q=x.getparent(); i=list(q).index(x); dl=parse_xml(f'<w:del {W} w:id="10" w:author="a"/>'); q.remove(x)
        for tt in x.iter(qn('w:t')): tt.tag=qn('w:delText')
        dl.append(x); q.insert(i,dl)
def build(case, path):
    d = Document()
    d.add_heading('Section', 1)
    case(d)
    d.add_paragraph('Closing paragraph.')
    d.save(path)
