#!/usr/bin/env python3
"""The detail panel never grows wider than itself.

A DEFAULT like nextval('public.customer_customer_id_seq'::regclass), or a long
table or column name, has no break point. Without a wrap rule it widened the
column table past the panel: the type column was clipped on the right, and a
column search (scrollIntoView on the matched row) scrolled the panel sideways,
cutting the start of the title ("ustomer"). In a real headless render:
  - Pagila: every table's detail fits (scrollWidth <= clientWidth);
  - a synthetic model with 60+ character names fits too;
  - searching the column "email" leaves the panel unscrolled (scrollLeft 0)
    with the matched row highlighted.

Skips cleanly when no Chrome binary is available."""
import sys
import tempfile
from pathlib import Path
from chrome import RACINE, chrome_binaire, generer, injecter, mesure


LONG = 'virtual_registries_packages_maven_cache_remote_entry_states'
SQL_LONG = f"""
CREATE TABLE public.{LONG} (
    id bigint NOT NULL,
    {LONG}_reference_identifier bigint DEFAULT nextval('public.{LONG}_id_seq'::regclass) NOT NULL,
    CONSTRAINT {LONG}_pkey PRIMARY KEY (id)
);
CREATE TABLE public.enfant (
    id bigint NOT NULL,
    {LONG}_id bigint,
    CONSTRAINT enfant_pkey PRIMARY KEY (id),
    CONSTRAINT enfant_fk FOREIGN KEY ({LONG}_id) REFERENCES public.{LONG}(id)
);
"""

SONDE = r"""
<script>
window.onerror = function (m) { window._e = m; };
window.addEventListener('load', function () {
  setTimeout(function () {
    var p = document.getElementById('panneau'), larges = [];
    document.body.classList.remove('panneau-reduit', 'intro-panneau', 'intro-ferme');
    Object.keys(parCle).forEach(function (cle) {
      detailler(cle);
      if (p.scrollWidth > p.clientWidth + 1) larges.push(cle + ' ' + p.scrollWidth + '>' + p.clientWidth);
    });
    var r = { larges: larges, err: window._e || 'none' };
    if (window.SANS_RECHERCHE) { document.title = JSON.stringify(r); return; }
    var champ = document.getElementById('cherche');
    champ.value = 'email';
    champ.dispatchEvent(new Event('change'));
    setTimeout(function () {
      r.scrollLeft = p.scrollLeft;
      r.cible = !!p.querySelector('tr.cible[data-col="email"]');
      r.err = window._e || 'none';
      document.title = JSON.stringify(r);
    }, 1500);
  }, 300);
});
</script>
"""


def mesurer(binaire, source, td, nom, sonde):
    page = Path(td) / f'{nom}.html'
    generer(source, page, '--titre', nom)
    injecter(page, sonde)
    r, titre_page = mesure(binaire, f'file://{page}', 8000)
    return r, (None if r else f'no measurement (title={titre_page!r})')


def principal():
    binaire = chrome_binaire('test_largeur_panneau')
    echecs = []
    with tempfile.TemporaryDirectory() as td:
        r, err = mesurer(binaire, RACINE / 'exemples' / 'pagila.sql', td, 'pagila', SONDE)
        if err:
            echecs.append(f'pagila: {err}')
        else:
            if r['err'] != 'none':
                echecs.append(f"pagila: JS error: {r['err']}")
            if r['larges']:
                echecs.append(f"pagila: panel wider than itself for {r['larges']}")
            if r['scrollLeft'] != 0:
                echecs.append(f"pagila: column search scrolled the panel sideways (scrollLeft {r['scrollLeft']})")
            if not r['cible']:
                echecs.append('pagila: column search did not highlight customer.email')
        source = Path(td) / 'long.sql'
        source.write_text(SQL_LONG)
        sonde = SONDE.replace('<script>', '<script>window.SANS_RECHERCHE = true;', 1)
        r, err = mesurer(binaire, source, td, 'long', sonde)
        if err:
            echecs.append(f'long names: {err}')
        else:
            if r['err'] != 'none':
                echecs.append(f"long names: JS error: {r['err']}")
            if r['larges']:
                echecs.append(f"long names: panel wider than itself for {r['larges']}")
    if echecs:
        print('test_largeur_panneau : FAIL')
        for e in echecs:
            print('  ' + e)
        return 1
    print('largeur du panneau : DEFAULT et noms longs coupés, recherche de colonne sans défilement latéral')
    return 0


if __name__ == '__main__':
    sys.exit(principal())
