(function (root) {
  "use strict";

  var collator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });

  function filterRows(rows, globalText, colTexts) {
    var g = String(globalText || "").trim().toLowerCase();
    var cols = (colTexts || []).map(function (t) { return String(t || "").trim().toLowerCase(); });
    return rows.filter(function (row) {
      if (g && !row.some(function (c) { return String(c).toLowerCase().indexOf(g) !== -1; })) return false;
      return cols.every(function (t, i) {
        return !t || String(row[i] === undefined ? "" : row[i]).toLowerCase().indexOf(t) !== -1;
      });
    });
  }

  function sortRows(rows, col, dir) {
    if (col === null || col === undefined || !dir) return rows.slice();
    var sign = dir === "desc" ? -1 : 1;
    return rows
      .map(function (row, i) { return { row: row, i: i }; })
      .sort(function (a, b) {
        return sign * collator.compare(String(a.row[col]), String(b.row[col])) || a.i - b.i;
      })
      .map(function (x) { return x.row; });
  }

  function csvCell(value) {
    var s = String(value);
    if (/^[=+\-@\t\r]/.test(s)) s = "'" + s;
    return /[",\r\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
  }

  function toCsv(header, rows) {
    var lines = [];
    if (header) lines.push(header.map(csvCell).join(","));
    rows.forEach(function (r) { lines.push(r.map(csvCell).join(",")); });
    return lines.join("\n") + "\n";
  }

  var crcTable = (function () {
    var t = new Uint32Array(256);
    for (var n = 0; n < 256; n++) {
      var c = n;
      for (var k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
      t[n] = c >>> 0;
    }
    return t;
  })();

  function crc32(bytes) {
    var c = 0xffffffff;
    for (var i = 0; i < bytes.length; i++) c = crcTable[(c ^ bytes[i]) & 0xff] ^ (c >>> 8);
    return (c ^ 0xffffffff) >>> 0;
  }

  function zipStore(files) {
    var enc = new TextEncoder();
    var parts = [];
    var central = [];
    var offset = 0;
    var DOS_TIME = 0, DOS_DATE = (30 << 9) | (1 << 5) | 1; // 2010-01-01, fixed for reproducibility
    files.forEach(function (f) {
      var name = enc.encode(f.name);
      var data = enc.encode(f.data);
      var crc = crc32(data);
      var local = new DataView(new ArrayBuffer(30));
      local.setUint32(0, 0x04034b50, true);
      local.setUint16(4, 20, true);
      local.setUint16(6, 0x0800, true);
      local.setUint16(8, 0, true);
      local.setUint16(10, DOS_TIME, true);
      local.setUint16(12, DOS_DATE, true);
      local.setUint32(14, crc, true);
      local.setUint32(18, data.length, true);
      local.setUint32(22, data.length, true);
      local.setUint16(26, name.length, true);
      local.setUint16(28, 0, true);
      parts.push(new Uint8Array(local.buffer), name, data);
      var cen = new DataView(new ArrayBuffer(46));
      cen.setUint32(0, 0x02014b50, true);
      cen.setUint16(4, 20, true);
      cen.setUint16(6, 20, true);
      cen.setUint16(8, 0x0800, true);
      cen.setUint16(10, 0, true);
      cen.setUint16(12, DOS_TIME, true);
      cen.setUint16(14, DOS_DATE, true);
      cen.setUint32(16, crc, true);
      cen.setUint32(20, data.length, true);
      cen.setUint32(24, data.length, true);
      cen.setUint16(28, name.length, true);
      cen.setUint32(42, offset, true);
      central.push(new Uint8Array(cen.buffer), name);
      offset += 30 + name.length + data.length;
    });
    var cenSize = central.reduce(function (n, p) { return n + p.length; }, 0);
    var end = new DataView(new ArrayBuffer(22));
    end.setUint32(0, 0x06054b50, true);
    end.setUint16(8, files.length, true);
    end.setUint16(10, files.length, true);
    end.setUint32(12, cenSize, true);
    end.setUint32(16, offset, true);
    var all = parts.concat(central, [new Uint8Array(end.buffer)]);
    var out = new Uint8Array(all.reduce(function (n, p) { return n + p.length; }, 0));
    var pos = 0;
    all.forEach(function (p) { out.set(p, pos); pos += p.length; });
    return out;
  }

  function xmlEscape(s) {
    return String(s)
      .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\uFFFE\uFFFF]/g, "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function colLetter(i) { return String.fromCharCode(65 + i); }

  function buildXlsx(header, rows) {
    var NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main";
    var RNS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships";
    var width = 4;
    var ncols = rows.reduce(function (n, r) { return Math.max(n, r.length); }, header ? header.length : 0) || 1;
    var widths = [];
    for (var c = 0; c < ncols; c++) {
      var max = 0;
      (header ? [header] : []).concat(rows).forEach(function (r) {
        max = Math.max(max, String(r[c] === undefined ? "" : r[c]).length);
      });
      widths.push(max === 0 ? width : Math.min(Math.max(max + 2, 10), 80));
    }
    var sheetRows = [];
    var rowNum = 0;
    function addRow(values, style) {
      rowNum++;
      var cells = values.map(function (v, i) {
        var s = v === undefined || v === null ? "" : String(v);
        var ref = colLetter(i) + rowNum;
        if (s === "") return style ? '<c r="' + ref + '" s="' + style + '"/>' : "";
        return '<c r="' + ref + '" t="inlineStr"' + (style ? ' s="' + style + '"' : "") +
          '><is><t xml:space="preserve">' + xmlEscape(s) + "</t></is></c>";
      });
      sheetRows.push('<row r="' + rowNum + '">' + cells.join("") + "</row>");
    }
    if (header) addRow(header, 1);
    rows.forEach(function (r) { addRow(r, 0); });
    var last = Math.max(rowNum, 1);
    var sheet =
      '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="' + NS + '">' +
      "<sheetViews><sheetView workbookViewId=\"0\">" +
      (header ? '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>' : "") +
      "</sheetView></sheetViews><cols>" +
      widths.map(function (w, i) { return '<col min="' + (i + 1) + '" max="' + (i + 1) + '" width="' + w + '" customWidth="1"/>'; }).join("") +
      "</cols><sheetData>" + sheetRows.join("") + "</sheetData>" +
      (header ? '<autoFilter ref="A1:' + colLetter(ncols - 1) + last + '"/>' : "") + "</worksheet>";
    var styles =
      '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><styleSheet xmlns="' + NS + '">' +
      '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font></fonts>' +
      '<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF1F4E78"/><bgColor indexed="64"/></patternFill></fill></fills>' +
      '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>' +
      '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>' +
      '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/></cellXfs>' +
      '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>';
    return zipStore([
      { name: "[Content_Types].xml", data: '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>' },
      { name: "_rels/.rels", data: '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="' + RNS + '/officeDocument" Target="xl/workbook.xml"/></Relationships>' },
      { name: "xl/workbook.xml", data: '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook xmlns="' + NS + '" xmlns:r="' + RNS + '"><sheets><sheet name="PermissionSets" sheetId="1" r:id="rId1"/></sheets></workbook>' },
      { name: "xl/_rels/workbook.xml.rels", data: '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="' + RNS + '/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="' + RNS + '/styles" Target="styles.xml"/></Relationships>' },
      { name: "xl/styles.xml", data: styles },
      { name: "xl/worksheets/sheet1.xml", data: sheet },
    ]);
  }

  // Display only: lets the browser wrap between groups, never inside a group name. Exports use the unsplit row values.
  function splitGroups(text, sep) {
    var s = String(text);
    if (!sep || !s) return [s];
    return s.split(sep);
  }

  var THEME_KEY = "ps_group_map.theme";

  // Anything other than the literal "light" resolves to dark, so stored values never reach the DOM unchecked.
  function normalizeTheme(value) { return value === "light" ? "light" : "dark"; }

  function loadTheme(storage) {
    try { return normalizeTheme(storage.getItem(THEME_KEY)); } catch (e) { return "dark"; }
  }

  function saveTheme(storage, theme) {
    try { storage.setItem(THEME_KEY, normalizeTheme(theme)); return true; } catch (e) { return false; }
  }

  function otherTheme(theme) { return normalizeTheme(theme) === "dark" ? "light" : "dark"; }

  var api = {
    filterRows: filterRows, sortRows: sortRows, toCsv: toCsv, buildXlsx: buildXlsx, crc32: crc32,
    splitGroups: splitGroups, normalizeTheme: normalizeTheme, loadTheme: loadTheme, saveTheme: saveTheme, otherTheme: otherTheme,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
    return;
  }
  root.Report = api;

  function init() {
    var data = root.REPORT_DATA;
    var $ = function (id) { return document.getElementById(id); };
    var labels = data.header;
    var state = { sortCol: null, sortDir: null, global: "", cols: data.header.map(function () { return ""; }) };
    var thead = $("head-row");
    var filterRow = $("filter-row");
    var tbody = $("body");
    var storage = null;
    try { storage = root.localStorage; } catch (e) { /* storage blocked: theme just won't persist */ }
    var theme = loadTheme(storage);
    var themeBtn = $("theme-toggle");

    function applyTheme() {
      document.documentElement.setAttribute("data-theme", theme);
      themeBtn.textContent = "Switch to " + otherTheme(theme) + " mode";
    }
    themeBtn.addEventListener("click", function () {
      theme = otherTheme(theme);
      saveTheme(storage, theme);
      applyTheme();
    });
    applyTheme();

    $("meta").textContent = data.meta.instance + " \u00b7 " + data.rows.length + " permission sets \u00b7 generated " + data.meta.generated;

    labels.forEach(function (label, i) {
      var th = document.createElement("th");
      var btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = label;
      btn.addEventListener("click", function () {
        if (state.sortCol !== i) { state.sortCol = i; state.sortDir = "asc"; }
        else if (state.sortDir === "asc") state.sortDir = "desc";
        else { state.sortCol = null; state.sortDir = null; }
        render();
      });
      th.appendChild(btn);
      thead.appendChild(th);
      var fth = document.createElement("th");
      var input = document.createElement("input");
      input.type = "search";
      input.placeholder = "Filter " + label;
      input.setAttribute("aria-label", "Filter column " + label);
      input.addEventListener("input", function () { state.cols[i] = input.value; render(); });
      fth.appendChild(input);
      filterRow.appendChild(fth);
    });

    function view() {
      return sortRows(filterRows(data.rows, state.global, state.cols), state.sortCol, state.sortDir);
    }

    function render() {
      var rows = view();
      Array.prototype.forEach.call(thead.children, function (th, i) {
        var active = state.sortCol === i;
        th.setAttribute("aria-sort", active ? (state.sortDir === "asc" ? "ascending" : "descending") : "none");
        th.firstChild.textContent = labels[i] + (active ? (state.sortDir === "asc" ? " ▲" : " ▼") : "");
      });
      tbody.textContent = "";
      var frag = document.createDocumentFragment();
      rows.forEach(function (r) {
        var tr = document.createElement("tr");
        r.forEach(function (cell, ci) {
          var td = document.createElement("td");
          var parts = ci === 0 ? splitGroups(cell, data.sep) : [cell];
          if (parts.length < 2) td.textContent = cell;
          else parts.forEach(function (g, gi) {
            // Separator punctuation stays glued to its group; only the trailing whitespace is a wrap point.
            var core = data.sep.replace(/\s+$/, "");
            var span = document.createElement("span");
            span.className = "grp";
            span.textContent = gi < parts.length - 1 ? g + core : g;
            td.appendChild(span);
            if (gi < parts.length - 1) td.appendChild(document.createTextNode(data.sep.slice(core.length)));
          });
          tr.appendChild(td);
        });
        frag.appendChild(tr);
      });
      tbody.appendChild(frag);
      $("count").textContent = "Showing " + rows.length + " of " + data.rows.length + " permission sets";
    }

    function download(name, blob) {
      var a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = name;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
    }

    var exportHeader = data.exportHeader ? data.header : null;
    $("global").addEventListener("input", function (e) { state.global = e.target.value; render(); });
    $("clear").addEventListener("click", function () {
      state.global = ""; state.cols = state.cols.map(function () { return ""; });
      $("global").value = "";
      Array.prototype.forEach.call(filterRow.querySelectorAll("input"), function (i) { i.value = ""; });
      render();
    });
    $("export-csv").addEventListener("click", function () {
      download("ps_group_map.csv", new Blob([toCsv(exportHeader, view())], { type: "text/csv;charset=utf-8" }));
    });
    $("export-xlsx").addEventListener("click", function () {
      download("ps_group_map.xlsx", new Blob([buildXlsx(exportHeader, view())],
        { type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" }));
    });
    render();
  }

  if (typeof document !== "undefined") init();
})(typeof window !== "undefined" ? window : this);
