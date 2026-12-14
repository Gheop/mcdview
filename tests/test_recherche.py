#!/usr/bin/env python3
"""Search suggestions list every table name before any column name.

The search input is a native <datalist>; the browser shows matching options in
document order. When a table name is shared by several tables (e.g. etablissement
/ etablissementindividu / etablissementtelephone), one table's column options
must not crowd out its sibling tables. So all table <option>s are inserted first,
then all column <option>s. This checks that ordering invariant in a real render.

Skips cleanly when no Chrome binary is available."""
import sys
import tempfile
from pathlib import Path
from chrome import RACINE, chrome_binaire, generer, injecter, mesure


SONDE = r"""
<script>
window.onerror = function (m) { window._e = m; };
window.addEventListener('load', function () {
  setTimeout(function () {
    var opts = [].map.call(document.getElementById('noms').querySelectorAll('option'),
                           function (o) { return o.value; });
    var tkeys = {};
    D.tables.forEach(function (t) { tkeys[t.schema + '.' + t.nom] = 1; });
    var seenCol = false, tableAfterCol = 0;
    opts.forEach(function (v) {
      if (tkeys[v]) { if (seenCol) tableAfterCol++; } else { seenCol = true; }
    });
    document.title = JSON.stringify({
      err: window._e || 'none',
      opts: opts.length,
      tables: D.tables.length,
      hasCols: opts.some(function (v) { return !tkeys[v]; }),
      tableAfterCol: tableAfterCol
    });
  }, 300);
});
</script>
"""


def principal():
    binaire = chrome_binaire('test_recherche')
    with tempfile.TemporaryDirectory() as td:
        page = Path(td) / 'chinook.html'
        generer(RACINE / 'exemples' / 'chinook.sql', page, '--titre', 'Chinook')
        injecter(page, SONDE)
        r, titre_page = mesure(binaire, f'file://{page}', 3000)
        if r is None:
            print(f'test_recherche : FAIL — no measurement (title={titre_page!r})')
            return 1
        echecs = []
        if r['err'] != 'none':
            echecs.append(f"JS error: {r['err']}")
        if not r['hasCols']:
            echecs.append('no column options in the datalist (colonnesEnAuto expected on this model)')
        if r['opts'] <= r['tables']:
            echecs.append(f"datalist has {r['opts']} options for {r['tables']} tables (columns missing)")
        if r['tableAfterCol'] != 0:
            echecs.append(f"{r['tableAfterCol']} table option(s) placed after a column option "
                          "(a matching table can be crowded out by another table's columns)")
        if echecs:
            print('test_recherche : FAIL')
            for e in echecs:
                print('  ' + e)
            return 1
        print(f"recherche : {r['tables']} table options all precede the column options "
              f"({r['opts']} total)")
    return 0


if __name__ == '__main__':
    sys.exit(principal())
