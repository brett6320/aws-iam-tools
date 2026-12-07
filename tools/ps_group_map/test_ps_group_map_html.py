"""HTML report tests (no AWS/moto). JS logic is exercised with node and skipped if node is absent."""
from __future__ import annotations

import csv
import io
import json
import re
import shutil
import subprocess
from datetime import datetime, timezone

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


def test_html_has_three_columns_no_blank_and_no_header_only_affects_exports():
    html = m.render_html(PS, SEP, False, "arn:test")
    data = extract_data(html)
    assert data["header"] == ["Groups", "PermissionSetName", "PermissionSetId"] and data["exportHeader"] is False
    assert all(h for h in data["header"])
    assert all(len(r) == 3 for r in data["rows"])
    assert "(blank)" not in html and "c-blank" not in html


@node
def test_js_filter_global_and_per_column():
    out = run_node(
        """const r=require(process.env.REPORT_JS);const rows=JSON.parse(process.argv[1]);
        console.log(JSON.stringify([
          r.filterRows(rows,'zeta',[]).length,
          r.filterRows(rows,'',['','readonly2','']).map(x=>x[1]),
          r.filterRows(rows,'ZETA',['','ReadOnly1','']).map(x=>x[1]),
          r.filterRows(rows,'',['','','']).length,
          r.filterRows(rows,'nomatch',[]).length]))""",
        json.dumps(ROWS))
    assert json.loads(out) == [2, ["ReadOnly2"], ["ReadOnly10"], 5, 0]


@node
def test_js_sort_all_columns_natural_stable_and_reversible():
    out = run_node(
        """const r=require(process.env.REPORT_JS);const rows=JSON.parse(process.argv[1]);
        const names=(c,d)=>r.sortRows(rows,c,d).map(x=>x[1]);
        console.log(JSON.stringify([names(1,'asc'),names(1,'desc'),names(0,'asc'),names(2,'desc'),names(null,null)]))""",
        json.dumps(ROWS))
    asc, desc, by_group, by_id_desc, original = json.loads(out)
    assert asc.index("ReadOnly2") < asc.index("ReadOnly10")  # numeric-aware
    assert desc == asc[::-1]
    assert by_group[0] == "Orphan"  # empty group list sorts first
    assert by_id_desc[0] == "ReadOnly2"
    assert original == [r[1] for r in ROWS]


@node
def test_js_csv_export_quotes_commas_and_defuses_formulas():
    out = run_node(
        """const r=require(process.env.REPORT_JS);
        process.stdout.write(r.toCsv(['Groups','PermissionSetName','PermissionSetId'],JSON.parse(process.argv[1])))""",
        json.dumps(ROWS))
    parsed = list(csv.reader(io.StringIO(out)))
    assert parsed[0] == m.HEADER
    assert parsed[1] == ["Admins, Ops", "AdminAccess", "ps-aaaa"]
    assert parsed[3][0].startswith("'=HYPERLINK") and parsed[3][1] == 'Évil "quoted"'
    assert all(len(row) == 3 and all(row[1:]) for row in parsed)


@node
@pytest.mark.parametrize("with_header", [True, False])
def test_js_xlsx_export_opens_in_openpyxl_with_same_layout(tmp_path, with_header):
    path = tmp_path / "js.xlsx"
    run_node(
        """const r=require(process.env.REPORT_JS);const fs=require('fs');
        const h=process.argv[2]==='1'?['Groups','PermissionSetName','PermissionSetId']:null;
        fs.writeFileSync(process.argv[3],r.buildXlsx(h,JSON.parse(process.argv[1])))""",
        json.dumps(ROWS), "1" if with_header else "0", str(path))
    ws = load_workbook(path).active
    offset = 1 if with_header else 0
    if with_header:
        assert [c.value for c in ws[1]] == ["Groups", "PermissionSetName", "PermissionSetId"]
        assert ws.freeze_panes == "A2" and ws.auto_filter.ref == f"A1:C{len(ROWS) + 1}"
    assert ws.max_row == len(ROWS) + offset and ws.max_column == 3
    assert ws.cell(1 + offset, 1).value == "Admins, Ops"
    assert ws.cell(3 + offset, 1).data_type == "s" and ws.cell(3 + offset, 1).value.startswith("=HYPERLINK")
    assert ws.cell(3 + offset, 2).value == 'Évil "quoted"'
    assert ws.cell(1 + offset, 3).value == "ps-aaaa"
    assert ws.cell(2 + offset, 1).value is None


@node
def test_js_crc32_known_vector():
    out = run_node("process.stdout.write(String(require(process.env.REPORT_JS).crc32(new TextEncoder().encode('123456789'))))")
    assert out == str(0xCBF43926)


def _theme_vars(html):
    dark = dict(re.findall(r"(--[\w-]+):\s*(#[0-9a-fA-F]{6})", re.search(r"^:root \{(.*?)^\}", html, re.S | re.M).group(1)))
    light_block = re.search(r'^:root\[data-theme="light"\] \{(.*?)^\}', html, re.S | re.M).group(1)
    return dark, {**dark, **dict(re.findall(r"(--[\w-]+):\s*(#[0-9a-fA-F]{6})", light_block))}


def _contrast(a, b):
    def lum(h):
        ch = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        ch = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in ch]
        return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2]
    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_html_defaults_to_dark_with_visible_toggle_and_ignores_os_preference():
    html = m.render_html(PS, SEP, True, "arn:test")
    assert re.search(r'<html[^>]*\bdata-theme="dark"', html)
    assert 'id="theme-toggle"' in html and "Switch to light mode" in html
    assert "prefers-color-scheme" not in html  # dark on first load regardless of OS setting


@pytest.mark.parametrize("pair", [
    ("--text", "--bg", 4.5), ("--muted", "--bg", 4.5), ("--text", "--alt", 4.5), ("--muted", "--alt", 4.5),
    ("--head-text", "--head-bg", 4.5), ("--input-text", "--input-bg", 4.5), ("--muted", "--input-bg", 4.5),
    ("--muted", "--filter-bg", 4.5), ("--btn-text", "--btn-bg", 4.5),
    ("--input-border", "--bg", 3.0), ("--input-border", "--filter-bg", 3.0), ("--btn-border", "--bg", 3.0),
    ("--focus", "--bg", 3.0),
])
@pytest.mark.parametrize("theme", [0, 1], ids=["dark", "light"])
def test_theme_palettes_meet_wcag_contrast(theme, pair):
    fg, bg, minimum = pair
    colors = _theme_vars(m.render_html(PS, SEP, True, "arn:test"))[theme]
    assert _contrast(colors[fg], colors[bg]) >= minimum, (fg, bg)


def test_theme_palettes_define_the_same_variables():
    dark, light = _theme_vars(m.render_html(PS, SEP, True, "arn:test"))
    assert set(dark) == set(light)


@node
def test_js_theme_helpers_default_dark_and_whitelist_stored_value():
    out = run_node(
        """const r=require(process.env.REPORT_JS);
        const store=v=>({getItem:()=>v});
        const boom={getItem(){throw new Error('SecurityError')},setItem(){throw new Error('QuotaExceeded')}};
        const mem={};const ok={getItem:k=>k in mem?mem[k]:null,setItem:(k,v)=>{mem[k]=v}};
        const saved=[r.saveTheme(ok,'light'),r.loadTheme(ok),r.saveTheme(ok,'<script>'),r.loadTheme(ok)];
        console.log(JSON.stringify([
          r.loadTheme(store(null)),r.loadTheme(store('light')),r.loadTheme(store('dark')),
          r.loadTheme(store('"><img src=x onerror=alert(1)>')),r.loadTheme(store('LIGHT')),
          r.loadTheme(boom),r.loadTheme(null),r.loadTheme(undefined),
          r.saveTheme(boom,'light'),r.saveTheme(null,'light'),
          r.otherTheme('dark'),r.otherTheme('light'),r.otherTheme('junk'),
          saved,Object.values(mem)]))""")
    assert json.loads(out) == [
        "dark", "light", "dark", "dark", "dark", "dark", "dark", "dark",
        False, False, "light", "dark", "light",
        [True, "light", True, "dark"], ["dark"],
    ]


def test_html_caps_column_a_with_fixed_layout_and_keeps_exported_values_unchanged():
    html = m.render_html(PS, SEP, True, "arn:test")
    assert re.search(r"table-layout:\s*fixed", html)
    assert len(re.findall(r"<col class=", html)) == 3
    data = extract_data(html)
    assert data["sep"] == SEP
    assert data["rows"] == ROWS  # A stays the joined string, B name, C id


@node
def test_js_split_groups_is_display_only_and_safe_for_odd_separators():
    out = run_node(
        """const r=require(process.env.REPORT_JS);
        console.log(JSON.stringify([r.splitGroups('A, B, C',', '),r.splitGroups('',', '),r.splitGroups('A, B',''),
          r.splitGroups('A, B',undefined),r.splitGroups('A;B',';'),r.splitGroups('Domain Admins, Ops',', ')]))""")
    assert json.loads(out) == [["A", "B", "C"], [""], ["A, B"], ["A, B"], ["A", "B"], ["Domain Admins", "Ops"]]


ACCOUNT = "123456789012"
NOW = datetime(2026, 12, 7, 23, 59, 58, tzinfo=timezone.utc)
STEM_RE = r"ps_group_map_123456789012_20261207T235958Z_[0-9a-f]{6}"


def run_main(monkeypatch, *argv):
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setattr(m, "get_session", lambda profile, region: object())
    monkeypatch.setattr(m, "get_account_id", lambda session: ACCOUNT)
    monkeypatch.setattr(m, "build_rows", lambda session, arn: ("arn:aws:sso:::instance/ssoins-1", list(PS)))
    monkeypatch.setattr("sys.argv", ["ps_group_map.py", *argv])
    m.main()


def test_output_paths_layout_shared_stem_and_account_id_in_filename(tmp_path):
    paths = m.output_paths(str(tmp_path), ACCOUNT, None, NOW, ["xlsx", "html"])
    folder = tmp_path / "2026-12-07" / ACCOUNT
    assert set(paths) == {"xlsx", "html"}
    assert all(p.parent == folder for p in paths.values())
    assert re.fullmatch(STEM_RE + r"\.xlsx", paths["xlsx"].name)
    assert paths["xlsx"].stem == paths["html"].stem and paths["html"].suffix == ".html"


def test_output_paths_alias_only_when_filesystem_safe(tmp_path, caplog):
    ok = m.output_paths(str(tmp_path), ACCOUNT, "my-alias", NOW, ["xlsx"])["xlsx"]
    assert ok.parent.name == f"{ACCOUNT}-my-alias" and ok.name.startswith(f"ps_group_map_{ACCOUNT}_")
    for bad in ("../evil", "a/b", "My Alias", "x", "-lead", "trail-", "a" * 64, "ünï"):
        p = m.output_paths(str(tmp_path), ACCOUNT, bad, NOW, ["xlsx"])["xlsx"]
        assert p.parent == tmp_path / "2026-12-07" / ACCOUNT, bad
    assert "Ignoring account alias" in caplog.text


def test_output_paths_names_are_unique_per_call(tmp_path):
    names = {m.output_paths(str(tmp_path), ACCOUNT, None, NOW, ["xlsx"])["xlsx"].name for _ in range(50)}
    assert len(names) == 50


def test_output_paths_skips_a_stem_that_already_exists(tmp_path, monkeypatch):
    tokens = iter(["aaaaaa", "aaaaaa", "bbbbbb"])
    monkeypatch.setattr(m.secrets, "token_hex", lambda n: next(tokens))
    folder = tmp_path / "2026-12-07" / ACCOUNT
    folder.mkdir(parents=True)
    (folder / f"ps_group_map_{ACCOUNT}_20261207T235958Z_aaaaaa.html").write_text("keep")  # only one of the pair exists
    paths = m.output_paths(str(tmp_path), ACCOUNT, None, NOW, ["xlsx", "html"])
    assert paths["xlsx"].name.endswith("_bbbbbb.xlsx") and paths["html"].name.endswith("_bbbbbb.html")


def test_writers_never_overwrite_existing_files(tmp_path):
    x, h = tmp_path / "a" / "f.xlsx", tmp_path / "a" / "f.html"
    m.write_xlsx(x, PS, SEP, True)
    m.write_html(h, PS, SEP, True, "arn:test")
    before = (x.read_bytes(), h.read_bytes())
    with pytest.raises(FileExistsError):
        m.write_xlsx(x, [], SEP, True)
    with pytest.raises(FileExistsError):
        m.write_html(h, [], SEP, True, "arn:other")
    assert (x.read_bytes(), h.read_bytes()) == before


def test_main_writes_date_account_layout_and_prints_paths(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(m, "datetime", type("D", (), {"now": staticmethod(lambda tz=None: NOW)}))
    run_main(monkeypatch, "--output-dir", str(tmp_path), "--account-alias", "prod-acct", "--no-header")
    folder = tmp_path / "2026-12-07" / f"{ACCOUNT}-prod-acct"
    files = sorted(folder.iterdir())
    assert [f.suffix for f in files] == [".html", ".xlsx"]
    assert all(re.fullmatch(STEM_RE, f.stem) for f in files) and files[0].stem == files[1].stem
    ws = load_workbook(folder / f"{files[0].stem}.xlsx").active
    assert [c.value for c in ws[1]] == ["Admins, Ops", "AdminAccess", "ps-aaaa"]
    data = extract_data(files[0].read_text(encoding="utf-8"))
    assert data["rows"] == ROWS and data["exportHeader"] is False
    err = capsys.readouterr().err
    assert [ln for ln in err.splitlines() if ln.startswith("Wrote ")] == [f"Wrote {f}" for f in
        (folder / f"{files[0].stem}.xlsx", folder / f"{files[0].stem}.html")]


def test_main_two_runs_never_collide(tmp_path, monkeypatch):
    for _ in range(2):
        run_main(monkeypatch, "--output-dir", str(tmp_path))
    files = list((tmp_path / datetime.now(timezone.utc).strftime("%Y-%m-%d") / ACCOUNT).iterdir())
    assert len(files) == 4 and len({f.name for f in files}) == 4


def test_main_default_output_dir_is_relative_output(tmp_path, monkeypatch):
    monkeypatch.delenv("PSMAP_OUTPUT_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    run_main(monkeypatch, "--no-html")
    found = list((tmp_path / "output").glob(f"*/{ACCOUNT}/ps_group_map_{ACCOUNT}_*.xlsx"))
    assert len(found) == 1 and not list(tmp_path.rglob("*.html"))


def test_main_deprecated_output_flag_names_a_directory(tmp_path, monkeypatch, caplog):
    run_main(monkeypatch, "-o", str(tmp_path / "legacy"), "--no-html")
    assert len(list((tmp_path / "legacy").glob(f"*/{ACCOUNT}/*.xlsx"))) == 1
    assert "deprecated" in caplog.text


def test_main_json_only_creates_no_files_and_keeps_stdout_json(tmp_path, monkeypatch, capsys):
    run_main(monkeypatch, "--output-dir", str(tmp_path / "o"), "--no-xlsx", "--no-html", "--json")
    out = capsys.readouterr()
    assert [r["permission_set_name"] for r in json.loads(out.out)][0] == "AdminAccess"
    assert not (tmp_path / "o").exists() and "Wrote " not in out.err


def test_main_json_with_files_keeps_stdout_clean(tmp_path, monkeypatch, capsys):
    run_main(monkeypatch, "--output-dir", str(tmp_path), "--json", "-q")
    out = capsys.readouterr()
    json.loads(out.out)
    assert out.err.count("Wrote ") == 2
