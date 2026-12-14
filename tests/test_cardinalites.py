#!/usr/bin/env python3
"""Cardinality markers: off by default, toggled by the toolbar button, blue with
a short label on the hovered/isolated table's links.

Checks, in a real headless render: no crow's-foot markers until the toggle is
pressed; markers appear after it; isolating a table draws the vif (blue) markers
plus the short cardinality labels on its links.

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
    function markup() { return svg.innerHTML + svgVif.innerHTML; }
    var avantToggle = /class="marque/.test(markup());
    document.getElementById('btnCard').click();
    var apresToggle = (markup().match(/class="marque/g) || []).length;
    var actif = document.getElementById('btnCard').classList.contains('actif');
    isoler('public.invoice');
    setTimeout(function () {
      var vh = svgVif.innerHTML;
      document.title = JSON.stringify({
        err: window._e || 'none',
        avantToggle: avantToggle,
        apresToggle: apresToggle,
        actif: actif,
        vifMark: /class="marque vif"/.test(vh),
        label: /class="cardtxt"/.test(vh)
      });
    }, 700);
  }, 300);
});
</script>
"""


def principal():
    binaire = chrome_binaire('test_cardinalites')
    with tempfile.TemporaryDirectory() as td:
        page = Path(td) / 'chinook.html'
        generer(RACINE / 'exemples' / 'chinook.sql', page, '--titre', 'Chinook')
        injecter(page, SONDE)
        r, titre_page = mesure(binaire, f'file://{page}', 4000)
        if r is None:
            print(f'test_cardinalites : FAIL — no measurement (title={titre_page!r})')
            return 1
        echecs = []
        if r['err'] != 'none':
            echecs.append(f"JS error: {r['err']}")
        if r['avantToggle']:
            echecs.append('markers present before the toggle (should be off by default)')
        if r['apresToggle'] <= 0:
            echecs.append('no markers after pressing the toggle')
        if not r['actif']:
            echecs.append('the toggle button did not become active')
        if not r['vifMark']:
            echecs.append('isolating a table drew no blue (vif) markers on its links')
        if not r['label']:
            echecs.append('isolating a table showed no cardinality label')
        if echecs:
            print('test_cardinalites : FAIL')
            for e in echecs:
                print('  ' + e)
            return 1
        print(f"cardinalites : off by default, {r['apresToggle']} markers on toggle, "
              "blue markers + labels on the isolated table")
    return 0


if __name__ == '__main__':
    sys.exit(principal())
