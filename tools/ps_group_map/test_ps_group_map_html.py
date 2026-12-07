"""HTML report tests (no AWS/moto). JS logic is exercised with node and skipped if node is absent."""
from __future__ import annotations

import csv
import io
import json
import re
import shutil
import subprocess

import pytest
from openpyxl import load_workbook

import ps_group_map as m

ARN = "arn:aws:sso:::permissionSet/ssoins-1111111111111111/ps-"
SEP = ", "
PS = [
    m.PermissionSetRow("AdminAccess", "ps-aaaa", ARN + "aaaa", ["Admins", "Ops"]),
    m.PermissionSetRow("Orphan", "ps-bbbb", ARN + "bbbb", []),
    m.PermissionSetRow('Évil "quoted"', "ps-cccc", ARN + "cccc", ['=HYPERLINK("http://x")', "</script><b>"]),
    m.PermissionSetRow("ReadOnly10", "ps-dddd", ARN + "dddd", ["Zeta"]),
    m.PermissionSetRow("ReadOnly2", "ps-eeee", ARN + "eeee", ["Zeta"]),
]
ROWS = [r.row(SEP) for r in PS]
node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def run_node(code, *args):
    return subprocess.run(
        ["node", "-e", code, *args], capture_output=True, text=True, check=True,
        env={"REPORT_JS": str(m.HERE / "report.js"), "PATH": "/usr/bin:/bin:/usr/local/bin"},
    ).stdout


def extract_data(html):
    return json.loads(re.search(r"window\.REPORT_DATA = (.*?);\n</script>", html, re.S).group(1))


def test_html_is_self_contained_and_data_round_trips():
    html = m.render_html(PS, SEP, True, "arn:test")
    data = extract_data(html)
    assert data["header"] == m.HEADER and data["rows"] == ROWS and data["exportHeader"] is True
    assert data["meta"]["instance"] == "arn:test"
    assert "/*REPORT_" not in html
    assert not re.search(r"<(link|img|iframe)\b|\bsrc=|\bhref=|@import|fetch\(|XMLHttpRequest|https?://[^\"' ]*\.(js|css)", html)
    assert html.count("</script>") == 2


def test_html_data_cannot_break_out_of_script_tag():
    assert "</script><b>" not in m.render_html(PS, SEP, True, "arn:test")


def test_html_keeps_column_b_and_no_header_only_affects_exports():
    data = extract_data(m.render_html(PS, SEP, False, "arn:test"))
    assert data["header"][1] == "" and data["exportHeader"] is False
    assert all(r[1] == "" for r in data["rows"])


@node
def test_js_filter_global_and_per_column():
    out = run_node(
        """const r=require(process.env.REPORT_JS);const rows=JSON.parse(process.argv[1]);
        console.log(JSON.stringify([
          r.filterRows(rows,'zeta',[]).length,
          r.filterRows(rows,'',['','','readonly2','']).map(x=>x[2]),
          r.filterRows(rows,'ZETA',['','','ReadOnly1','']).map(x=>x[2]),
          r.filterRows(rows,'',['','','','']).length,
          r.filterRows(rows,'nomatch',[]).length]))""",
        json.dumps(ROWS))
    assert json.loads(out) == [2, ["ReadOnly2"], ["ReadOnly10"], 5, 0]


@node
def test_js_sort_all_columns_natural_stable_and_reversible():
    out = run_node(
        """const r=require(process.env.REPORT_JS);const rows=JSON.parse(process.argv[1]);
        const names=(c,d)=>r.sortRows(rows,c,d).map(x=>x[2]);
        console.log(JSON.stringify([names(2,'asc'),names(2,'desc'),names(0,'asc'),names(3,'desc'),names(null,null),names(1,'asc')]))""",
        json.dumps(ROWS))
    asc, desc, by_group, by_id_desc, original, by_blank = json.loads(out)
    assert asc.index("ReadOnly2") < asc.index("ReadOnly10")  # numeric-aware
    assert desc == asc[::-1]
    assert by_group[0] == "Orphan"  # empty group list sorts first
    assert by_id_desc[0] == "ReadOnly2"
    assert original == [r[2] for r in ROWS]
    assert by_blank == original  # blank column B sort is stable


@node
def test_js_csv_export_quotes_commas_and_defuses_formulas():
    out = run_node(
        """const r=require(process.env.REPORT_JS);
        process.stdout.write(r.toCsv(['Groups','','PermissionSetName','PermissionSetId'],JSON.parse(process.argv[1])))""",
        json.dumps(ROWS))
    parsed = list(csv.reader(io.StringIO(out)))
    assert parsed[0] == m.HEADER
    assert parsed[1] == ["Admins, Ops", "", "AdminAccess", "ps-aaaa"]
    assert parsed[3][0].startswith("'=HYPERLINK") and parsed[3][2] == 'Évil "quoted"'
    assert all(row[1] == "" for row in parsed)


@node
@pytest.mark.parametrize("with_header", [True, False])
def test_js_xlsx_export_opens_in_openpyxl_with_same_layout(tmp_path, with_header):
    path = tmp_path / "js.xlsx"
    run_node(
        """const r=require(process.env.REPORT_JS);const fs=require('fs');
        const h=process.argv[2]==='1'?['Groups','','PermissionSetName','PermissionSetId']:null;
        fs.writeFileSync(process.argv[3],r.buildXlsx(h,JSON.parse(process.argv[1])))""",
        json.dumps(ROWS), "1" if with_header else "0", str(path))
    ws = load_workbook(path).active
    offset = 1 if with_header else 0
    if with_header:
        assert [c.value for c in ws[1]] == ["Groups", None, "PermissionSetName", "PermissionSetId"]
        assert ws.freeze_panes == "A2" and ws.auto_filter.ref == f"A1:D{len(ROWS) + 1}"
    assert ws.max_row == len(ROWS) + offset
    assert ws.cell(1 + offset, 1).value == "Admins, Ops"
    assert ws.cell(3 + offset, 1).data_type == "s" and ws.cell(3 + offset, 1).value.startswith("=HYPERLINK")
    assert ws.cell(3 + offset, 3).value == 'Évil "quoted"'
    assert all(ws.cell(r, 2).value is None for r in range(1, ws.max_row + 1))
    assert ws.cell(2 + offset, 1).value is None


@node
def test_js_crc32_known_vector():
    out = run_node("process.stdout.write(String(require(process.env.REPORT_JS).crc32(new TextEncoder().encode('123456789'))))")
    assert out == str(0xCBF43926)


def test_main_writes_xlsx_and_interactive_html(tmp_path, monkeypatch):
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setattr(m, "get_session", lambda profile, region: object())
    monkeypatch.setattr(m, "build_rows", lambda session, arn: ("arn:aws:sso:::instance/ssoins-1", list(PS)))
    monkeypatch.setattr("sys.argv", ["ps_group_map.py", "-o", str(tmp_path / "out"), "--no-header"])
    m.main()
    ws = load_workbook(tmp_path / "out.xlsx").active
    assert [c.value for c in ws[1]] == ["Admins, Ops", None, "AdminAccess", "ps-aaaa"]
    data = extract_data((tmp_path / "out.html").read_text(encoding="utf-8"))
    assert data["rows"] == ROWS and data["exportHeader"] is False
