#!/usr/bin/env python3
"""mcdview — interactive HTML explorer for a PostgreSQL data model.

Generates a self-contained page (no dependency) from a DDL file: overview
of tables grouped by schema, click to isolate a table with its related
tables, field detail panel (types, PK, clickable FKs, comments), search.

Usage:
    mcdview.py model.sql [-o output.html] [--titre "My project"]
                [--dbm model.dbm] [--fk-audit REGEX]

--dbm      : reuse table positions from a pgModeler model.
             Without it, mcdview computes an automatic layout.
--fk-audit : regex on FK constraint names to tag as "audit"
             (hidden by default, shown back with a checkbox).
"""
import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from pathlib import Path


def version_mcdview():
    """The single source of truth is pyproject.toml. When installed, read it
    from the package metadata; in a source checkout, from the sibling file."""
    try:
        from importlib.metadata import version, PackageNotFoundError
        try:
            return version('mcdview')
        except PackageNotFoundError:
            pass
    except Exception:
        pass
    try:
        txt = (Path(__file__).parent / 'pyproject.toml').read_text()
        m = re.search(r'^version\s*=\s*"([^"]+)"', txt, re.M)
        if m:
            return m.group(1)
    except Exception:
        pass
    return 'unknown'


def lire_texte(chemin, limite=None):
    """Read a model file as text, tolerating non-UTF-8 bytes — real-world dumps
    are not always UTF-8 (a latin-1 pg_dump is legitimate), and a hosted service
    parses files it did not write. `limite` caps the read for the dialect
    sniffers; the handle is always closed."""
    with open(chemin, errors='replace') as f:
        return f.read(limite)


PALETTE = ['#cdebc5', '#d6e6f5', '#a8d8b9', '#f5e3c8', '#e8d5f0',
           '#f0d0d0', '#d0e8e8', '#ede5c0', '#dcd6f7', '#f5d6a6']

# automatic-layout metrics (same orders of magnitude as the CSS rendering)
CHAR_W, ROW_H, HDR_H = 7.6, 20.5, 34
GAP_X, GAP_Y, ZONE_GAP = 120, 70, 300


# keywords opening a constraint line inside a CREATE TABLE body, as whole
# words: a column named checksum or unique_id is still a column. A FK
# constraint often wraps ("... FOREIGN KEY (x)\n REFERENCES t (y)"); the
# continuation line must not be read as a column named REFERENCES
RE_MOT_CONTRAINTE = re.compile(
    r'(?:CONSTRAINT|PRIMARY\s+KEY|FOREIGN\s+KEY|UNIQUE|CHECK|EXCLUDE|LIKE|REFERENCES)\b', re.I)


RE_COLONNE = re.compile(r'"?(\w+)"?\s+(.+)$')
# SQL keywords are case-insensitive: `create table`, `not null` and
# `primary key` are as common as their upper-case forms in hand-written DDL
# (?<!\s): a search starts once per run of blanks, not at each blank of it
# (a column line with a long blank run was quadratic)
RE_NOT_NULL = re.compile(r'(?<!\s)\s*\bNOT\s+NULL\b', re.I)
RE_DEFAUT = re.compile(r'(?<!\s)\s*\bDEFAULT\s+(.*)$', re.I)
# a bare NULL (nullable), MySQL's AUTO_INCREMENT and SQL Server's
# IDENTITY(1,1) follow the type; none of them is part of it
RE_COUPE = re.compile(r'(?<!\s)\s+\b(?:REFERENCES|GENERATED|COLLATE|CONSTRAINT|PRIMARY|UNIQUE|CHECK'
                      r'|NULL|AUTO_INCREMENT|AUTOINCREMENT|IDENTITY)\b', re.I)
# SQL Server writes `PRIMARY KEY CLUSTERED (id ASC)`, its names in brackets
RE_PK_TABLE = re.compile(r'(?:CONSTRAINT\s+(?:"[^"\n]+"|`[^`\n]+`|\[[^\]\n]+\]|\w+)\s+)?'
                         r'PRIMARY\s+KEY\s*(?:(?:NON)?CLUSTERED\s*)?\(([^)]+)\)', re.I)
# FKs declared inside a CREATE TABLE body (pg_dump uses ALTER TABLE instead, but
# hand-written schemas embed them): a table-level FOREIGN KEY (...) REFERENCES,
# and a column-level inline REFERENCES. Both may carry a target column list or
# lean on the target PK, and either can be self-referential.
RE_FK_TABLE = re.compile(
    r'(?:CONSTRAINT\s+"?\w+"?\s+)?FOREIGN\s+KEY\s*\(([^)]+)\)\s*'
    r'REFERENCES\s+(?:"?(\w+)"?\.)?"?(\w+)"?(?:\s*\(([^)]+)\))?', re.I)
RE_FK_INLINE = re.compile(
    r'\bREFERENCES\s+(?:"?(\w+)"?\.)?"?(\w+)"?(?:\s*\(([^)]+)\))?', re.I)
RE_UNIQUE_TABLE = re.compile(
    r'^\s*(?:CONSTRAINT\s+"?(\w+)"?\s+)?UNIQUE\b[^(]*\(([^)]+)\)', re.I)
RE_UNIQUE_MOT = re.compile(r'\bUNIQUE\b', re.I)
# an entry that opens with a table constraint keyword is not a column definition
RE_DEBUT_CONTRAINTE = re.compile(
    r'^\s*(?:CONSTRAINT\s+"?\w+"?\s+)?'
    r'(?:PRIMARY|FOREIGN|UNIQUE|CHECK|EXCLUDE|LIKE)\b', re.I)


# a line that continues the entry above it instead of opening one: the
# referential actions and deferral of a REFERENCES (`ON DELETE CASCADE`),
# and the clauses of a column spread over lines (`NOT NULL`, `DEFAULT 0`)
RE_LIGNE_SUITE = re.compile(
    r'\s*(?:ON\s+(?:DELETE|UPDATE)|MATCH\s+(?:FULL|PARTIAL|SIMPLE)|(?:NOT\s+)?DEFERRABLE'
    r'|INITIALLY\s+(?:DEFERRED|IMMEDIATE)|AND|OR|NOT\s+NULL|NULL|DEFAULT|REFERENCES|COLLATE'
    r'|CHECK|GENERATED|IDENTITY|AUTO_INCREMENT|PRIMARY\s+KEY|UNIQUE|CONSTRAINT)\b', re.I)
# an entry that is a column name alone so far: Oracle-style DDL puts the name,
# the type and NOT NULL each on its own line
RE_NOM_SEUL = re.compile(r'\s*(?:,\s*)?(?:"[^"\n]+"|`[^`\n]+`|\[[^\]\n]+\]|\w+)\s*$')
# a line that opens a table constraint: SQL Server takes one with no comma
# before it (`Activo BIT DEFAULT 1` then `CONSTRAINT PK_x PRIMARY KEY (id)`),
# so it never continues the column above. The table form carries a column
# list; the inline forms (`CONSTRAINT x PRIMARY KEY`, `CONSTRAINT x
# REFERENCES t`) have none and still continue their column. A constraint name
# alone on its line is told apart by the line after it
RE_CONTRAINTE_TABLE = re.compile(
    r'\s*(?:CONSTRAINT\s+(?:"[^"\n]+"|`[^`\n]+`|\[[^\]\n]+\]|\w+)\s+)?'
    r'(?:PRIMARY\s+KEY|UNIQUE|FOREIGN\s+KEY)\b[^(\n]*\(', re.I)
RE_CONTRAINTE_NOM = re.compile(r'\s*CONSTRAINT\s+(?:"[^"\n]+"|`[^`\n]+`|\[[^\]\n]+\]|\w+)\s*$', re.I)
# what follows the last comma of a line: a -- comment, or MySQL's # comment
RE_FIN_COMMENTAIRE = re.compile(r'(?:--|(?<!\S)#).*$')
# MySQL's plain index in a CREATE TABLE body: `KEY name (a, b(10))`, and SQL
# Server's inline one: `INDEX IX_name UNIQUE NONCLUSTERED (a, b)`. The
# parentheses hold names, which tells it from a column named key:
# `key varchar(255)` has a number there (or SQL Server's max)
RE_INDEX_CORPS = re.compile(
    r'(?:(?:FULLTEXT|SPATIAL)\s+)?(?:KEY|INDEX)\s+(?:[`"\[]?(?P<nom>\w+)[`"\]]?\s*)?'
    r'(?P<unique>UNIQUE\s+)?(?:(?:NON)?CLUSTERED\s*)?(?:USING\s+\w+\s*)?'
    r'\((?!\s*max\s*\))\s*(?P<cols>[`"\[]?[A-Za-z_](?:[^()]|\([^()]*\))*)\)', re.I)


# ClickHouse's data-skipping index: `INDEX name expr TYPE bloom_filter
# GRANULARITY 1`. Its TYPE is found by a plain search after the name (a lazy
# regex up to TYPE would backtrack on a long line without one); the index is
# kept when its expression is a column or a tuple of columns
RE_INDEX_CH = re.compile(r'INDEX\s+[`"]?(\w+)[`"]?\s+(?=\S)', re.I)
RE_TYPE_CH = re.compile(r'\sTYPE\s+\w', re.I)
RE_NOMS_CH = re.compile(r'(?:tuple\s*)?\(?\s*[`"]?\w+[`"]?(?:\s*,\s*[`"]?\w+[`"]?)*\s*\)?', re.I)


def index_clickhouse(e):
    """The index of a ClickHouse `INDEX … TYPE …` entry, {} when its
    expression is not a list of columns, None when the entry is not one."""
    mc = RE_INDEX_CH.match(e)
    mt = RE_TYPE_CH.search(e, mc.end() - 1) if mc else None
    if not mt:
        return None
    expr = e[mc.end():mt.start()].strip()
    if not RE_NOMS_CH.fullmatch(expr):
        return {}
    cols = cols_index(re.sub(r'^tuple\s*|[()]', '', expr, flags=re.I))
    return {'nom': mc.group(1), 'cols': cols, 'unique': False} if cols else {}


# a prefix length or a sort order in an index column list; (?<!\s) starts
# the blank run once, not at each blank of a long one (quadratic)
RE_ORDRE_INDEX = re.compile(r'\(\d+\)|(?<!\s)\s+(?:ASC|DESC)\b', re.I)


def cols_index(liste):
    """The column names of an index list, without prefix lengths or order."""
    return [c.strip('[]') for c in identifiants(RE_ORDRE_INDEX.sub('', liste)) if c]


def regrouper_lignes(lignes):
    """Group the lines of a multi-line CREATE TABLE body into entries: a line
    joins the entry above it while a parenthesis stays open (a CHECK or a
    PRIMARY KEY spread over lines), or when that entry has no closing comma
    and the line opens with a continuation keyword or follows a column name
    alone, or opens with a parenthesis (SQL Server puts a key's column list
    on the lines below `PRIMARY KEY CLUSTERED`). A line that opens a table
    constraint never joins. Parentheses are
    counted outside literals and comments, and only trusted when they
    balance."""
    deltas = [0] * len(lignes)
    for i, ligne in enumerate(lignes):
        if '(' in ligne or ')' in ligne:
            nette = RE_COMMENTAIRE.sub('', RE_LITTERAL.sub('', ligne))
            deltas[i] = nette.count('(') - nette.count(')')
    if sum(deltas):
        deltas = [0] * len(lignes)
    # the next non-blank line of each line, for a constraint name alone
    suivante, prochaine = [''] * len(lignes), ''
    for i in range(len(lignes) - 1, -1, -1):
        suivante[i] = prochaine
        if lignes[i].strip():
            prochaine = lignes[i]
    # each entry is a list of lines, joined at the end: appending to a string
    # would copy it per line, quadratic on a body that never closes a paren
    entrees, derniere, prof = [], -1, 0
    for ligne, delta, apres in zip(lignes, deltas, suivante):
        nette = ligne.strip()
        vide = not nette or nette.startswith('--')
        if derniere >= 0 and prof > 0:
            if not vide:
                entrees[derniere].append(ligne)
        elif (derniere >= 0 and not vide and not nette.startswith(',')
              and not RE_CONTRAINTE_TABLE.match(ligne)
              and not (RE_CONTRAINTE_NOM.match(ligne) and RE_CONTRAINTE_TABLE.match(apres))
              and (RE_LIGNE_SUITE.match(ligne) or nette.startswith('(')
                   or (len(entrees[derniere]) == 1 and RE_NOM_SEUL.match(entrees[derniere][0])))
              and not RE_FIN_COMMENTAIRE.sub('', RE_LITTERAL.sub('', entrees[derniere][-1]))
                  .rstrip().endswith(',')):
            entrees[derniere].append(ligne)
        else:
            entrees.append([ligne])
            if not vide:
                derniere = len(entrees) - 1
        prof = max(prof + delta, 0)
    return ['\n'.join(e) for e in entrees]


def identifiants(liste):
    """Split a comma list of column names and strip quoting, so PK/FK column
    names match the columns (which are stored unquoted)."""
    return [c.strip().strip('"`') for c in liste.split(',')]


def analyser_colonne(ligne):
    """One column line → dict, or None if it is not one."""
    cm = RE_COLONNE.match(ligne)
    if not cm:
        return None
    nom, reste = cm.groups()
    nn = bool(RE_NOT_NULL.search(reste))
    reste = RE_NOT_NULL.sub('', reste)
    defaut = ''
    dm = RE_DEFAUT.search(reste)
    if dm:
        defaut = dm.group(1).strip()
        reste = reste[:dm.start()]
    reste = re.sub(r'--.*$', '', reste)  # an inline comment is not part of the type
    # cut what we do not represent (inline REFERENCES, GENERATED, COLLATE...)
    reste = RE_COUPE.split(reste)[0]
    return nouvelle_colonne(nom, reste.strip().rstrip(',').strip(), nn, defaut)


def ressource(rel):
    """Locate a bundled data file (the HTML template, the logo). In a source
    checkout it sits next to this file; a pip/pipx install carries it under
    `_assets/` alongside the module (see pyproject force-include)."""
    ici = Path(__file__).parent
    for base in (ici, ici / '_assets'):
        p = base / rel
        if p.exists():
            return p
    return ici / rel  # let the caller's read() raise a clear FileNotFoundError


def nouvelle_table(schema, nom, cols=None, pk=None, comment='', colcomments=None,
                   index=None):
    """The table record every parser produces and composer_page consumes — one
    place to evolve its shape (x/y are filled in later by the layout). `index`
    holds unique/index constraints as {'nom', 'cols', 'unique'} (PostgreSQL)."""
    return {'schema': schema, 'nom': nom,
            'cols': cols if cols is not None else [],
            'pk': pk if pk is not None else [],
            'x': 0, 'y': 0, 'comment': comment,
            'colcomments': colcomments if colcomments is not None else {},
            'index': index if index is not None else []}


def nouvelle_colonne(nom, typ, nn=False, defaut=''):
    return {'nom': nom, 'type': typ, 'nn': nn, 'defaut': defaut}


def nouvelle_fk(de, col, vers, colcible, nom='', on_delete='', on_update=''):
    """The foreign-key record every parser produces (one line from `de.col` to
    `vers.colcible`); `nom` is the constraint name, used only by --fk-audit.
    on_delete/on_update carry the referential action (CASCADE, RESTRICT…) when
    the DDL declares one, empty otherwise."""
    return {'de': de, 'col': col, 'vers': vers, 'colcible': colcible,
            'nom': nom, 'audit': False, 'on_delete': on_delete, 'on_update': on_update}


RE_ON_DELETE = re.compile(r'ON\s+DELETE\s+(CASCADE|RESTRICT|NO\s+ACTION|SET\s+NULL|SET\s+DEFAULT)', re.I)
RE_ON_UPDATE = re.compile(r'ON\s+UPDATE\s+(CASCADE|RESTRICT|NO\s+ACTION|SET\s+NULL|SET\s+DEFAULT)', re.I)


def actions_ref(tail):
    """Extract ON DELETE / ON UPDATE actions from the text trailing a REFERENCES
    clause (order varies, e.g. pagila writes ON UPDATE before ON DELETE)."""
    d, u = RE_ON_DELETE.search(tail), RE_ON_UPDATE.search(tail)
    norm = lambda m: re.sub(r'\s+', ' ', m.group(1)).upper() if m else ''
    return norm(d), norm(u)


RE_LITTERAL = re.compile(r"'(?:[^']|'')*'")
RE_COMMENTAIRE = re.compile(r'--.*$')
RE_CHECK = re.compile(r'\bCHECK\s*\([^)]*\)', re.I)
RE_PK_MOT = re.compile(r'\bPRIMARY\s+KEY\b', re.I)
RE_LIGNE_COMMENTEE = re.compile(r'^[ \t]*--[^\n]*', re.M)
RE_BLANCS = re.compile(r'\s+')
RE_JETON_COMMENTAIRE = re.compile(r"'|--|/\*")


def sans_commentaires_bloc(src, tout=False):
    """Blank every /* … */ block comment, keeping its newlines (the
    multi-line pass splits bodies by line). '…' literals and -- comments are
    skipped so a /* inside them opens nothing; with tout, they are blanked
    too. Each search starts past the previous one: linear; an unclosed
    literal or comment ends the scan and leaves the rest as is."""
    morceaux, pos, n = [], 0, len(src)
    while pos < n:
        m = RE_JETON_COMMENTAIRE.search(src, pos)
        if not m:
            break
        i = m.start()
        if m.group() == "'":
            j = src.find("'", i + 1)
            while j != -1 and src.startswith("''", j):
                j = src.find("'", j + 2)
            if j == -1:
                break
            if tout:
                morceaux.append((i, j + 1))
            pos = j + 1
        elif m.group() == '--':
            j = src.find('\n', i)
            if j == -1:
                j = n
            if tout:
                morceaux.append((i, j))
            pos = j
        else:
            j = src.find('*/', i + 2)
            if j == -1:
                break
            morceaux.append((i, j + 2))
            pos = j + 2
    if not morceaux:
        return src
    sortie, debut = [], 0
    for a, b in morceaux:
        sortie.append(src[debut:a])
        sortie.append('\n' * src.count('\n', a, b))
        debut = b
    sortie.append(src[debut:])
    return ''.join(sortie)


def colonne_declare_pk(ligne):
    """True if a column line carries a column-level PRIMARY KEY constraint.
    String literals, inline comments and CHECK(...) expressions are stripped
    first, so a DEFAULT 'PRIMARY KEY', a `-- primary key` note or a
    CHECK (x <> 'PRIMARY KEY') never counts as one. Cheap substring guard
    first: the vast majority of column lines have no PRIMARY KEY at all."""
    if 'primary' not in ligne.lower():
        return False
    s = RE_LITTERAL.sub('', ligne)     # drop '...' string literals
    s = RE_COMMENTAIRE.sub('', s)      # drop an inline comment
    s = RE_CHECK.sub('', s)            # drop CHECK(...)
    return bool(RE_PK_MOT.search(s))


RE_DIESE = re.compile(r'(?<!\S)#[^\n]*')


def scinder_entree(e):
    """An entry holding several definitions on one line (`a text, b int`, a
    line of a multi-line body): split at its top-level commas, literals,
    comments and parentheses respected. Left whole when its parentheses do
    not balance, or past decouper_corps's bound."""
    if ',' not in e:
        return [e]
    if '#' in e:  # MySQL's # comment: its commas separate nothing
        e = RE_DIESE.sub('', e)
    morceaux, ok = decouper_corps(e + '\n)')
    if not ok:
        return [e]
    # a Spark/Hive type keeps its commas inside angle brackets
    # (MAP<STRING, INT>, STRUCT<a: INT, b: STRING>): rejoin while one is
    # open. The balance runs over the pieces, each read once
    sortie, ouverts = [], 0
    for m in morceaux:
        if ouverts > 0:
            sortie[-1].append(m)
        else:
            sortie.append([m])
        ouverts = max(0, ouverts + solde_chevrons(m))
    return [','.join(g) for g in sortie]


def solde_chevrons(texte):
    """`<` minus `>` outside parentheses: a CHECK (a < b) compares, it opens
    nothing."""
    if '<' not in texte and '>' not in texte:
        return 0
    prof = solde = 0
    for c in texte:
        if c == '(':
            prof += 1
        elif c == ')':
            prof -= 1
        elif prof == 0 and c == '<':
            solde += 1
        elif prof == 0 and c == '>':
            solde -= 1
    return solde


def entrees_en_table(sch, nom, entrees):
    """Build a table record from the CREATE TABLE body split into entries (one
    per column or table constraint). Same logic whether an entry came from a
    line (multi-line DDL) or a top-level comma (single-line DDL)."""
    cols, pk, index = [], [], []
    for e in (m for entree in entrees for m in scinder_entree(entree)):
        # strip a separating comma at EITHER end: leading-comma DDL style
        # (",\n  col TYPE") is common in hand-written schemas, and left the
        # comma glued to the column/constraint so it parsed as neither
        e = e.strip().strip(',').strip()
        if '\n' in e:
            # an entry split at commas can span lines ("b int\n  REFERENCES t");
            # the column regexes read one line
            e = RE_BLANCS.sub(' ', e)
        cm = RE_PK_TABLE.match(e) if 'primary' in e.lower() else None
        if cm:
            pk = cols_index(cm.group(1))
            continue
        ich = index_clickhouse(e) if e[:5].upper() == 'INDEX' else None
        if ich is not None:
            if ich:
                index.append(ich)
            continue
        mi = RE_INDEX_CORPS.match(e)
        if mi:
            if cols_index(mi.group('cols')):
                index.append({'nom': mi.group('nom') or '', 'cols': cols_index(mi.group('cols')),
                              'unique': bool(mi.group('unique'))})
            continue
        if not e or e.startswith('--') or RE_MOT_CONTRAINTE.match(e):
            continue
        col = analyser_colonne(e)
        if col:
            # a column-level PRIMARY KEY is not a separate constraint entry;
            # catch it here, but only as a real constraint (not a
            # literal/comment/CHECK that merely says "PRIMARY KEY")
            if colonne_declare_pk(e):
                pk.append(col['nom'])
            cols.append(col)
    return nouvelle_table(sch, nom, cols, pk, index=index)


def decouper_corps(s, cap=100000):
    """Split a CREATE TABLE body (the text right after the opening paren) into
    top-level entries, stopping at the matching close paren. Depth-counted and
    string-aware so a comma or paren inside numeric(10,2) or a 'literal' does
    not split. Linear scan, bounded by `cap`, no regex — safe on hostile input.
    Returns (entries, matched) where matched is True if the close paren was
    found."""
    entrees, cur, prof, en_chaine, i = [], [], 0, False, 0
    n = min(len(s), cap)
    while i < n:
        c = s[i]
        if en_chaine:
            cur.append(c)
            if c == "'":
                if i + 1 < n and s[i + 1] == "'":
                    cur.append("'")
                    i += 2
                    continue
                en_chaine = False
            i += 1
            continue
        if c == "'":
            en_chaine = True
            cur.append(c)
        elif c == '-' and s.startswith('--', i):
            # a comment runs to the end of the line; its commas and parens
            # ("-- creator, if any") must not split or close anything
            fin = s.find('\n', i, n)
            i = n if fin == -1 else fin
            continue
        elif c == '(':
            prof += 1
            cur.append(c)
        elif c == ')':
            if prof == 0:
                entrees.append(''.join(cur))
                return entrees, True
            prof -= 1
            cur.append(c)
        elif c == ',' and prof == 0:
            entrees.append(''.join(cur))
            cur = []
        else:
            cur.append(c)
        i += 1
    return entrees, False


RE_LIGNE_CLAUSE_FK = re.compile(r'\s*(?:ON|MATCH|DEFERRABLE|INITIALLY|NOT)\b', re.I)


# a column of a CREATE INDEX list: a name, then words with no parenthesis
# (an operator class, COLLATE "C", DESC, NULLS LAST). Blanks are collapsed
# first and each word has one way to match, so a failure backtracks nothing
RE_COL_INDEX_SIMPLE = re.compile(
    r'("[^"]+"|`[^`]+`|\[[^\]]+\]|[\w$#]+)(?: (?:"[^"]*"|[^\s()\'"]+))*')
RE_CREATE = re.compile(r'\bCREATE\b', re.I)
RE_LONGUEUR_PREFIXE = re.compile(r'(?<=[\w"`\]])\(\d+\)')
FINS_COL_INDEX = (' ASC', ' DESC', ' NULLS FIRST', ' NULLS LAST')


def fin_liste(src, pos):
    """Where the argument list of a statement opened at `pos` can end at the
    latest: the next `;` or CREATE, 5000 characters at most. Many unclosed
    lists are then each read up to the next statement, never overlapping."""
    borne = min(len(src), pos + 5000)
    fin = src.find(';', pos, borne)
    prochain = RE_CREATE.search(src, pos, borne if fin == -1 else fin)
    return prochain.start() if prochain else (borne if fin == -1 else fin)


def cols_create_index(src, pos):
    """The columns of a CREATE INDEX list opened just before `pos`, split at
    its top-level commas: an expression keeps its parentheses whole and is
    shown as written (`lower(email)`, which indexes no column for a foreign
    key), a plain column loses its options. None when the list does not
    close before the next statement."""
    entrees, ok = decouper_corps(src[pos:fin_liste(src, pos)])
    if not ok:
        return None
    cols = []
    for e in entrees:
        # a MySQL prefix length `title(10)` follows a name; `((1))` is an expression
        e = RE_BLANCS.sub(' ', RE_LONGUEUR_PREFIXE.sub('', e)).strip()
        m = RE_COL_INDEX_SIMPLE.fullmatch(e)
        if m:
            e = m.group(1).strip('"`[]')
        else:
            fin = True
            while fin:
                fin = next((f for f in FINS_COL_INDEX if e.upper().endswith(f)), None)
                if fin:
                    e = e[:-len(fin)]
        if e:
            cols.append(e)
    return cols


def suite_fk(src, pos):
    """The clauses after an ALTER ... REFERENCES target (ON DELETE, MATCH…),
    which pgModeler puts on the next line. They end at ';' or ',' within 200
    characters; a following line belongs to them only if it opens with one of
    those clauses, since a SQL Server script has no ';' between ALTERs. Read
    apart from the FK regex so it never consumes the next statement."""
    suite = re.split(r'[;,]', src[pos:pos + 200], maxsplit=1)[0]
    lignes = suite.split('\n')
    garde = [lignes[0]]
    for ligne in lignes[1:]:
        if not RE_LIGNE_CLAUSE_FK.match(ligne):
            break
        garde.append(ligne)
    return ' '.join(garde)


def analyser_sql(chemin, src=None):
    if src is None:
        src = lire_texte(chemin)
    # the passes below search the raw text, so a commented-out statement
    # (`-- ALTER TABLE a ADD CONSTRAINT … FOREIGN KEY …`, 45 lines in
    # Dolibarr's .key.sql files) counted as a real one. Whole comment lines
    # are blanked; a trailing `--` is left alone, it may sit inside a literal
    # A /* … */ block can hold a whole commented-out CREATE TABLE; blocks go
    # first, since a `--` line inside one may carry its closing */. When every
    # table sits in a block (Drizzle's introspection migrations ship the
    # schema commented out, "uncomment this code before executing"), the file
    # is read with its blocks: showing that schema beats showing nothing
    if '/*' in src:
        tables, fks = analyser_sql_texte(RE_LIGNE_COMMENTEE.sub('', sans_commentaires_bloc(src)))
        if tables:
            return tables, fks
    return analyser_sql_texte(RE_LIGNE_COMMENTEE.sub('', src))


# pg_dump writes CREATE UNLOGGED TABLE for a table it does not WAL-log: a
# real table. TEMP tables live for a session and stay out of the model
RE_TETE_TABLE = re.compile(r'\bCREATE\s+(?:UNLOGGED\s+)?TABLE\b', re.I)
RE_PARTITION_OF = re.compile(r'\sPARTITION\s+OF\s', re.I)


def analyser_sql_texte(src):
    """analyser_sql's passes over comment-stripped DDL text."""
    tables, fks = {}, []
    corps_par_cle = {}   # cle -> raw CREATE TABLE body, for inline/table-level FKs

    # CREATE TABLE [schema.]name ( ... ) [PARTITION BY ... / WITH ...];
    # the opening parenthesis may end the line or stand on its own. The body
    # is delimited by string search, not by a lazy `.*?` regex: on malformed
    # input (many openers, no closer) the latter backtracks catastrophically.
    for m in re.finditer(
            r'CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:"?(\w+)"?\.)?"?(\w+)"?\s*\(\n',
            src, re.I):
        if RE_PARTITION_OF.search(src, m.start(), m.end()):
            continue
        fin = src.find('\n)', m.end())
        # SQL Server closes a key's column list at the start of a line
        # (`PRIMARY KEY CLUSTERED`, `(`, `id ASC`, `)`, `);`): while the body
        # leaves a parenthesis open, that `)` is not the table's. A few steps
        # at most, and never past another CREATE TABLE, so bodies stay apart
        for _ in range(8):
            if (fin == -1 or fin - m.end() > 100000
                    or src.count('(', m.end(), fin) <= src.count(')', m.end(), fin)
                    or RE_TETE_TABLE.search(src, m.end(), fin)
                    or decouper_corps(src[m.end():fin] + '\n)')[1]):
                break
            suivant = src.find('\n)', fin + 2)
            if suivant == -1 or RE_TETE_TABLE.search(src, fin, suivant):
                break
            fin = suivant
        # the statement ends with ';' or, for the file's last one, at the end
        # (a bounded slice: copying the rest of the file per opener would be
        # quadratic on many tables with no ';')
        apres = src[fin:fin + 200]
        if fin == -1 or (';' not in apres and (fin + 200 < len(src) or apres[2:].strip())):
            continue
        corps = src[m.end():fin]
        if RE_TETE_TABLE.search(corps):  # opener with no closer: not a real body
            continue
        sch = m.group(1) or 'public'
        nom = m.group(2)
        tables[f'{sch}.{nom}'] = entrees_en_table(sch, nom, regrouper_lignes(corps.split('\n')))
        corps_par_cle[f'{sch}.{nom}'] = corps

    # single-line / compact CREATE TABLE (open paren NOT followed by a newline):
    # the fast pass above needs "(\n", so a one-line "CREATE TABLE t (a int);"
    # would otherwise only parse through sqlglot. Handle it here, bounded to the
    # opener's own line so a "CREATE TABLE a (\n" bomb (newline right after the
    # paren) yields an empty body and costs nothing.
    for m in re.finditer(
            r'CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:"?(\w+)"?\.)?"?(\w+)"?\s*\(',
            src, re.I):
        cle = f"{m.group(1) or 'public'}.{m.group(2)}"
        if cle in tables:  # already built by the multi-line pass
            continue
        # first try the opener's own line only — the common single-line table,
        # and cheap even on a "CREATE TABLE a (\n" bomb (empty body)
        fin_ligne = src.find('\n', m.end())
        corps_txt = src[m.end():fin_ligne if fin_ligne != -1 else len(src)]
        entrees, ok = decouper_corps(corps_txt)
        if not ok:
            # the body runs past the opener's line (e.g. "(id int,\n  FOREIGN KEY
            # …\n);"). Look for a plausible statement close ");" within a bounded
            # window — a C-level find with no copy, so many unterminated openers
            # stay cheap — then depth-split only that slice
            borne = min(len(src), m.end() + 20000)
            j = src.find(');', m.end(), borne)
            if j != -1:
                corps_txt = src[m.end():j + 1]
                entrees, ok = decouper_corps(corps_txt)
        if not ok and fin_ligne != -1 and not src[m.end():fin_ligne].strip():
            # "( " then a newline (Dolibarr), closed by ") ENGINE=…;" with no
            # ");" in reach: one entry per line, as in the multi-line pass
            j = src.find('\n)', m.end(), borne)
            if j != -1 and ';' in src[j:j + 200] and not RE_TETE_TABLE.search(src, m.end(), j):
                corps_txt = src[m.end():j]
                entrees, ok = regrouper_lignes(corps_txt.split('\n')), True
        if ok and entrees:
            tables[cle] = entrees_en_table(m.group(1) or 'public', m.group(2), entrees)
            corps_par_cle[cle] = corps_txt

    # partitions: constraints carried by a partition are folded back into
    # the parent, and the partitions themselves do not appear in the model
    parent = {}
    for m in re.finditer(
            r'CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?:(\w+)\.)?(\w+)\s+PARTITION\s+OF\s+(?:(\w+)\.)?(\w+)', src, re.I):
        enfant = f"{m.group(1) or 'public'}.{m.group(2)}"
        parent[enfant] = f"{m.group(3) or 'public'}.{m.group(4)}"
    for m in re.finditer(
            r'ALTER\s+TABLE\s+(?:ONLY\s+)?(?:(\w+)\.)?(\w+)\s+ATTACH\s+PARTITION\s+'
            r'(?:(\w+)\.)?(\w+)', src, re.I):
        enfant = f"{m.group(3) or 'public'}.{m.group(4)}"
        parent[enfant] = f"{m.group(1) or 'public'}.{m.group(2)}"
    for enfant in parent:
        tables.pop(enfant, None)

    def resoudre(cle):
        while cle in parent:
            cle = parent[cle]
        return cle

    # primary keys declared afterwards (pg_dump -s style), named or not
    # (Oracle exports write `alter table T add primary key (ID)`)
    for m in re.finditer(
            r'ALTER\s+TABLE\s+(?:ONLY\s+)?(?:"?(\w+)"?\.)?"?(\w+)"?\s+ADD\s+(?:CONSTRAINT\s+"?\w+"?\s+)?'
            r'PRIMARY\s+KEY\s*(?:(?:NON)?CLUSTERED\s*)?\(([^)]+)\)', src, re.I):
        cle = resoudre(f"{m.group(1) or 'public'}.{m.group(2)}")
        if cle in tables and not tables[cle]['pk']:
            tables[cle]['pk'] = cols_index(m.group(3))

    # columns added afterwards: ALTER TABLE t ADD [COLUMN] name type;
    for m in re.finditer(
            r'ALTER\s+TABLE\s+(?:ONLY\s+)?(?:"?(\w+)"?\.)?"?(\w+)"?\s+ADD\s+(?:COLUMN\s+)?'
            r'(?!CONSTRAINT\b|PRIMARY\b|FOREIGN\b|UNIQUE\b|CHECK\b|INDEX\b|KEY\b|\()'
            r'["\[`]?(\w+)["\]`]?\s+([^;,\n]+)', src, re.I):
        cle = resoudre(f"{m.group(1) or 'public'}.{m.group(2)}")
        col = analyser_colonne(f"{m.group(3)} {m.group(4).strip()}")
        if cle in tables and col and col['nom'] not in {c['nom'] for c in tables[cle]['cols']}:
            tables[cle]['cols'].append(col)

    # indexes and unique constraints (pg_dump emits CREATE [UNIQUE] INDEX; an
    # Oracle index name may hold $ and #: DOMAINS$NAME;
    # ALTER TABLE ADD CONSTRAINT ... UNIQUE covers unique keys)
    for m in re.finditer(
            r'CREATE\s+(UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?'
            r'"?([\w$#]+)"?\s+ON\s+(?:ONLY\s+)?(?:"?(\w+)"?\.)?"?(\w+)"?[^(;]*\(', src, re.I):
        cle = resoudre(f"{m.group(3) or 'public'}.{m.group(4)}")
        cols = cols_create_index(src, m.end()) if cle in tables else None
        if cols is None and cle in tables:
            # an unbalanced list: its text up to the first `)`, as before
            j = src.find(')', m.end(), m.end() + 5000)
            cols = cols_index(src[m.end():j]) if j != -1 else None
        if cols:
            tables[cle]['index'].append({'nom': m.group(2), 'cols': cols, 'unique': bool(m.group(1))})
    for m in re.finditer(
            r'ALTER\s+TABLE\s+(?:ONLY\s+)?(?:"?(\w+)"?\.)?"?(\w+)"?\s+ADD\s+CONSTRAINT\s+'
            r'"?(\w+)"?\s+UNIQUE\s*\(([^)]+)\)', src, re.I):
        cle = resoudre(f"{m.group(1) or 'public'}.{m.group(2)}")
        if cle in tables:
            tables[cle]['index'].append(
                {'nom': m.group(3), 'cols': cols_index(m.group(4)), 'unique': True})

    for m in re.finditer(r"COMMENT\s+ON\s+TABLE\s+(?:\"?(\w+)\"?\.)?\"?(\w+)\"?\s+IS\s+E?'((?:[^']|'')*)'", src, re.I):
        cle = f"{m.group(1) or 'public'}.{m.group(2)}"
        if cle in tables:
            tables[cle]['comment'] = m.group(3).replace("''", "'")
    for m in re.finditer(r"COMMENT\s+ON\s+COLUMN\s+(?:\"?(\w+)\"?\.)?\"?(\w+)\"?\.\"?(\w+)\"?\s+IS\s+E?'((?:[^']|'')*)'", src, re.I):
        cle = f"{m.group(1) or 'public'}.{m.group(2)}"
        if cle in tables:
            tables[cle]['colcomments'][m.group(3)] = m.group(4).replace("''", "'")

    # FKs, including composite ones, targets without columns (= target PK)
    # and declarations carried by partitions (folded back, then deduplicated)
    vues = set()
    for m in re.finditer(
            r'ALTER\s+TABLE\s+(?:ONLY\s+)?(?:"?(\w+)"?\.)?"?(\w+)"?\s+ADD\s+(?:CONSTRAINT\s+"?(\w+)"?\s+)?'
            r'FOREIGN\s+KEY\s*\(([^)]+)\)\s*REFERENCES\s+(?:"?(\w+)"?\.)?"?(\w+)"?(?:\s*\(([^)]+)\))?',
            src, re.I):
        ssch, stab, cname, scols, dsch, dtab, dcols = m.groups()
        suite = suite_fk(src, m.end())
        de = resoudre(f"{ssch or 'public'}.{stab}")
        vers = resoudre(f"{dsch or 'public'}.{dtab}")
        if de not in tables or vers not in tables:
            continue
        sources = identifiants(scols)
        cibles = (identifiants(dcols) if dcols
                  else tables[vers]['pk'])
        od, ou = actions_ref(suite or '')
        for i, scol in enumerate(sources):
            dcol = cibles[i] if i < len(cibles) else ''
            if (de, scol, vers, dcol) in vues:
                continue
            vues.add((de, scol, vers, dcol))
            fks.append(nouvelle_fk(de, scol, vers, dcol, cname or '', od, ou))

    # FKs embedded in the CREATE TABLE body (hand-written schemas): a column-level
    # inline `col type REFERENCES tgt(id)` and a table-level `FOREIGN KEY (...)
    # REFERENCES tgt(...)`, mono or composite, possibly self-referential. Scanned
    # on the stored bodies once every table exists (so a column-less REFERENCES
    # can fall back to the target PK), deduplicated against the ALTER pass above.
    def ajouter_fk(de, scol, vers, dcol, nom, od='', ou=''):
        if (de, scol, vers, dcol) in vues:
            return
        vues.add((de, scol, vers, dcol))
        fks.append(nouvelle_fk(de, scol, vers, dcol, nom, od, ou))

    def ajouter_unique(de, nom, cols):
        if cols and not any(ix['cols'] == cols and ix['unique'] for ix in tables[de]['index']):
            tables[de]['index'].append({'nom': nom, 'cols': cols, 'unique': True})

    for cle, corps in corps_par_cle.items():
        de = resoudre(cle)
        if de not in tables:
            continue
        # this pass only ever yields FKs from a REFERENCES token (RE_FK_TABLE /
        # RE_FK_INLINE both require it) and indexes from a UNIQUE one. A body
        # with neither — every table in a pg_dump, where constraints live in
        # ALTER TABLE — produces nothing, so skip the per-character body scan
        # entirely (it was ~35 % of the parse time)
        haut = corps.upper()
        if 'REFERENCES' not in haut and 'UNIQUE' not in haut:
            continue
        # terminate the body so decouper_corps emits the final entry too (it only
        # flushes the buffer at a depth-0 ')' or comma; a multi-line body has
        # neither after its last column, and a single-line one stops at its real
        # close paren before this added one)
        entrees, _ = decouper_corps(corps + '\n)')
        for e in entrees:
            e = RE_BLANCS.sub(' ', RE_COMMENTAIRE.sub('', RE_LITTERAL.sub('', e))).strip()
            # UNIQUE in the body is an index too: table-level `[CONSTRAINT n]
            # UNIQUE (a, b)` or column-level `col type UNIQUE` (pg_dump writes
            # them as ALTER TABLE ... ADD CONSTRAINT, read above)
            if RE_INDEX_CORPS.match(e):
                continue  # an inline index, read with the columns, not a column's UNIQUE
            mu = RE_UNIQUE_TABLE.match(e)
            if mu:
                ajouter_unique(de, mu.group(1) or '', identifiants(mu.group(2)))
                continue
            cm = RE_COLONNE.match(e)
            if cm and not RE_DEBUT_CONTRAINTE.match(e) and RE_UNIQUE_MOT.search(cm.group(2)):
                ajouter_unique(de, '', [cm.group(1)])
            mt = RE_FK_TABLE.match(e)
            if mt:
                scols, dsch, dtab, dcols = mt.groups()
                sources = identifiants(scols)
            elif RE_DEBUT_CONTRAINTE.match(e):
                continue  # a non-FK table constraint (PK/UNIQUE/CHECK…)
            else:
                cm = RE_COLONNE.match(e)
                mi = RE_FK_INLINE.search(e) if cm else None
                if not mi:
                    continue
                dsch, dtab, dcols = mi.groups()
                sources = [cm.group(1).strip('"`')]
            vers = resoudre(f"{dsch or 'public'}.{dtab}")
            if vers not in tables:
                continue
            cibles = identifiants(dcols) if dcols else tables[vers]['pk']
            od, ou = actions_ref(e)
            for i, scol in enumerate(sources):
                ajouter_fk(de, scol, vers, cibles[i] if i < len(cibles) else '', '', od, ou)
    return tables, fks


# non-PostgreSQL dialects go through sqlglot (optional dependency). PostgreSQL
# keeps the built-in regex parser, so the generator stays dependency-free by
# default; sqlglot only widens support when it is installed.
DIALECTES = ['auto', 'postgres', 'mysql', 'mariadb', 'sqlite', 'tsql',
             'oracle', 'duckdb', 'snowflake', 'bigquery', 'redshift',
             'clickhouse', 'trino', 'spark', 'hive']


def flairer_dialecte(chemin, src=None):
    if src is None:
        src = lire_texte(chemin, 300000)
    if 'AUTOINCREMENT' in src:
        return 'sqlite'
    # `[name] type` points at SQL Server only when such bracket identifiers
    # outnumber backquoted ones: a MySQL dump can carry a stray one inside a
    # COMMENT string (glpi: one `CFG_GLPI[language] array` against ~10 000
    # backquoted names). A wrong first guess costs a whole wasted parse.
    crochets = len(re.findall(r'\[\w+\]\s+\w', src))
    if crochets and crochets > src.count('`') // 2:
        return 'tsql'
    return 'mysql'  # backticks or anything else: MySQL is the sensible default


# auto tries these sqlglot dialects (after the sniffed guess) and keeps the
# one that yields the most tables — one file is often only valid in one of them
DIALECTES_ESSAI = ['mysql', 'sqlite', 'postgres', 'tsql', 'oracle', 'clickhouse', 'duckdb']
# How many tables a DDL text declares, for auto's early stop: deliberately
# generous (any words between CREATE and TABLE — UNLOGGED, TEMPORARY, OR
# REPLACE…; commented-out statements count too). Overcounting only costs the
# early stop; undercounting would stop on a dialect that misses tables.
RE_CREATE_TABLE = re.compile(r'\bCREATE\b[^;(]{0,80}?\bTABLE\b', re.I)
# up to this size, auto can afford a full sqlglot parse per candidate dialect;
# above it, a full parse per dialect reached ~27 s on the corpus tail
SEUIL_ECHANTILLON = 25000


# MySQL table options a PostgreSQL file never carries
RE_MARQUE_MYSQL = re.compile(r'\bAUTO_INCREMENT\b|\)\s*ENGINE\s*=', re.I)


# The label of a file the native parser reads although it is another dialect
# (it stays tolerant of foreign syntax). Evidence comes first from parsed
# column types, which no comment, string or data row can fake, then from
# statements PostgreSQL never accepts. A type the file declares itself
# (CREATE TYPE / DOMAIN) is not evidence. bit and money are PostgreSQL types.
TYPES_ETRANGERS = [
    ('oracle', re.compile(r'(?:n?varchar2|number|n?clob|long\s+raw|raw|binary_float|binary_double)\b')),
    ('tsql', re.compile(r'(?:nvarchar|nchar|ntext|datetime2|datetimeoffset|smalldatetime'
                        r'|uniqueidentifier)\b|n?varchar\s*\(\s*max\s*\)')),
    ('mysql', re.compile(r'(?:mediumint|tinytext|mediumtext|longtext|tinyblob|mediumblob'
                         r'|longblob|year)\b|(?:enum|set)\s*\(|.*\bunsigned\b')),
]
# written by several dialects: they decide only when nothing more specific shows
RE_TYPES_PARTAGES = re.compile(r'(?:tinyint|datetime|binary|varbinary)\b')
# SQLite functions PostgreSQL does not have, seen in a parsed DEFAULT
RE_DEFAUT_SQLITE = re.compile(r"\b(?:datetime|strftime|julianday|unixepoch|randomblob|json_extract)\s*\(", re.I)
# Statements PostgreSQL never accepts, scored 3 each. Line-anchored ones use
# [ \t]: \s would cross newlines and go quadratic on a run of blank lines.
# PostgreSQL's identity column is `AS IDENTITY (START WITH …)`, never (1,1)
INSTRUCTIONS_ETRANGERES = [
    ('tsql', re.compile(r"^[ \t]*GO[ \t]*$|^[ \t]*USE[ \t]+\[|^[ \t]*PRINT\b"
                        r"|(?<![Aa][Ss] )\bIDENTITY[ \t]*\([ \t]*\d+[ \t]*,[ \t]*\d+[ \t]*\)", re.I | re.M)),
    ('oracle', re.compile(r'^[ \t]*/[ \t]*$', re.M)),
    ('sqlite', re.compile(r'\bWITHOUT[ \t]+ROWID\b'
                          r'|\bINSERT[ \t]+OR[ \t]+(?:REPLACE|IGNORE|ABORT|ROLLBACK|FAIL)\b', re.I)),
    ('mysql', re.compile(r'\bAUTO_INCREMENT\b|^[ \t]*USE[ \t]+\w+[ \t]*;', re.I | re.M)),
]
# PRAGMA is SQLite's, or one of these Oracle PL/SQL compiler directives
RE_PRAGMA = re.compile(r'^[ \t]*PRAGMA[ \t]+(\w+)', re.I | re.M)
PRAGMAS_ORACLE = {'autonomous_transaction', 'exception_init', 'serially_reusable',
                  'restrict_references', 'inline', 'udf'}
# table ENGINE: ClickHouse's MergeTree family, Log and Memory, else MySQL's
RE_ENGINE = re.compile(r'\)\s*ENGINE[ \t]*=[ \t]*(\w*)', re.I)
RE_TYPE_DECLARE = re.compile(r'\bCREATE\s+(?:TYPE|DOMAIN)\s+(?:[\w"]+\.)?"?(\w+)', re.I)


def dialecte_marque(tables, apercu):
    """The dialect a natively parsed file is written in: 'postgresql' unless
    its column types or statements belong to another dialect."""
    declares = {m.group(1).lower() for m in RE_TYPE_DECLARE.finditer(apercu)}
    score = dict.fromkeys(('oracle', 'tsql', 'mysql', 'sqlite', 'clickhouse'), 0)
    partages = 0
    for t in tables.values():
        for c in t['cols']:
            ty = c['type'].strip().strip('"').lower()
            if not ty or ty.split('(')[0].split('.')[-1].strip() in declares:
                continue
            for d, motif in TYPES_ETRANGERS:
                if motif.match(ty):
                    score[d] += 1
                    break
            else:
                if RE_TYPES_PARTAGES.match(ty):
                    partages += 1
            if RE_DEFAUT_SQLITE.search(c['defaut'] or ''):
                score['sqlite'] += 1
    texte = sans_commentaires_bloc(apercu, tout=True)
    for d, motif in INSTRUCTIONS_ETRANGERES:
        score[d] += 3 * sum(1 for _ in motif.finditer(texte))
    for m in RE_PRAGMA.finditer(texte):
        score['oracle' if m.group(1).lower() in PRAGMAS_ORACLE else 'sqlite'] += 3
    for m in RE_ENGINE.finditer(texte):
        moteur = m.group(1).lower()
        score['clickhouse' if moteur.endswith('mergetree') or moteur in ('log', 'memory') else 'mysql'] += 3
    meilleur = max(score, key=score.get)  # ties: the order above
    if score[meilleur]:
        return meilleur
    return 'mysql' if partages else 'postgresql'


def ressemble_postgres(chemin, src=None):
    """False when the DDL is clearly another dialect the regex parser would
    mangle: backticks (never valid PostgreSQL), AUTOINCREMENT (SQLite) or
    bracket-quoted identifiers like `[column] type` (SQL Server). `src` may be
    a pre-read prefix, to avoid re-reading the file on the auto path."""
    if src is None:
        src = lire_texte(chemin, 300000)
    return ('`' not in src and 'AUTOINCREMENT' not in src.upper()
            and not re.search(r'\[\w+\]\s+\w', src))


def normaliser_casse(tables, fks):
    """Map PK/FK column names onto the actual column name when they differ only
    by case (unquoted SQL identifiers are case-insensitive), so the 🔑/🔗 icons
    match. A name with no case-insensitive match is left as is (a real phantom)."""
    for t in tables.values():
        reel = {c['nom'].lower(): c['nom'] for c in t['cols']}
        t['pk'] = [reel.get(p.lower(), p) for p in t['pk']]
    for f in fks:
        src = tables.get(f['de'])
        if src:
            f['col'] = {c['nom'].lower(): c['nom'] for c in src['cols']}.get(
                f['col'].lower(), f['col'])
        dst = tables.get(f['vers'])
        if dst and f['colcible']:
            f['colcible'] = {c['nom'].lower(): c['nom'] for c in dst['cols']}.get(
                f['colcible'].lower(), f['colcible'])
    return tables, fks


def analyser(chemin, dialecte='auto'):
    """Parse a DDL file. Returns (tables, fks, effective_dialect)."""
    if dialecte in ('postgres', 'postgresql'):
        tables, fks = analyser_sql(chemin)
        return (*normaliser_casse(tables, fks), 'postgresql')
    if dialecte == 'auto':
        # read the file once and thread it through: the dialect sniffers see a
        # bounded prefix, the parsers the full text (avoids 2-3 re-reads here)
        src = lire_texte(chemin)
        apercu = src[:300000]
        # PostgreSQL regex parser first, but only trust it when the file isn't
        # obviously another dialect it would mis-parse (MySQL backtick PKs...)
        pg = None
        marque_mysql = False
        if ressemble_postgres(chemin, apercu):
            tables, fks = analyser_sql(chemin, src)
            if tables:
                pg = (*normaliser_casse(tables, fks), 'postgresql')
                # MySQL without backticks also reaches here. With a MySQL
                # marker, sqlglot is tried too and wins with more tables, or
                # on a tie when it reads the file as MySQL with no fewer FKs:
                # the regex parser takes MySQL's KEY lines for columns. Not on
                # a tie for other dialects: ClickHouse's ENGINE = also
                # matches, and sqlite would rewrite its types (String ->
                # text). A head pg_dump never writes (`create table`, `Create
                # Table`) marks hand-written DDL, often another dialect:
                # sqlglot wins when it reads more tables, never on a tie,
                # since it rewrites the declared types (NUMBER -> decimal,
                # timestamptz -> timestamp)
                pg = (pg[0], pg[1], dialecte_marque(pg[0], apercu))
                marque_mysql = bool(RE_MARQUE_MYSQL.search(apercu))
                if not marque_mysql and not tete_hors_natif(apercu):
                    return pg
        autre = analyser_autres(chemin, src, apercu)
        if pg is None:
            return autre
        # only tables with columns count: sqlglot also reports a CREATE
        # TEMPORARY TABLE ... AS SELECT, empty
        na, np_ = tables_pleines(autre[0]), tables_pleines(pg[0])
        if na > np_ or (marque_mysql and na == np_ and autre[2] in ('mysql', 'mariadb')
                        and len(autre[1]) >= len(pg[1])):
            return autre
        return pg
    tables, fks = analyser_sqlglot(chemin, dialecte)
    return (*normaliser_casse(tables, fks), dialecte)


def tete_hors_natif(src):
    """True if a CREATE TABLE head is not written `CREATE TABLE` as pg_dump
    writes it (lower or mixed case): hand-written DDL, maybe another dialect."""
    return any(not m.group().isupper() for m in RE_TETE_TABLE.finditer(src))


def tables_pleines(tables):
    return sum(1 for t in tables.values() if t['cols'])


def analyser_autres(chemin, src, apercu):
    """The sqlglot side of analyser(..., 'auto'): returns (tables, fks, dialect)."""
    # try the sqlglot dialects, keeping the first one with the most
    # tables; a dialect that finds every table the text declares cannot be
    # beaten, so the trial stops there.
    candidats = list(dict.fromkeys([flairer_dialecte(chemin, apercu)] + DIALECTES_ESSAI))
    attendu = len(RE_CREATE_TABLE.findall(src))

    def essayer(d, texte):
        # defense in depth: an unforeseen sqlglot AST shape must not crash
        # the whole tool — fall back to no tables for that dialect
        try:
            return analyser_sqlglot(chemin, d, False, texte)
        except Exception:
            return {}, []

    if len(src) <= SEUIL_ECHANTILLON:
        # small file: whole-file parse per dialect, exact
        meilleur = ({}, [], candidats[0])
        for d in candidats:
            t, f = essayer(d, src)
            if len(t) > len(meilleur[0]):
                meilleur = (t, f, d)
            if attendu and len(t) >= attendu:
                break
        return (*normaliser_casse(meilleur[0], meilleur[1]), meilleur[2])
    # big file: parse the sniffed dialect in full; if it misses declared
    # tables, rank the dialects on a prefix cut at a statement end, and parse
    # the winner in full too, keeping the better of the two. (The prefix
    # alone used to decide: cut mid-statement, it chose the wrong dialect on
    # 99 of 775 big corpus files, losing tables or rewriting column types.)
    t, f = essayer(candidats[0], src)
    if attendu and len(t) >= attendu:
        return (*normaliser_casse(t, f), candidats[0])
    ech = src[:SEUIL_ECHANTILLON]
    fin = ech.rfind(';')
    ech = ech[:fin + 1] if fin > 0 else ech
    gagnant = max(candidats, key=lambda d: len(essayer(d, ech)[0]))  # ties: earliest
    if gagnant != candidats[0]:
        t2, f2 = essayer(gagnant, src)
        if len(t2) > len(t):
            return (*normaliser_casse(t2, f2), gagnant)
    return (*normaliser_casse(t, f), candidats[0])


RE_ALTER_TETE = re.compile(
    r'ALTER\s+TABLE\s+(?:ONLY\s+)?(?:[`"\[]?(\w+)[`"\]]?\.)?[`"\[]?(\w+)[`"\]]?\s+ADD\b', re.I)
RE_ALTER_CLE = re.compile(
    r'\bADD\s+(?:CONSTRAINT\s+[`"\[]?\w+[`"\]]?\s+)?'
    r'(PRIMARY\s+KEY|UNIQUE(?:\s+(?:KEY|INDEX))?|KEY|INDEX)\s*'
    r'(?:[`"\[]?(\w+)[`"\]]?\s*)?(?:USING\s+\w+\s*)?\(((?:[^()]|\([^()]*\))*)\)', re.I)


def ajouter_cles_alter(src, tables):
    """Primary keys and indexes added by ALTER TABLE, as phpMyAdmin exports them:
    `ALTER TABLE t ADD PRIMARY KEY (id), ADD KEY k (a), ADD UNIQUE KEY u (b);`.
    sqlglot cannot parse several ADD KEY in one statement (it keeps a raw
    Command), so these are read here. A PK only fills a table that has none;
    an index already present is not added twice."""
    # a statement ends at the next ';' or, when that is missing, at the next
    # ALTER: bounding it (and caching the ';' position) keeps many unterminated
    # ALTERs linear instead of each one rescanning the rest of the file
    tetes = list(RE_ALTER_TETE.finditer(src))
    fin = -1
    for n, m in enumerate(tetes):
        cle = f"{m.group(1) or 'public'}.{m.group(2)}"
        if cle not in tables:
            continue
        if fin < m.end():
            fin = src.find(';', m.end())
            if fin < 0:
                fin = len(src)
        borne = min(fin, tetes[n + 1].start() if n + 1 < len(tetes) else len(src))
        t = tables[cle]
        for c in RE_ALTER_CLE.finditer(src, m.end() - 3, borne):
            genre = c.group(1).upper()
            cols = [x for x in identifiants(RE_ORDRE_INDEX.sub('', c.group(3)))
                    if x]
            if not cols:
                continue
            if genre.startswith('PRIMARY'):
                if not t['pk']:
                    t['pk'] = cols
                continue
            unique = genre.startswith('UNIQUE')
            if not any(ix['cols'] == cols and ix['unique'] == unique for ix in t['index']):
                t['index'].append({'nom': c.group(2) or '', 'cols': cols, 'unique': unique})


# sqlglot's MySQL dialect reads POINT, POLYGON… as function names and the
# SRID column attribute not at all: the whole CREATE TABLE then falls back to
# a raw Command and the table is silently lost (Dolibarr's llx_socpeople).
# Before parsing, a spatial column type becomes GEOMETRY(MCDVIEW_<type>),
# which sqlglot keeps intact, and is restored on the column; SRID is dropped.
# The type must follow a column name (line start, `(`, `,`, ADD, COLUMN or
# MODIFY before it) and not open a call, so a POINT(1, 2) default stays.
RE_TYPE_SPATIAL = re.compile(
    r'((?:^|[(,]|\bADD|\bCOLUMN|\bMODIFY)[ \t]*(?:`[^`\n]*`|"[^"\n]*"|\w+)\s+)'
    r'(POINT|LINESTRING|POLYGON|MULTIPOINT|MULTILINESTRING|MULTIPOLYGON'
    r'|GEOMETRYCOLLECTION|GEOMCOLLECTION)\b(?!\s*\()', re.I | re.M)
RE_SRID = re.compile(r'\bSRID\s+\d+\b', re.I)
RE_MARQUE_SPATIALE = re.compile(r'geometry\(mcdview_(\w+)\)', re.I)


def types_spatiaux_mysql(src):
    # substring tests first: the regex tries every line start and paren,
    # and nearly no file has a spatial column
    bas = src.lower()
    if any(mot in bas for mot in ('point', 'linestring', 'polygon', 'collection')):
        src = RE_TYPE_SPATIAL.sub(
            lambda m: f'{m.group(1)}GEOMETRY(MCDVIEW_{m.group(2).upper()})', src)
    if 'srid' in bas:
        src = RE_SRID.sub('', src)
    return src


# SQLite's generator in sqlglot renders a type by its affinity (VARCHAR(255)
# -> TEXT(255), DECIMAL(10,2) -> REAL(10, 2), BOOLEAN -> INTEGER), and its
# neutral rendering normalizes too (INT8 -> TINYINT). SQLite keeps the
# declared type, so it is read back from the source, right after the column
# name, following SQLite's type-name grammar: words, then at most two numbers
# in parentheses. Words are separated by blanks so a word splits one way only
MOTS_CONTRAINTE_SQLITE = (r'(?:CONSTRAINT|PRIMARY|NOT|NULL|UNIQUE|CHECK|DEFAULT|COLLATE'
                          r'|REFERENCES|GENERATED|AS|AUTOINCREMENT|ON)\b')
RE_MOT_TYPE = r'(?!' + MOTS_CONTRAINTE_SQLITE + r')[A-Za-z_]\w*'
RE_TYPE_ECRIT = re.compile(
    r'["`\]]?\s+(' + RE_MOT_TYPE + r'(?:[ \t]+' + RE_MOT_TYPE + r')*'
    r'(?:[ \t]*\([ \t]*[-+]?\d+(?:\.\d+)?[ \t]*(?:,[ \t]*[-+]?\d+(?:\.\d+)?[ \t]*)?\))?)', re.I)
# what may follow a complete type: the end of the column, a comment or a
# constraint. Anything else (ClickHouse's Nullable(String), SQL Server's
# nvarchar(max), a schema-qualified public.name, PostgreSQL's
# TIMESTAMP(6) WITH TIME ZONE in a file read as SQLite) means the grammar
# above did not take the whole type: sqlglot's rendering is kept then
RE_APRES_TYPE = re.compile(r'\s*(?:$|[,);]|--|/\*|' + MOTS_CONTRAINTE_SQLITE + ')', re.I)


def type_ecrit(src, ident):
    """The type as declared after the column identifier `ident` (a sqlglot
    Identifier carrying its source offsets), lowercased; '' when the offsets
    do not point at that name in `src` or no type follows it."""
    debut, fin = ident.meta.get('start'), ident.meta.get('end')
    if debut is None or fin is None or src[debut:fin + 1].strip('"`[]').lower() != ident.name.lower():
        return ''
    m = RE_TYPE_ECRIT.match(src, fin + 1)
    if not m or not RE_APRES_TYPE.match(src, m.end()):
        return ''
    return re.sub(r'\s*\(', '(', re.sub(r'\s+', ' ', m.group(1))).lower()


# SQLite's conflict clause (`UNIQUE ON CONFLICT ABORT`, also after NOT NULL
# and PRIMARY KEY) makes sqlglot drop the whole CREATE TABLE to a raw Command.
# It says nothing the diagram shows: blanked, same length, before parsing. An
# upsert's `ON CONFLICT (col) DO …` or `ON CONFLICT DO …` names no action here
RE_CONFLIT_SQLITE = re.compile(r'\bON\s+CONFLICT\s+(?:ROLLBACK|ABORT|FAIL|IGNORE|REPLACE)\b', re.I)


def sans_conflit_sqlite(src):
    return RE_CONFLIT_SQLITE.sub(lambda m: ' ' * len(m.group()), src)


# SQLite's documentation lists type names of several words that sqlglot
# cannot parse (the whole CREATE TABLE falls back to a raw Command). Joined
# by underscores they parse as a user-defined type; the length is kept, so
# source offsets still hold and type_ecrit reads the type back as written
RE_TYPE_MOTS_SQLITE = re.compile(
    r'((?:^|[(,])[ \t]*(?:`[^`\n]*`|"[^"\n]*"|\[[^\]\n]*\]|\w+)\s+)'
    r'(UNSIGNED\s+BIG\s+INT|VARYING\s+CHARACTER|NATIVE\s+CHARACTER)\b', re.I | re.M)


def types_mots_sqlite(src):
    # substring test first: the regex tries every line start and paren
    bas = src.lower()
    if not any(mot in bas for mot in ('unsigned', 'varying', 'native')):
        return src
    return RE_TYPE_MOTS_SQLITE.sub(lambda m: m.group(1) + re.sub(r'\s', '_', m.group(2)), src)


RE_TABLE_FTS = re.compile(
    r'CREATE\s+VIRTUAL\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:["`\[]?(\w+)["`\]]?\.)?'
    r'["`\[]?(\w+)["`\]]?\s+USING\s+fts[345]\s*\(', re.I)
RE_COL_FTS = re.compile(r'\s*("[^"]+"|`[^`]+`|\[[^\]]+\]|\w+)')


def colonnes_fts(src, tables):
    """The columns of a SQLite full-text table (`CREATE VIRTUAL TABLE t USING
    fts5(title, body UNINDEXED, content='docs', tokenize='porter')`), which
    sqlglot cannot parse, so it leaves the table empty or drops it: each
    argument that sets no option is a column, untyped. A list that does not
    close before the next statement adds nothing."""
    for m in RE_TABLE_FTS.finditer(src):
        sch, nom = m.group(1) or 'public', m.group(2)
        t = tables.get(f'{sch}.{nom}') or nouvelle_table(sch, nom)
        if t['cols']:
            continue
        entrees, ok = decouper_corps(src[m.end():fin_liste(src, m.end())])
        if not ok:
            continue
        for e in entrees:
            mc = RE_COL_FTS.match(e)
            if mc and '=' not in e:
                t['cols'].append(nouvelle_colonne(mc.group(1).strip('"`[]'), ''))
        if t['cols']:
            tables[f'{sch}.{nom}'] = t


def analyser_sqlglot(chemin, dialecte, strict=True, src=None):
    # sqlglot has no MariaDB dialect: its DDL is MySQL's
    if dialecte == 'mariadb':
        dialecte = 'mysql'
    try:
        import logging
        import sqlglot
        from sqlglot import expressions as exp
        from sqlglot.errors import ErrorLevel
        # quiet the per-statement "unsupported syntax, falling back" warnings
        logging.getLogger('sqlglot').setLevel(logging.ERROR)
    except ImportError:
        if not strict:
            return {}, []
        sys.exit(f'reading {dialecte} DDL needs sqlglot (pip install sqlglot)')
    if src is None:
        src = lire_texte(chemin)
    # `texte` is what sqlglot parses; `src` is what declared types are read
    # from, so a rewrite of `texte` keeps every offset
    texte = src
    if dialecte == 'mysql':
        src = texte = types_spatiaux_mysql(src)
    elif dialecte == 'sqlite':
        texte = sans_conflit_sqlite(types_mots_sqlite(src))
    try:
        # IGNORE: a single unparseable statement must not abort the whole model
        arbre = sqlglot.parse(texte, read=dialecte, error_level=ErrorLevel.IGNORE)
    except Exception as e:
        if not strict:
            return {}, []
        sys.exit(f'sqlglot could not parse the DDL as {dialecte}: {e}')
    arbre = [s for s in arbre if s is not None]

    tables, fks = {}, []
    vues = set()

    def cle(tbl):
        return f"{tbl.db or 'public'}.{tbl.name}"

    def nom_unique(u):
        """The name of a UNIQUE constraint in sqlglot's tree: `CONSTRAINT n UNIQUE
        (a)` names the enclosing Constraint; MySQL's `UNIQUE KEY n (a)` names the
        column Schema it holds (sqlglot >= 30.2x also parses phpMyAdmin's
        multi-ADD ALTER that way, where older versions kept a raw Command)."""
        cont = u.find_ancestor(exp.Constraint)
        if cont is not None and cont.name:
            return cont.name
        sch = u.this
        if isinstance(sch, exp.Schema) and isinstance(sch.this, exp.Identifier):
            return sch.this.name
        return ''

    def nom_fk(fk):
        # a named inline FK carries its name on the wrapping Constraint node,
        # not on the ForeignKey itself
        if not fk.name and isinstance(fk.parent, exp.Constraint):
            return fk.parent.name
        return fk.name

    def rendre_sql(noeud):
        # sqlglot's generator itself can crash on some exotic default/type
        # expressions; a rendering failure must not abort the whole parse
        try:
            return noeud.sql(dialect=dialecte)
        except Exception:
            return ''

    def colonne_sqlglot(d):
        """A ColumnDef as a column record, plus its constraint kinds."""
        # a constraint is usually a ColumnConstraint wrapping a .kind;
        # some sqlglot nodes (InOutColumnConstraint…) sit in the list
        # directly and have no .kind — keep the node itself then
        kinds = [getattr(c, 'kind', c) for c in d.constraints]
        typ = d.args.get('kind')
        defc = next((c.this for c in kinds
                     if isinstance(c, exp.DefaultColumnConstraint)), None)
        brut = rendre_sql(typ) if typ else ''
        # lowercase to match the PostgreSQL parser's output, but keep
        # string literals intact (ENUM('Active') must not become 'active')
        type_txt = brut if "'" in brut else brut.lower()
        type_txt = RE_MARQUE_SPATIALE.sub(lambda m: m.group(1).lower(), type_txt)
        if dialecte == 'sqlite':
            type_txt = type_ecrit(src, d.this) or type_txt
        # an explicit `NULL` is a NotNullColumnConstraint too, with allow_null
        return nouvelle_colonne(
            d.name, type_txt,
            any(isinstance(c, exp.NotNullColumnConstraint) and not c.args.get('allow_null')
                for c in kinds),
            rendre_sql(defc) if defc is not None else ''), kinds

    def index_mysql(d):
        """SQLite's grammar reads MySQL's `KEY name (cols)` as a column named
        KEY of a user-defined type `name(cols)`; read it back as an index."""
        if (dialecte != 'sqlite' or d.name.upper() not in ('KEY', 'INDEX')
                or d.this.args.get('quoted')):
            return None
        typ = d.args.get('kind')
        debut = d.this.meta.get('start')
        if typ is None or typ.this != exp.DataType.Type.USERDEFINED or debut is None:
            return None
        mi = RE_INDEX_CORPS.match(src, debut)
        if not mi or not cols_index(mi.group('cols')):
            return None
        return {'nom': mi.group('nom') or '', 'cols': cols_index(mi.group('cols')), 'unique': False}

    def ajouter_fk(de, cols, ref, nom):
        cible = ref.find(exp.Table)
        if not cible:
            return
        vers = cle(cible)
        sch = ref.find(exp.Schema)
        cibles = [i.name for i in sch.expressions] if sch else []
        # referential actions live on the Reference node's options, rendered as
        # "ON DELETE CASCADE" / "ON UPDATE SET NULL"; reuse the regex extractor
        od, ou = actions_ref(' '.join(str(o) for o in (ref.args.get('options') or [])))
        for i, col in enumerate(cols):
            dcol = cibles[i] if i < len(cibles) else ''
            if (de, col, vers, dcol) in vues:
                continue
            vues.add((de, col, vers, dcol))
            fks.append(nouvelle_fk(de, col, vers, dcol, nom or '', od, ou))

    for stmt in arbre:
        if isinstance(stmt, exp.Create) and stmt.kind == 'TABLE':
            noeud = stmt.this
            tbl = noeud.this if isinstance(noeud, exp.Schema) else noeud
            if not isinstance(tbl, exp.Table):
                continue
            k = cle(tbl)
            cols, pk, colcomments = [], [], {}
            defs = list(stmt.find_all(exp.ColumnDef))
            if dialecte == 'sqlite' and isinstance(noeud, exp.Schema):
                # SQLite allows a column with no type (`CREATE TABLE t (a, b)`);
                # sqlglot keeps it as a bare Identifier among the ColumnDefs
                nus = [e for e in noeud.expressions if isinstance(e, exp.Identifier)]
                if nus:
                    vus = {id(d) for d in defs}
                    defs = [e for e in noeud.expressions
                            if isinstance(e, exp.Identifier) or id(e) in vus] + [
                        d for d in defs if d.parent is not noeud]
            index_corps = []
            for d in defs:
                if isinstance(d, exp.Identifier):
                    cols.append(nouvelle_colonne(d.name, ''))
                    continue
                mi = index_mysql(d)
                if mi:
                    index_corps.append(mi)
                    continue
                col, kinds = colonne_sqlglot(d)
                if any(isinstance(c, exp.PrimaryKeyColumnConstraint) for c in kinds):
                    pk.append(d.name)
                for c in kinds:
                    if isinstance(c, exp.Reference):
                        ajouter_fk(k, [d.name], c, '')
                comc = next((c.this for c in kinds
                             if isinstance(c, exp.CommentColumnConstraint)), None)
                if comc is not None:
                    colcomments[d.name] = comc.name
                cols.append(col)
            for p in stmt.find_all(exp.PrimaryKey):
                noms = [c.name for c in p.expressions]
                if noms:
                    pk = noms
            comment = ''
            props = stmt.args.get('properties')
            for p in (props.expressions if props else []):
                if isinstance(p, exp.SchemaCommentProperty) and p.this is not None:
                    comment = p.this.name
            tables[k] = nouvelle_table(tbl.db or 'public', tbl.name, cols, pk,
                                       comment, colcomments, index_corps)
            for fk in stmt.find_all(exp.ForeignKey):
                ref = fk.args.get('reference')
                if ref:
                    ajouter_fk(k, [c.name for c in fk.expressions], ref, nom_fk(fk))
            # inline UNIQUE constraints become indexes: table-level `UNIQUE (a, b)`
            # carries its columns, column-level `col INT UNIQUE` has none (its
            # column is the enclosing definition)
            for u in stmt.find_all(exp.UniqueColumnConstraint):
                if u.this is not None:
                    noms = [e.name for e in getattr(u.this, 'expressions', [])]
                else:
                    cd = u.find_ancestor(exp.ColumnDef)
                    noms = [cd.name] if cd else []
                if noms:
                    tables[k]['index'].append({'nom': nom_unique(u), 'cols': noms, 'unique': True})
            # MySQL declares plain indexes in the body: KEY / INDEX name (cols);
            # mysqldump writes one for every foreign key
            for ix in stmt.find_all(exp.IndexColumnConstraint):
                noms = [e.name for e in ix.expressions if e.name]
                if noms:
                    tables[k]['index'].append(
                        {'nom': ix.this.name if ix.this is not None else '',
                         'cols': noms, 'unique': False})
        elif isinstance(stmt, exp.Create) and stmt.kind == 'INDEX':
            idx = stmt.this
            tbl = idx.args.get('table') if idx is not None else None
            if tbl is not None:
                k = cle(tbl)
                if k in tables:
                    tables[k]['index'].append(
                        {'nom': idx.name, 'unique': bool(stmt.args.get('unique')),
                         'cols': [c.name for c in idx.find_all(exp.Column)]})
        elif isinstance(stmt, exp.Alter):
            src_tbl = stmt.find(exp.Table)
            if src_tbl:
                k = cle(src_tbl)
                # columns added afterwards: ALTER TABLE t ADD [COLUMN] c type
                if k in tables:
                    noms = {c['nom'] for c in tables[k]['cols']}
                    for d in stmt.args.get('actions') or []:
                        if isinstance(d, exp.ColumnDef) and d.name and d.name not in noms:
                            tables[k]['cols'].append(colonne_sqlglot(d)[0])
                            noms.add(d.name)
                for fk in stmt.find_all(exp.ForeignKey):
                    ref = fk.args.get('reference')
                    if ref:
                        ajouter_fk(k, [c.name for c in fk.expressions], ref, nom_fk(fk))
                for u in stmt.find_all(exp.UniqueColumnConstraint):
                    if k not in tables:
                        continue
                    sch = u.this if u.this is not None else None
                    noms = [e.name for e in getattr(sch, 'expressions', [])] if sch else []
                    if noms:
                        tables[k]['index'].append(
                            {'nom': nom_unique(u), 'cols': noms, 'unique': True})

    ajouter_cles_alter(src, tables)
    if dialecte == 'sqlite':
        colonnes_fts(src, tables)

    # a reference without a column list points at the target's primary key
    for f in fks:
        if not f['colcible']:
            pk = tables.get(f['vers'], {}).get('pk', [])
            if len(pk) == 1:
                f['colcible'] = pk[0]
    fks = [f for f in fks if f['de'] in tables and f['vers'] in tables]
    return tables, fks


def indice_dialecte(chemin):
    """A hint appended when no table parses but another dialect shows through."""
    src = lire_texte(chemin, 300000)
    if re.search(r'CREATE TABLE[^(]*`', src):
        return ' (backquoted names: this looks like MySQL DDL, mcdview reads PostgreSQL)'
    if 'AUTOINCREMENT' in src:
        return ' (AUTOINCREMENT: this looks like SQLite DDL, mcdview reads PostgreSQL)'
    return ''


# --- hardening the untrusted-upload surface (converters + model XML) ---
# A hosted service parses files it did not write, so these paths must not let a
# crafted input hang the process or exhaust memory.
DELAI_OUTIL = 300          # kill an external converter after this many seconds
LIMITE_XML = 80 * 1024 * 1024   # cap the model XML we decompress/parse (80 MB)


def executer(cmd, **kw):
    """subprocess.run with a mandatory timeout, so a converter that hangs on a
    forged input cannot block the process forever."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=DELAI_OUTIL, **kw)
    except subprocess.TimeoutExpired:
        sys.exit(f'{cmd[0]} timed out after {DELAI_OUTIL}s')


def parser_xml(donnees):
    """Parse model XML, rejecting a DTD/entity declaration up front. A model
    file never legitimately carries one, and it is the vector for the
    entity-expansion ("billion laughs") and external-entity (XXE) attacks that
    Python's stdlib XML parser does not defend against on its own."""
    # scan the whole buffer, not just the head: a large leading comment could
    # otherwise push the DOCTYPE past a fixed window
    if b'<!DOCTYPE' in donnees or b'<!ENTITY' in donnees:
        sys.exit('refusing an XML document that declares a DTD or entities')
    try:
        return ET.fromstring(donnees)
    except ET.ParseError as e:
        sys.exit(f'malformed model XML: {e}')


def sql_depuis_dbm(chemin):
    """Export a .dbm model to SQL through pgmodeler-cli, return the SQL path.

    pgModeler resolves its <relationship> elements (which generate implicit
    columns and FKs) at export time, so delegating beats parsing the XML.
    """
    if not shutil.which('pgmodeler-cli'):
        sys.exit('reading a .dbm requires pgmodeler-cli in PATH '
                 '(or export the SQL yourself: pgmodeler-cli --export-to-file)')
    coin = Path(tempfile.mkdtemp(prefix='mcdview-'))
    sortie = coin / 'export.sql'

    def exporter(entree):
        return executer(['pgmodeler-cli', '--export-to-file', '--input',
                         entree, '--output', str(sortie), '--silent'])

    r = exporter(chemin)
    if r.returncode or not sortie.exists():
        # a .dbm from an older pgModeler often loads only after --fix-model
        repare = coin / 'repare.dbm'
        executer(['pgmodeler-cli', '--fix-model', '--input', chemin,
                  '--output', str(repare), '--silent'])
        # pgmodeler-cli 1.2.2 may segfault while freeing the model AFTER the
        # fixed file is fully written (memory-layout dependent: systematic in
        # containers, where the environment is tiny), so trust the output
        # file rather than the exit code; a truncated file fails the export.
        if repare.exists() and repare.stat().st_size:
            r = exporter(str(repare))
    if r.returncode or not sortie.exists():
        sys.exit(f'pgmodeler-cli export failed:\n{r.stdout}{r.stderr}')
    return str(sortie)


def sql_depuis_convertisseur(chemin, outil, cmd, format_nom, vers_stdout=False, env=None):
    """Run an external converter that turns a model file into PostgreSQL SQL,
    return the SQL path. Optional dependency, like pgmodeler-cli for .dbm.
    vers_stdout: the tool prints the SQL (captured) instead of writing sortie."""
    if not shutil.which(outil):
        sys.exit(f'reading a {format_nom} file requires {outil} in PATH')
    sortie = Path(tempfile.mkdtemp(prefix='mcdview-')) / 'export.sql'
    r = executer([a.format(entree=chemin, sortie=str(sortie)) for a in cmd], env=env)
    if vers_stdout and not r.returncode and r.stdout.strip():
        sortie.write_text(r.stdout)
    if r.returncode or not sortie.exists() or not sortie.stat().st_size:
        sys.exit(f'{outil} failed to convert the {format_nom} file:\n{r.stdout}{r.stderr}')
    return str(sortie)


def sql_depuis_dbml(chemin):
    """Convert a dbdiagram.io .dbml model to SQL through @dbml/cli (dbml2sql)."""
    return sql_depuis_convertisseur(
        chemin, 'dbml2sql',
        ['dbml2sql', '{entree}', '--postgres', '-o', '{sortie}'], 'DBML')


def pretraiter_prisma(src):
    """Loosen three things `migrate diff --from-empty` validates strictly and
    that break real-world schemas — none of them change the tables/columns/FKs
    we extract, so the ER model is unaffected:
      - a datasource with no `url` (from-empty never connects to one);
      - native type attributes (`@db.Int`, `@db.VarChar(255)`…), which only set
        the SQL column type; a wrong-provider one (a MySQL `@db.Int` in a
        postgresql schema) is a hard P1012 error;
      - `@id` / `@@id` inside a `view` block: Prisma views cannot have a primary
        key, so the diff refuses the whole schema."""
    def injecter_url(m):
        corps = m.group(2)
        if re.search(r'\burl\s*=', corps):
            return m.group(0)
        return m.group(1) + '{\n  url = "postgresql://u:p@localhost:5432/d"' + corps + '}'
    src = re.sub(r'(datasource\s+\w+\s*)\{([^}]*)\}', injecter_url, src)
    src = re.sub(r'@db\.\w+(\([^)]*\))?', '', src)
    src = re.sub(r'view\s+\w+\s*\{[^}]*\}',
                 lambda m: re.sub(r'@@?id(\([^)]*\))?', '', m.group(0)), src)
    return src


# The datasource provider names the SQL dialect `prisma migrate diff` emits. When
# that SQL is not PostgreSQL-looking (MySQL backticks, SQLite AUTOINCREMENT…),
# auto would try up to 7 sqlglot dialects in turn; parsing straight in the
# provider's dialect skips that trial. Only providers checked against the whole
# Prisma test corpus are mapped (sqlserver has no sample there).
DIALECTE_PRISMA = {'mysql': 'mysql', 'sqlite': 'sqlite'}


def dialecte_prisma(src):
    """The sqlglot dialect of a Prisma schema's datasource, or None."""
    m = re.search(r'datasource\s+\w+\s*\{[^}]*?\bprovider\s*=\s*"(\w+)"', src)
    return DIALECTE_PRISMA.get(m.group(1).lower()) if m else None


def sql_depuis_prisma(chemin):
    """Convert a Prisma schema to SQL through `prisma migrate diff` (writes to
    stdout). A dummy DATABASE_URL is set so `url = env(...)` schemas resolve;
    no database is contacted (--from-empty diffs against an empty datamodel).
    The schema is preprocessed (see pretraiter_prisma) so common real-world
    schemas survive the strict diff validation."""
    if not shutil.which('prisma'):
        sys.exit('reading a Prisma file requires prisma in PATH')
    tmp = Path(tempfile.mkdtemp(prefix='mcdview-')) / 'schema.prisma'
    tmp.write_text(pretraiter_prisma(Path(chemin).read_text(errors='replace')))
    env = dict(os.environ, DATABASE_URL='postgresql://u:p@localhost:5432/d')
    return sql_depuis_convertisseur(
        str(tmp), 'prisma',
        ['prisma', 'migrate', 'diff', '--from-empty', '--to-schema-datamodel',
         '{entree}', '--script'], 'Prisma', vers_stdout=True, env=env)


def sql_depuis_db(url):
    """Dump a live database's schema to SQL (CLI only). SECURITY: never expose
    this on a public service — it makes the process connect to any database the
    caller names, including internal ones (SSRF). Returns (sql_path, dialect)."""
    env = dict(os.environ)
    if url.startswith(('postgres://', 'postgresql://')):
        outil = 'pg_dump'
        cmd = ['pg_dump', '-s', '--no-owner', '--no-privileges', url]
        dialecte = 'postgres'
    elif url.startswith(('mysql://', 'mariadb://')):
        from urllib.parse import urlparse, unquote
        u = urlparse(url)
        outil = 'mysqldump'
        cmd = ['mysqldump', '--no-data', '--skip-comments', '--column-statistics=0',
               '-h', u.hostname or 'localhost', '-P', str(u.port or 3306),
               '-u', unquote(u.username or 'root'), u.path.lstrip('/')]
        if u.password:
            env['MYSQL_PWD'] = unquote(u.password)  # avoids the password on argv
        dialecte = 'mysql'
    else:
        sys.exit('--db expects a postgresql:// or mysql:// URL')
    if not shutil.which(outil):
        sys.exit(f'--db needs {outil} in PATH')
    r = executer(cmd, env=env)
    if r.returncode or not r.stdout.strip():
        sys.exit(f'{outil} failed:\n{r.stderr.strip()}')
    sortie = Path(tempfile.mkdtemp(prefix='mcdview-')) / 'db.sql'
    sortie.write_text(r.stdout)
    return str(sortie), dialecte


def analyser_mwb(chemin):
    """Parse a MySQL Workbench .mwb model natively (zip + GRT XML, stdlib only).

    The .mwb is a zip whose document.mwb.xml is a GRT object tree: schemas hold
    tables, tables hold columns/indices/foreign keys, and cross-references
    (a column's type, a PK's columns, an FK's endpoints) are id links resolved
    against every object's `id` attribute.
    """
    try:
        z = zipfile.ZipFile(chemin)
    except zipfile.BadZipFile:
        sys.exit('not a MySQL Workbench file (.mwb must be a zip archive)')
    with z:
        try:
            info = z.getinfo('document.mwb.xml')
        except KeyError:
            sys.exit('not a MySQL Workbench file (no document.mwb.xml inside)')
        # read through a stream and stop at the cap: a tiny .mwb can otherwise
        # decompress into gigabytes (zip bomb)
        with z.open(info) as f:
            donnees = f.read(LIMITE_XML + 1)
    if len(donnees) > LIMITE_XML:
        sys.exit('the .mwb model XML is too large (possible zip bomb)')
    racine = parser_xml(donnees)

    def par_cle(el, cle):
        return next((c for c in el if c.get('key') == cle), None)

    def txt(el, cle):
        e = par_cle(el, cle)
        return (e.text or '').strip() if e is not None else ''

    def objets(el, cle):
        liste = par_cle(el, cle)
        return list(liste) if liste is not None else []

    def type_colonne(col):
        st = txt(col, 'simpleType') or txt(col, 'userType')
        base = st.rsplit('.', 1)[-1] if st else ''
        lg, prec, scale = txt(col, 'length'), txt(col, 'precision'), txt(col, 'scale')
        if lg and lg not in ('-1', '0'):
            return f'{base}({lg})'
        if prec and prec not in ('-1', '0'):
            return f'{base}({prec},{scale})' if scale and scale != '-1' else f'{base}({prec})'
        return base

    tables, fks = {}, []
    col_par_id = {}   # column id -> (name, table key)
    tbl_par_id = {}   # table id -> table key

    for sch in racine.iter('value'):
        if sch.get('struct-name') != 'db.mysql.Schema':
            continue
        schema = txt(sch, 'name') or 'public'
        for t in objets(sch, 'tables'):
            nom = txt(t, 'name')
            cle = f'{schema}.{nom}'
            tbl_par_id[t.get('id')] = cle
            cols = []
            for c in objets(t, 'columns'):
                cn = txt(c, 'name')
                col_par_id[c.get('id')] = (cn, cle)
                cols.append(nouvelle_colonne(cn, type_colonne(c),
                            txt(c, 'isNotNull') == '1', txt(c, 'defaultValue')))
            pk = []
            for idx in objets(t, 'indices'):
                if txt(idx, 'isPrimary') == '1':
                    for ic in objets(idx, 'columns'):
                        rc = txt(ic, 'referencedColumn')
                        if rc in col_par_id:
                            pk.append(col_par_id[rc][0])
            tables[cle] = nouvelle_table(schema, nom, cols, pk, txt(t, 'comment'))

    for fk in racine.iter('value'):
        if fk.get('struct-name') != 'db.mysql.ForeignKey':
            continue
        srcs = [e.text.strip() for e in objets(fk, 'columns') if e.text]
        dsts = [e.text.strip() for e in objets(fk, 'referencedColumns') if e.text]
        cible_tbl = tbl_par_id.get(txt(fk, 'referencedTable'))
        nom = txt(fk, 'name')
        # GRT stores the referential actions as plain strings ("CASCADE",
        # "SET NULL"…), empty when the model leaves them at the default
        od, ou = txt(fk, 'deleteRule').upper(), txt(fk, 'updateRule').upper()
        for i, scid in enumerate(srcs):
            if scid not in col_par_id:
                continue
            scol, de = col_par_id[scid]
            dcol, vers = col_par_id.get(dsts[i] if i < len(dsts) else None, ('', cible_tbl))
            vers = vers or cible_tbl
            if de in tables and vers in tables:
                fks.append(nouvelle_fk(de, scol, vers, dcol, nom, od, ou))
    return tables, fks


IRREGULIERS = {'people': 'person', 'children': 'child', 'men': 'man',
               'women': 'woman', 'teeth': 'tooth', 'feet': 'foot',
               'mice': 'mouse', 'geese': 'goose', 'media': 'medium',
               'data': 'datum', 'people_id': 'person'}


def singulariser(mot):
    """Rough ActiveRecord singularize, for the default FK column name."""
    if mot.lower() in IRREGULIERS:
        return IRREGULIERS[mot.lower()]
    if mot.endswith('ies'):
        return mot[:-3] + 'y'
    if re.search(r'(ss|sh|ch|x|z)es$', mot):
        return mot[:-2]
    if mot.endswith('s') and not mot.endswith('ss'):
        return mot[:-1]
    return mot


def index_rails(args):
    """One Rails index declaration from what follows `t.index` / `add_index "t",`:
    the columns (["a", "b"], %w[a b], "a" or :a) then the options (name:,
    unique:, also the old :name => / :unique => form). None if unreadable."""
    args = args.strip()
    if args.startswith('%w'):
        mw = re.match(r'%w[\[(]([^\])]*)[\])]', args)
        cols, reste = (mw.group(1).split(), args[mw.end():]) if mw else ([], '')
    elif args.startswith('['):
        fin = args.find(']')
        if fin < 0:
            return None
        cols = [a or b for a, b in re.findall(r'["\']([^"\']+)["\']|:(\w+)', args[:fin])]
        reste = args[fin + 1:]
    else:
        mc = re.match(r'["\']([^"\']+)["\']|:(\w+)', args)
        cols, reste = ([mc.group(1) or mc.group(2)], args[mc.end():]) if mc else ([], '')
    if not cols:
        return None
    mn = re.search(r'name:\s*["\']([^"\']+)["\']|:name\s*=>\s*["\']([^"\']+)["\']', reste)
    return {'nom': (mn.group(1) or mn.group(2)) if mn else '', 'cols': cols,
            'unique': bool(re.search(r'unique:\s*true|:unique\s*=>\s*true', reste))}


RE_VERSION_RAILS = re.compile(
    r'ActiveRecord::Schema(\[[\d.]+\])?\.define\s*\(?\s*(:version\s*=>|version:)\s*([\d_]+)')
RE_ID_ENTIER_RAILS = re.compile(r'\bid:\s*:(?:serial|integer)\b|:id\s*=>\s*:(?:serial|integer)\b')


def type_id_rails(src):
    """The type of an implicit id and of t.references: bigint since Rails 5.1
    (2017-04-27), integer before. The dump says which Rails wrote it: a
    hashrocket `:version =>` is Rails 3; otherwise an old dump has no
    bracketed Schema[x.y], a migration timestamp before that date, and no
    explicit integer id, which a 5.1+ dumper writes for every table created
    before the switch (`id: :serial`). The timestamp only dates the last
    migration, hence that last check."""
    m = RE_VERSION_RAILS.search(src)
    if not m or m.group(1):
        return 'bigint'
    if m.group(2).startswith(':'):
        return 'integer'
    v = m.group(3).replace('_', '')
    if len(v) == 14 and v < '20170427' and not RE_ID_ENTIER_RAILS.search(src):
        return 'integer'
    return 'bigint'


def analyser_schema_rb(chemin):
    """Parse a Rails db/schema.rb natively (the create_table / add_foreign_key
    DSL is regular). The implicit `id` primary key is added unless `id: false`;
    `add_foreign_key "from", "to"` defaults its column to <singular(to)>_id."""
    src = lire_texte(chemin)
    tables, fks = {}, []
    type_id = type_id_rails(src)
    # opener + string-search for the block's `end` (not a lazy `.*?` spanning to
    # `end`, which backtracks on many unterminated create_table openers)
    RE_CT = re.compile(r'create_table\s+["\']([^"\']+)["\']\s*(,[^\n]*)?\s+do\s*\|(\w+)\|')
    RE_FIN = re.compile(r'\n[ \t]*end\b')
    for m in RE_CT.finditer(src):
        f = RE_FIN.search(src, m.end())
        if not f:
            continue
        nom, opts, var = m.group(1), m.group(2) or '', m.group(3)
        corps = src[m.end():f.start()]
        cle = f'public.{nom}'
        cols, pk = [], []
        # options accept both the modern hash (`id: false`, `primary_key: "x"`)
        # and the pre-2012 hashrocket form (`:id => false`, `:primary_key => "x"`)
        if 'id: false' not in opts and not re.search(r':id\s*=>\s*false', opts):
            mpk = re.search(r'primary_key:\s*["\']([^"\']+)["\']'
                            r'|:primary_key\s*=>\s*["\']([^"\']+)["\']', opts)
            pkn = (mpk.group(1) or mpk.group(2)) if mpk else 'id'
            mid = re.search(r'\bid:\s*:(\w+)|:id\s*=>\s*:(\w+)', opts)
            typ = (mid.group(1) or mid.group(2)) if mid else type_id
            cols.append(nouvelle_colonne(pkn, typ, True))
            pk = [pkn]
        for cm in re.finditer(r'\b' + re.escape(var) + r'\.(\w+)\s+["\'"]([^"\'"]+)["\'"]([^\n]*)', corps):
            typ, cn, reste = cm.groups()
            if typ == 'index':
                continue            # read below with the array forms
            if typ.endswith('_constraint'):
                continue            # check_constraint / exclusion_constraint: no column
            defc = re.search(r'default:\s*("[^"]*"|\'[^\']*\'|[^,\n]+)', reste)
            defaut = defc.group(1).strip('\'"') if defc else ''
            if typ in ('references', 'belongs_to'):
                cols.append(nouvelle_colonne(cn + '_id', type_id, 'null: false' in reste))
                if 'polymorphic: true' in reste:
                    cols.append(nouvelle_colonne(cn + '_type', 'string'))
            else:
                cols.append(nouvelle_colonne(cn, typ, 'null: false' in reste, defaut))
        index = [ix for im in re.finditer(r'\b' + re.escape(var) + r'\.index\b\(?\s*([^\n]*)', corps)
                 if (ix := index_rails(im.group(1)))]
        tables[cle] = nouvelle_table('public', nom, cols, pk, index=index)
    # pre-Rails-5 dumps declare indexes after the tables: add_index "t", [...]
    for m in re.finditer(r'add_index\s*\(?\s*["\':]([\w.]+)["\']?\s*,\s*([^\n]*)', src):
        ix = index_rails(m.group(2))
        if ix and f'public.{m.group(1)}' in tables:
            tables[f'public.{m.group(1)}']['index'].append(ix)
    for m in re.finditer(r'add_foreign_key\s+["\']([^"\']+)["\'],\s*["\']([^"\']+)["\']([^\n]*)', src):
        det, verst, reste = m.groups()
        mp = re.search(r'primary_key:\s*["\']([^"\']+)["\']', reste)
        de, vers = f'public.{det}', f'public.{verst}'
        if de not in tables or vers not in tables:
            continue
        mc = re.search(r'column:\s*["\']([^"\']+)["\']', reste)
        if mc:
            col = mc.group(1)
        else:
            # the default is <singular(to)>_id; singularization is heuristic
            # (statuses→status, people→person), so if the guess is not an
            # actual column, prefer a real <stem>_id column that matches
            col = singulariser(verst) + '_id'
            reels = {c['nom'] for c in tables[de]['cols']}
            if col not in reels:
                col = next((c for c in (singulariser(verst) + '_id', verst[:-2] + '_id',
                                        verst[:-1] + '_id', verst + '_id') if c in reels), col)
        # Rails writes the actions as symbols (on_delete: :cascade / :nullify /
        # :restrict); :nullify is SQL SET NULL, the others map by name
        def action_rails(cle_opt):
            ma = re.search(cle_opt + r':\s*:(\w+)', reste)
            if not ma:
                return ''
            v = ma.group(1).lower()
            return 'SET NULL' if v == 'nullify' else v.upper()
        fks.append(nouvelle_fk(de, col, vers, mp.group(1) if mp else 'id',
                               '', action_rails('on_delete'), action_rails('on_update')))
    return tables, fks


def analyser_mermaid(chemin):
    """Parse a Mermaid erDiagram natively (raw .mmd or inside a ```mermaid
    fence). Entities become tables, their attributes columns (PK marker → key);
    each relationship becomes an FK from the "many" side (crow's foot) to the
    "one" side — Mermaid does not name the FK column, so it is left blank."""
    src = lire_texte(chemin)
    d = src.find('erDiagram')
    if d == -1:
        return {}, []
    bloc = src[d + len('erDiagram'):]
    fin = bloc.find('\n```')
    if fin != -1:
        bloc = bloc[:fin]
    # %% starts a comment to end of line, anywhere; strip it before parsing so a
    # `%% note` line is not read as a `type name` attribute (bogus column)
    bloc = re.sub(r'%%.*', '', bloc)

    tables, fks = {}, []

    def table(nom):
        nom = nom.strip('"')
        cle = f'public.{nom}'
        if cle not in tables:
            tables[cle] = nouvelle_table('public', nom)
        return cle

    # entity blocks: NAME {\n attr* }. The opening brace must be followed by a
    # newline: a crow's-foot cardinality (o{, }o) also contains a brace but is
    # followed by the related entity's name on the same line, and must not be
    # mistaken for an entity block. The body runs to the next '}' found by
    # string search (not a lazy `.*?`, which backtracks catastrophically on many
    # openers with no closer). Blocks are stripped out to leave `masque` for the
    # relationship scan — both in one pass.
    # identifier runs are length-bounded so finditer cannot backtrack O(n²) on
    # a long non-matching run (a crafted .mmd/.md is untrusted input)
    RE_OUVRE = re.compile(r'(?:"([^"]{1,255})"|([A-Za-z_][\w-]{0,127}))[ \t]*\{[ \t]*\r?\n')
    reste_masque, pos = [], 0
    for m in RE_OUVRE.finditer(bloc):
        if m.start() < pos:               # opener inside a block already consumed
            continue
        ferme = bloc.find('}', m.end())
        if ferme == -1:                   # unterminated block: not a real entity
            continue
        reste_masque.append(bloc[pos:m.start()])
        pos = ferme + 1
        cle = table(m.group(1) or m.group(2))
        for ligne in bloc[m.end():ferme].splitlines():
            if re.match(r'\s*direction\s+\w+\s*$', ligne):  # layout directive
                continue
            # type name [PK[, FK…]] ["free-text comment"] — keys may be
            # comma-separated, the trailing quoted comment is optional
            am = re.match(r'\s*(\S+)\s+(\S+)((?:[\s,]+(?:PK|FK|UK))*)'
                          r'\s*(?:"([^"]*)")?', ligne)
            if not am:
                continue
            typ, cn, cles, commentaire = am.groups()
            tables[cle]['cols'].append(nouvelle_colonne(cn, typ))
            if 'PK' in cles:
                tables[cle]['pk'].append(cn)
            if commentaire:
                tables[cle]['colcomments'][cn] = commentaire
    reste_masque.append(bloc[pos:])

    # relationships: A <card>--|..<card> B : label. One per line in Mermaid, so
    # scan line by line and skip any line without a connector — a long crafted
    # line then costs nothing instead of backtracking the identifier run.
    RE_REL = re.compile(
        r'(?:"([^"]{1,255})"|([A-Za-z_][\w-]{0,127}))\s+([|}o]{1,2})(?:--|\.\.)([|{o]{1,2})\s+'
        r'(?:"([^"]{1,255})"|([A-Za-z_][\w-]{0,127}))')
    masque = ''.join(reste_masque)
    for ligne in masque.splitlines():
        # a real relationship line is short; skip an abnormally long one so the
        # regex cannot be made to scan many start positions on crafted input
        if len(ligne) > 2000 or ('--' not in ligne and '..' not in ligne):
            continue
        m = RE_REL.search(ligne)
        if not m:
            continue
        gauche = m.group(1) or m.group(2)
        droite = m.group(5) or m.group(6)
        lcard, rcard = m.group(3), m.group(4)
        # the crow's foot ({ or }) marks the "many" side, which holds the FK
        if '{' in rcard:
            enfant, parent = droite, gauche
        elif '}' in lcard:
            enfant, parent = gauche, droite
        else:
            enfant, parent = droite, gauche
        de, vers = table(enfant), table(parent)
        cible = tables[vers]['pk'][0] if tables[vers]['pk'] else ''
        fks.append(nouvelle_fk(de, '', vers, cible))
    return tables, fks


RE_ACCOLADE = re.compile(r'[{}]')
RE_DELIM = re.compile(r'[()\[\]{}]')
RE_DZ_INDEX = re.compile(r'\b(uniqueIndex|index|unique)\s*\(\s*(?:["\'`]([^"\'`]*)["\'`])?\s*\)'
                         r'\s*\.on(?:Only)?\(')


RE_DZ_NOMBRE = {k: re.compile(r'\b' + k + r'\s*:\s*(\d+)')
                for k in ('length', 'dimensions', 'precision', 'fsp', 'scale')}
RE_DZ_TZ = re.compile(r'\bwithTimezone\s*:\s*true\b')
RE_DZ_FK = re.compile(r'\bforeignKey\s*\(')
RE_DZ_CHAINE = re.compile(r'\s*\.\s*(onDelete|onUpdate)\s*\(\s*["\'`]([a-zA-Z ]+)["\'`]\s*\)')
RE_DZ_ACTION = {k: re.compile(r'\b' + k + r'\s*:\s*["\'`]([a-zA-Z ]+)["\'`]')
                for k in ('onDelete', 'onUpdate')}
# Drizzle column builders whose name is not the SQL type
TYPES_DRIZZLE = {'doublePrecision': 'double precision', 'mysqlEnum': 'enum',
                 'sqliteEnum': 'text'}


def args_appel(texte, debut, limite=None):
    """The text inside the call whose '(' ends just before `debut`, up to its
    matching ')' (or the end of `texte`, or `limite` characters). A linear
    depth scan; the limit keeps many unclosed calls from each rescanning the
    rest of the text."""
    prof = 0
    fin = len(texte) if limite is None else min(len(texte), debut + limite)
    for i in range(debut, fin):
        c = texte[i]
        if c in '([{':
            prof += 1
        elif c in ')]}':
            if prof == 0:
                return texte[debut:i]
            prof -= 1
    return texte[debut:fin]


# .default(x), and the builders whose default is a SQL function. A
# $defaultFn() runs in the application and gives the column no SQL default
RE_DZ_DEFAUT = re.compile(r'\.(default|defaultNow|defaultRandom)\s*\(')
RE_DZ_SQL = re.compile(r'sql\s*`([^`]*)`')
RE_DZ_TEXTE = re.compile(r'''(["'`])(.*)\1''', re.S)


def defaut_drizzle(entree):
    """The SQL default of a Drizzle column: `.default("member")` -> 'member',
    `.default(sql`now()`)` -> now(), `.defaultNow()` -> now(), a number or
    a boolean as written; '' when the column declares none."""
    m = RE_DZ_DEFAUT.search(entree)
    if not m:
        return ''
    if m.group(1) == 'defaultNow':
        return 'now()'
    if m.group(1) == 'defaultRandom':
        return 'gen_random_uuid()'
    # an object default may span lines: one line, like the other parsers'
    valeur = RE_BLANCS.sub(' ', args_appel(entree, m.end())).strip()
    if (sm := RE_DZ_SQL.fullmatch(valeur)):
        return sm.group(1).strip()
    if (sm := RE_DZ_TEXTE.fullmatch(valeur)) and sm.group(1) not in sm.group(2):
        return "'" + sm.group(2).replace("'", "''") + "'"
    return valeur


def type_drizzle(typ, args, enums):
    """The SQL type of a Drizzle column builder call: `varchar("x", { length:
    120 })` -> varchar(120), `numeric(…, { precision: 10, scale: 2 })` ->
    numeric(10,2), `timestamp(…, { withTimezone: true })` -> timestamp with
    time zone; an enum builder variable gives the enum's SQL name."""
    if typ in enums:
        return enums[typ]
    nom = TYPES_DRIZZLE.get(typ, typ)
    val = {k: (m.group(1) if (m := r.search(args)) else '') for k, r in RE_DZ_NOMBRE.items()}
    taille = val['length'] or val['dimensions']
    prec = val['precision'] or val['fsp']
    if taille:
        nom += f'({taille})'
    elif prec:
        nom += f"({prec},{val['scale']})" if val['scale'] else f'({prec})'
    if RE_DZ_TZ.search(args):
        nom += ' with time zone'
    return nom


def analyser_drizzle(chemin):
    """Parse a Drizzle ORM schema.ts natively (regular enough): each
    `pgTable("name", { field: type("col").notNull().primaryKey()
    .references(() => other.col) })` becomes a table; `.references()` gives the
    foreign keys, resolved against the map of const-variable → table."""
    src = lire_texte(chemin)
    # drop comments so a commented-out table is not parsed (line comments only
    # at line start, to leave "https://" inside strings alone) and block ones
    src = re.sub(r'/\*.*?\*/', '', src, flags=re.S)
    src = re.sub(r'(?m)^\s*//.*$', '', src)
    tables, fks = {}, []
    var_table, var_cols = {}, {}   # const var -> table key / {field: column}
    refs = []                      # (de_key, src_col, target_var, target_field, on_delete, on_update, name)
    # `export const roleEnum = pgEnum("role", [...])`: a column built with
    # roleEnum("x") has the SQL type role
    enums = dict(re.findall(r'(?:const|let|var)\s+(\w+)\s*=\s*(?:pg|mysql)Enum\s*\(\s*'
                            r'["\'`]([^"\'`]+)["\'`]', src))

    def champs(body):              # split on top-level commas (depth 0)
        prof, cur, out = 0, '', []
        for ch in body:
            if ch in '([{':
                prof += 1
            elif ch in ')]}':
                prof -= 1
            if ch == ',' and prof == 0:
                out.append(cur)
                cur = ''
            else:
                cur += ch
        if cur.strip():
            out.append(cur)
        return out

    # a multi-project schema defines its own table function via a creator:
    # `const createTable = pgTableCreator(...)`; treat those variables as table
    # constructors alongside the built-in pg/mysql/sqliteTable
    fabriques = ['pgTable', 'mysqlTable', 'sqliteTable']
    fabriques += re.findall(
        r'(?:const|let|var)\s+(\w+)\s*=\s*(?:pg|mysql|sqlite)TableCreator\s*\(', src)
    motif_table = '|'.join(re.escape(f) for f in dict.fromkeys(fabriques))
    appels = list(re.finditer(
        r'(?:export\s+)?(?:const|let|var)\s+(\w+)\s*=\s*(?:' + motif_table + r')\s*\(\s*'
        r'["\'`]([^"\'`]+)["\'`]\s*,\s*\{', src))
    for n, m in enumerate(appels):
        var, nom = m.group(1), m.group(2)
        # a table's scans stop where the next table starts: on unclosed braces
        # (crafted upload) each one ran to the end of file, O(n²) (3 min / 130 KiB)
        borne = appels[n + 1].start() if n + 1 < len(appels) else len(src)
        i, prof = borne, 0          # scan balanced braces for the body
        for d in RE_ACCOLADE.finditer(src, m.end() - 1, borne):
            prof += 1 if d.group() == '{' else -1
            if prof == 0:
                i = d.start()
                break
        cle = f'public.{nom}'
        var_table[var] = cle
        var_cols[var] = {}
        cols, pk, index = [], [], []
        for entree in champs(src[m.end():i]):
            cm = re.match(r'\s*(\w+)\s*:\s*(\w+)\s*\(', entree)
            if not cm:
                continue
            champ, typ = cm.groups()
            # the column name is the type call's first argument when it is a
            # string (`text("user_id")`); otherwise the field name. Not the first
            # string anywhere: `uuid().references(..., { onDelete: "cascade" })`
            sm = re.match(r'''\s*["'`]([^"'`]+)["'`]''', entree[cm.end():])
            col = sm.group(1) if sm else champ
            var_cols[var][champ] = col
            cols.append(nouvelle_colonne(col, type_drizzle(typ, args_appel(entree, cm.end()), enums),
                                         '.notNull(' in entree, defaut_drizzle(entree)))
            if '.primaryKey(' in entree:
                pk.append(col)
            if re.search(r'\.unique\(\s*(["\'`][^"\'`]*["\'`])?\s*\)', entree):
                index.append({'nom': '', 'cols': [col], 'unique': True})
            rm = re.search(r'\.references\(\s*\(\s*\)\s*=>\s*(\w+)\.(\w+)', entree)
            if rm:
                # .references(() => t.id, { onDelete: "cascade" })
                opts = args_appel(entree, entree.index('(', rm.start()) + 1)
                od, ou = ((m.group(1).upper() if (m := RE_DZ_ACTION[k].search(opts)) else '')
                          for k in ('onDelete', 'onUpdate'))
                refs.append((cle, col, rm.group(1), rm.group(2), od, ou, ''))
        # the optional third argument, `(table) => [...]` or `=> ({...})`, holds
        # the indexes, unique constraints and composite primary key: read up to
        # the pgTable call's closing parenthesis
        j, prof = borne, 0
        for d in RE_DELIM.finditer(src, i + 1, borne):
            if prof == 0 and d.group() == ')':
                j = d.start()
                break
            prof += 1 if d.group() in '([{' else -1
        extra, champ_col = src[i + 1:j], var_cols[var]
        # the arguments of .on(...) end at the next ')'; that position is cached
        # so that many unclosed .on( do not each rescan to the end (linear)
        ferme = -1
        for im in RE_DZ_INDEX.finditer(extra):
            if ferme < im.end():
                ferme = extra.find(')', im.end())
                if ferme < 0:
                    break
            ixcols = [champ_col.get(f, f) for f in re.findall(r'\w+\.(\w+)', extra[im.end():ferme])]
            if ixcols:
                index.append({'nom': im.group(2) or '', 'cols': ixcols,
                              'unique': im.group(1) != 'index'})
        # table-level foreignKey({ name?, columns: [t.a, t.b], foreignColumns:
        # [other.x, other.y] }), optionally chained .onDelete("cascade"); a
        # self-reference names the table by the callback parameter, `(t) =>`
        mparam = re.match(r'\s*,\s*(?:function\s*)?\(?\s*(\w+)', extra)
        param = mparam.group(1) if mparam else None
        for fm in RE_DZ_FK.finditer(extra):
            objet = args_appel(extra, fm.end(), 2000)
            mc = re.search(r'\bcolumns\s*:\s*\[([^\]]*)\]', objet)
            mf = re.search(r'\bforeignColumns\s*:\s*\[([^\]]*)\]', objet)
            if not mc or not mf:
                continue
            mn = re.search(r'\bname\s*:\s*["\'`]([^"\'`]+)["\'`]', objet)
            actions, pos = {}, fm.end() + len(objet) + 1
            while (ma := RE_DZ_CHAINE.match(extra, pos)):
                actions[ma.group(1)] = ma.group(2).upper()
                pos = ma.end()
            for f, (tvar, tfield) in zip(re.findall(r'\w+\.(\w+)', mc.group(1)),
                                         re.findall(r'(\w+)\.(\w+)', mf.group(1))):
                refs.append((cle, champ_col.get(f, f), var if tvar == param else tvar, tfield,
                             actions.get('onDelete', ''),
                             actions.get('onUpdate', ''), mn.group(1) if mn else ''))
        mp = None if pk else re.search(r'\bprimaryKey\s*\(', extra)
        if mp:
            # primaryKey({ columns: [t.a, t.b] }), or the older primaryKey(t.a, t.b):
            # the columns are the t.x up to the closing ']' or ')' (first match only)
            fin = min((k for k in (extra.find(']', mp.end()), extra.find(')', mp.end())) if k >= 0),
                      default=len(extra))
            pk = [champ_col.get(f, f) for f in re.findall(r'\w+\.(\w+)', extra[mp.end():fin])]
        tables[cle] = nouvelle_table('public', nom, cols, pk, index=index)

    for de, col, tvar, tfield, od, ou, nom in refs:
        vers = var_table.get(tvar)
        if de in tables and vers in tables:
            fks.append(nouvelle_fk(de, col, vers, var_cols.get(tvar, {}).get(tfield, ''), nom, od, ou))
    return tables, fks


def positions_dbm(chemin, tables):
    donnees = Path(chemin).read_bytes()[:LIMITE_XML + 1]
    if len(donnees) > LIMITE_XML:
        sys.exit('the .dbm model is too large to read positions from')
    root = parser_xml(donnees)
    couleurs = {}
    for s in root.iter('schema'):
        if s.get('fill-color'):
            couleurs[s.get('name')] = s.get('fill-color')
    for t in root.iter('table'):
        # an uploaded .dbm is untrusted: a <table> may lack the <schema>/
        # <position> children (or their attributes) this reads. Skip such a
        # table rather than crash the whole generation on a malformed model.
        sch_el, pos = t.find('schema'), t.find('position')
        if sch_el is None or pos is None:
            continue
        cle = f"{sch_el.get('name')}.{t.get('name')}"
        if cle in tables and pos.get('x') is not None and pos.get('y') is not None:
            try:
                tables[cle]['x'] = float(pos.get('x'))
                tables[cle]['y'] = float(pos.get('y'))
            except ValueError:
                pass  # non-numeric coordinate: leave the auto-layout default
    return couleurs


def placement_auto(tables, fks):
    """One zone per schema, balanced columns, related tables kept close."""
    adj = defaultdict(set)
    for f in fks:
        adj[f['de']].add(f['vers'])
        adj[f['vers']].add(f['de'])

    def taille(t):
        ncols = len(t['cols'])
        long_ = max([len(t['nom']) + 4] + [len(c['nom']) + len(c['type']) + 3 for c in t['cols']] + [14])
        return max(160, long_ * CHAR_W + 30), HDR_H + ROW_H * ncols

    def ordonner(cles):
        cles = set(cles)
        degre = {c: len(adj[c] & cles) for c in cles}
        # component starts pre-sorted once: rescanning per component is O(n²)
        departs = sorted(cles, key=lambda c: (degre[c], c), reverse=True)
        resultat, vus = [], set()
        for depart in departs:
            if depart in vus:
                continue
            file_ = [depart]
            while file_:
                c = file_.pop(0)
                if c in vus:
                    continue
                vus.add(c)
                resultat.append(c)
                file_.extend(sorted((adj[c] & cles) - vus, key=lambda n: (-degre[n], n)))
        return resultat

    par_schema = defaultdict(list)
    for cle, t in tables.items():
        par_schema[t['schema']].append(cle)
    zones = sorted(par_schema, key=lambda s: -len(par_schema[s]))

    zone_x = 40.0
    for sch in zones:
        cles_sch = ordonner(par_schema[sch])
        dims = {c: taille(tables[c]) for c in cles_sch}
        # column height aimed at a roughly square zone (√area), so a schema
        # neither stretches into an unreadable 40:1 band nor stacks a handful
        # of small tables into a tall single column. A low floor keeps a
        # 2-3 table schema compact instead of over-splitting it.
        haut_totale = sum(h + GAP_Y for w, h in dims.values())
        larg_moy = sum(w + GAP_X for w, h in dims.values()) / len(dims)
        cible_h = max(650, (haut_totale * larg_moy) ** 0.5)
        col_x, col_w, y = zone_x, 0.0, 40.0
        max_x = zone_x
        for cle in cles_sch:
            w, h = dims[cle]
            if y > 40 and y + h > cible_h:
                col_x += col_w + GAP_X
                col_w, y = 0.0, 40.0
            tables[cle]['x'], tables[cle]['y'] = round(col_x), round(y)
            col_w = max(col_w, w)
            max_x = max(max_x, col_x + w)
            y += h + GAP_Y
        zone_x = max_x + ZONE_GAP


# UI of the generated page: the template is written in French, other
# languages are literal replacements. Each key must exist verbatim in the
# template — traduire() fails otherwise, to catch drift.
TRADUCTIONS = {
    'en': {
        '<html lang="fr">': '<html lang="en">',
        'placeholder="chercher table ou colonne…"': 'placeholder="find a table or column…"',
        '← vue générale (Échap)': '← overview (Esc)',
        "> FK d'audit": '> audit FKs',
        "Cliquer sur une table pour l'isoler avec ses\n"
        "tables liées et voir son détail ici.<br><br>Molette : zoom.\n"
        "Glisser : déplacer. Échap : vue générale.<br><br>Ctrl+clic : isoler plusieurs\n"
        "tables ensemble.":
            'Click a table to isolate it with its\n'
            'related tables and see its details here.<br><br>Wheel: zoom.\n'
            'Drag: pan. Escape: overview.<br><br>Ctrl+click: isolate several\n'
            'tables together.',
        'title="tables montrées jusqu\'à 1, 2 ou 3 relations de la sélection ; Ctrl+clic sur '
        'une table l\'ajoute ou la retire">degré':
            'title="tables shown up to 1, 2 or 3 relations from the selection; Ctrl+click '
            'a table to add or remove it">degree',
        '⇄ réorganiser': '⇄ rearrange',
        '⋈ cardinalités': '⋈ cardinalities',
        '"afficher les cardinalités (patte d\'oie)"': '"show cardinalities (crow\'s foot)"',
        '"afficher le schéma devant le nom des tables">⌗ schéma':
            '"show the schema before table names">⌗ schema',
        '↶ annuler': '↶ undo',
        '"annuler la dernière disposition (Ctrl+Z)"':
            '"undo the last layout change (Ctrl+Z)"',
        '"réétaler les tables pour dégager les liens"':
            '"spread the tables out to unclutter the links"',
        '"trop de tables pour réorganiser ("': '"too many tables to rearrange ("',
        '<div class="schema">schéma ': '<div class="schema">schema ',
        '<h4>Référencée par</h4>': '<h4>Referenced by</h4>',
        '<h4>Index</h4>': '<h4>Indexes</h4>',
        'aucune table': 'no table',
        '"cadrer ce schéma"': '"frame this schema"',
        '"add">ajoutée<': '"add">added<',
        '"mod">modifiée<': '"mod">changed<',
        '"del">supprimée<': '"del">removed<',
        'const MOT = "touchées";': 'const MOT = "touched";',
        'renommée depuis <b>': 'renamed from <b>',
        # graph-analysis toolbar buttons and their tooltips
        'title="teinter les tables par nombre de relations"':
            'title="shade tables by number of relations"',
        'title="surligner les cycles de clés étrangères"':
            'title="highlight foreign-key cycles"',
        'title="chemin de jointure entre deux tables">⇢ jointure':
            'title="join path between two tables">⇢ join path',
        # graph-analysis runtime strings (TXT + impact buttons)
        '"Aucune table liée."': '"No related table."',
        '"Aucun cycle de clé étrangère."': '"No foreign-key cycle."',
        '"Chemin de jointure : cliquez la première table."':
            '"Join path: click the first table."',
        '"Cliquez la seconde table (Échap pour annuler)."':
            '"Click the second table (Esc to cancel)."',
        '"Chemin de jointure"': '"Join path"',
        '"Pas de chemin de jointure entre ces deux tables."':
            '"No join path between these two tables."',
        '"sauts"': '"hops"',
        '"Copier le SQL"': '"Copy the SQL"',
        '"Copié"': '"Copied"',
        '"▲ dépend de"': '"▲ depends on"',
        '"▼ dont dépendent"': '"▼ depended on by"',
        # model-summary card + export buttons
        'title="résumé du modèle">∑ résumé': 'title="model summary">∑ summary',
        'title="exporter : SVG, Markdown, DOT, HTML">⬇ export':
            'title="export: SVG, Markdown, DOT, HTML">⬇ export',
        'title="page HTML autonome avec la disposition actuelle">HTML (mise en page)':
            'title="standalone HTML page with the current layout">HTML (with layout)',
        '"Résumé"': '"Summary"',
        '"Schémas"': '"Schemas"',
        '"Colonnes / table (moy.)"': '"Columns / table (avg.)"',
        '"Plus référencée"': '"Most referenced"',
        '"Orphelines (sans FK)"': '"Orphans (no FK)"',
        '"Tables en cycle"': '"Tables in a cycle"',
        '"Aucun résultat."': '"No match."',
        '"tables avec une colonne de type"': '"tables with a column of type"',
        '"tables référencent"': '"tables reference"',
        # copy DDL + probable missing-FK detector
        'title="colonnes _id sans clé étrangère déclarée">≈ FK ?':
            'title="_id columns with no declared foreign key">≈ FK ?',
        '"Aucune FK manquante probable."': '"No probable missing FK."',
        '"FK manquantes probables"': '"Probable missing FKs"',
        '"Colonnes en _id sans FK déclarée, avec une table du nom correspondant. Heuristique à vérifier."':
            '"_id columns with no declared FK, when a table of that name exists. A heuristic to check."',
        # FK-link detail panel
        '"clé étrangère"': '"foreign key"',
        '"Cardinalité"': '"Cardinality"',
        '"Colonne porteuse"': '"Carrier column"',
        '"Actions référentielles"': '"Referential actions"',
        '"un-à-un"': '"one-to-one"',
        '"un-à-plusieurs"': '"one-to-many"',
        '"auto-référence"': '"self-reference"',
        '"nullable"': '"nullable"',
        '"tables marquées : cliquer l\'une d\'elles pour les isoler ensemble (Échap pour annuler)."':
            '"tables marked: click one of them to isolate them together (Esc to cancel)."',
        '"tables : trop pour les disposer autour de la sélection, elles restent à leur place."':
            '"tables: too many to lay out around the selection, they stay in place."',
    },
}


def traduire(html, lang):
    if lang == 'fr':
        return html
    for source, cible in TRADUCTIONS[lang].items():
        if source not in html:
            sys.exit(f'cannot translate: string missing from the template: {source!r}')
        html = html.replace(source, cible)
    return html


def echapper(texte):
    return (texte.replace('&', '&amp;').replace('<', '&lt;')
            .replace('>', '&gt;').replace('"', '&quot;'))


def url_sure(u):
    """Neutralize dangerous URL schemes (javascript:, data:...) in href values;
    http(s), mailto, anchors and scheme-less/relative URLs pass through."""
    if not u:
        return u
    # browsers strip tab/CR/LF and trim control chars before resolving a URL,
    # which can re-form a "java\tscript:" scheme past a naive check; remove them
    # first so the scheme test sees the real scheme
    u = re.sub(r'[\x00-\x20\x7f]', '', u)
    schema = re.match(r'([a-z][a-z0-9+.-]*):', u, re.I)
    if schema and schema.group(1).lower() not in ('http', 'https', 'mailto'):
        return '#'
    return u


MIMES_LOGO = {'.svg': 'image/svg+xml', '.png': 'image/png', '.jpg': 'image/jpeg',
              '.jpeg': 'image/jpeg', '.gif': 'image/gif', '.webp': 'image/webp',
              '.ico': 'image/x-icon'}


def logo_statique(svg):
    """A still version of the animated logo, for the favicon: browsers do not
    animate favicons, and a static mark stays crisp at 16px. Drop the <style>
    (CSS animation + hover zoom) and the two animated decorations — the packet
    circulating along the FK and the glass glint — which would otherwise freeze
    mid-motion as a stray dot and a bright band across the lens."""
    # comments first: a descriptive comment mentions "<style>", which would
    # otherwise make the style strip match from there to the real </style> and
    # leave an unterminated comment (invalid XML → the favicon would not render)
    svg = re.sub(r'<!--.*?-->', '', svg, flags=re.S)
    svg = re.sub(r'<style>.*?</style>', '', svg, flags=re.S)
    svg = re.sub(r'<circle class="flux".*?</circle>', '', svg, flags=re.S)
    svg = re.sub(r'<rect class="eclat"[^>]*/>', '', svg)
    return svg


def composer_page(tables, fks, titre, lang='fr', couleurs=None, dialecte='postgresql',
                  home_url=None, logo_file=None, credit=None, credit_url=None,
                  mode_diff=False, tampon=True):
    """Assemble the final HTML page from parsed and positioned tables.

    tampon: place the attribution stamp (default on). With no explicit `credit`
    it defaults to a discreet "mcdview" linking mcdview.dev. The caller sets it
    off for a page that already carries mcdview's own branding (the official
    site's default render); mcdview cannot tell that apart from a plain CLI run
    (both have no custom logo/home_url), hence the flag."""
    couleurs = dict(couleurs or {})
    for i, s in enumerate(sorted({t['schema'] for t in tables.values()})):
        couleurs.setdefault(s, PALETTE[i % len(PALETTE)])
    donnees = {'schemas': couleurs, 'tables': list(tables.values()), 'fks': fks,
               'dialecte': dialecte, 'diff': mode_diff}
    # '<' escaped in the JSON: no '</script>' or '<!--' can leak from the data
    json_txt = json.dumps(donnees, ensure_ascii=False).replace('<', '\\u003c')
    html = traduire(ressource('templates/explorateur.html').read_text(), lang)
    logo = ressource('logo.svg').read_text()
    html = html.replace('__DONNEES__', json_txt).replace('__TITRE__', echapper(titre))
    html = html.replace('__VERSION__', echapper('mcdview ' + version_mcdview()))
    if logo_file:
        # a custom logo is embedded as <img> data URI: in an image context no
        # script from a third-party SVG can run, unlike an inlined <svg>
        mime = MIMES_LOGO.get(Path(logo_file).suffix.lower(), 'image/png')
        b64 = base64.b64encode(Path(logo_file).read_bytes()).decode()
        logo = f'<img src="data:{mime};base64,{b64}" width="22" height="22" alt="">'
        # same source drives the favicon (a white-label page keeps its own mark)
        favicon_href, favicon_mime = f'data:{mime};base64,{b64}', mime
    else:
        logo = logo.replace('width="128" height="128"', 'width="22" height="22"')
        b64_fav = base64.b64encode(logo_statique(
            ressource('logo.svg').read_text()).encode()).decode()
        favicon_href, favicon_mime = f'data:image/svg+xml;base64,{b64_fav}', 'image/svg+xml'
    if home_url:
        logo = (f'<a href="{echapper(url_sure(home_url))}" style="display:flex" '
                f'title="{echapper(url_sure(home_url))}">{logo}</a>')
    html = html.replace('__LOGO__', logo)
    # inline favicon so a generated single-file page has a tab icon offline and
    # never 404s on /favicon.ico. Data URI (base64) keeps it self-contained.
    html = html.replace('__FAVICON__',
                        f'<link rel="icon" type="{favicon_mime}" href="{favicon_href}">')

    # attribution stamp: on by default (tampon), a discreet "mcdview" linking
    # mcdview.dev unless the caller set its own text. The logo goes in as a
    # data-URI <img> (no id clash with the header SVG). The stamp is escaped.
    if tampon and not credit:
        credit, credit_url = 'mcdview', credit_url or 'https://mcdview.dev'
    badge = ''
    if credit:
        b64 = base64.b64encode(ressource('logo.svg').read_bytes()).decode()
        contenu = (f'<img src="data:image/svg+xml;base64,{b64}" width="18" '
                   f'height="18" alt=""><b>{echapper(credit)}</b>')
        badge = (f'<a href="{echapper(url_sure(credit_url))}" target="_blank" '
                 f'rel="noopener">{contenu}</a>' if credit_url
                 else f'<span>{contenu}</span>')
    return html.replace('__CREDIT__', badge)


def charger(source, dialect='auto'):
    """Parse any supported model file into (tables, fks, dialect). Converter
    formats (.dbm/.dbml/.prisma) are turned into SQL first; the others are
    native. One dispatch, reused by the main input and the --diff baseline."""
    if source.endswith('.dbm'):
        tables, fks, _ = analyser(sql_depuis_dbm(source), 'postgres')
        return tables, fks, 'postgres'
    if source.endswith('.dbml'):
        tables, fks, _ = analyser(sql_depuis_dbml(source), 'postgres')
        return tables, fks, 'postgres'
    if source.endswith('.prisma'):
        sql = sql_depuis_prisma(source)
        dial = dialecte_prisma(lire_texte(source))
        # only stands in for auto's sqlglot trial: SQL that the fast regex parser
        # takes (PostgreSQL-looking, as Prisma's SQLite output often is) stays
        # on auto. Same defensive call as that trial (non-strict, a sqlglot crash
        # counts as no table), and auto again if it finds nothing.
        if dial and not ressemble_postgres(sql):
            try:
                tables, fks = analyser_sqlglot(sql, dial, False)
            except Exception:
                tables, fks = {}, []
            if tables:
                return (*normaliser_casse(tables, fks), dial)
        return analyser(sql, 'auto')
    if source.endswith('.mwb'):
        return (*normaliser_casse(*analyser_mwb(source)), 'mysql')
    if source.endswith('.rb'):
        return (*normaliser_casse(*analyser_schema_rb(source)), 'rails')
    if source.endswith(('.mmd', '.mermaid', '.md')):
        return (*normaliser_casse(*analyser_mermaid(source)), 'mermaid')
    if source.endswith('.ts'):
        return (*normaliser_casse(*analyser_drizzle(source)), 'drizzle')
    return analyser(source, dialect)


def comparer(vieux, neuf):
    """Merge an old and a new (tables, fks) into a single model where every
    table, column and FK carries a `diff` status: 'ajoute' (in the new only),
    'supprime' (in the old only), 'modifie' (changed), or none (identical). The
    new definition wins for a changed item; removed items are kept so the page
    can show them struck through. A table present only in the old and one
    present only in the new with the same set of column names are matched as a
    rename (the new one gets `renomme_de`), not a remove+add pair."""
    vt, vf = vieux
    nt, nf = neuf

    # rename detection: pair an old-only table with a new-only table by column
    # overlap. An exact set match wins first; then the best Jaccard overlap
    # above a threshold, so a table renamed AND edited is still caught. Each
    # side is used at most once, best pairs first.
    def signature(t):
        return frozenset(c['nom'] for c in t['cols'])
    news = [c for c in nt if c not in vt]
    olds = [c for c in vt if c not in nt]
    renomme = {}                       # new_key -> old_key
    paires = []                        # (score, new_key, old_key)
    for nk in news:
        sn = signature(nt[nk])
        if len(sn) < 2:
            continue
        for ok in olds:
            so = signature(vt[ok])
            if len(so) < 2:
                continue
            inter = len(sn & so)
            if not inter:
                continue
            jac = inter / len(sn | so)
            # 1.0 (exact) or a strong overlap with ≥2 shared columns
            if jac == 1.0 or (jac >= 0.6 and inter >= 2):
                paires.append((jac, nk, ok))
    pris_new, pris_old = set(), set()
    for jac, nk, ok in sorted(paires, key=lambda p: -p[0]):
        if nk not in pris_new and ok not in pris_old:
            renomme[nk] = ok
            pris_new.add(nk)
            pris_old.add(ok)
    old_renomme = set(renomme.values())

    tables = {}
    for cle in list(nt) + [c for c in vt if c not in nt and c not in old_renomme]:
        nou = nt.get(cle)
        anc = vt.get(cle) or (vt.get(renomme[cle]) if cle in renomme else None)
        base = nou or anc
        t = nouvelle_table(base['schema'], base['nom'], pk=list(base['pk']),
                           comment=base['comment'], colcomments=dict(base['colcomments']))
        if cle in renomme:
            t['diff'] = 'modifie'
            t['renomme_de'] = vt[renomme[cle]]['nom']
        elif nou and not anc:
            t['diff'] = 'ajoute'
        elif anc and not nou:
            t['diff'] = 'supprime'
        acols = {c['nom']: c for c in (anc['cols'] if anc else [])}
        ncols = {c['nom']: c for c in (nou['cols'] if nou else [])}
        change = False
        for nom in list(ncols) + [n for n in acols if n not in ncols]:
            oc, ncc = acols.get(nom), ncols.get(nom)
            col = dict(ncc or oc)
            if ncc and not oc:
                col['diff'] = 'ajoute'
            elif oc and not ncc:
                col['diff'] = 'supprime'
            elif oc != ncc:
                col['diff'] = 'modifie'
                if oc['type'] != ncc['type']:
                    col['avant'] = oc['type']  # previous type: "numeric → bigint"
            change = change or 'diff' in col
            t['cols'].append(col)
        # indexes/unique constraints, matched by name
        aidx = {i['nom']: i for i in (anc['index'] if anc else [])}
        nidx = {i['nom']: i for i in (nou['index'] if nou else [])}
        for nom in list(nidx) + [n for n in aidx if n not in nidx]:
            oi, ni = aidx.get(nom), nidx.get(nom)
            ix = dict(ni or oi)
            if ni and not oi:
                ix['diff'] = 'ajoute'
            elif oi and not ni:
                ix['diff'] = 'supprime'
            elif oi != ni:
                ix['diff'] = 'modifie'
            change = change or 'diff' in ix
            t['index'].append(ix)
        if 'diff' not in t and change:
            t['diff'] = 'modifie'
        tables[cle] = t

    # FK endpoints on a renamed table are translated to the new key so a FK
    # untouched apart from the rename does not show up as removed + added
    inv = {ok: nk for nk, ok in renomme.items()}
    def cle_fk(f, traduit=False):
        de = inv.get(f['de'], f['de']) if traduit else f['de']
        vers = inv.get(f['vers'], f['vers']) if traduit else f['vers']
        return (de, f['col'], vers, f['colcible'])
    anciens = {cle_fk(f, True): f for f in vf}
    nouveaux = {cle_fk(f): f for f in nf}
    fks = []
    for k in list(nouveaux) + [x for x in anciens if x not in nouveaux]:
        f = dict(nouveaux.get(k) or anciens[k])
        if k in nouveaux and k not in anciens:
            f['diff'] = 'ajoute'
        elif k in anciens and k not in nouveaux:
            f['diff'] = 'supprime'
        # point a surviving old FK at the renamed table's new endpoints
        f['de'], f['col'], f['vers'], f['colcible'] = k
        fks.append(f)
    return tables, fks


def resume_diff(tables, fks, baseline=None):
    """A machine-readable summary of a comparer() result, for a caller (like a
    hosting service) that wants change counts and a change list without parsing
    the HTML. English status names: added / removed / changed."""
    trad = {'ajoute': 'added', 'supprime': 'removed', 'modifie': 'changed'}
    ct = {'added': 0, 'removed': 0, 'changed': 0, 'unchanged': 0}
    cc = {'added': 0, 'removed': 0, 'changed': 0}
    cf = {'added': 0, 'removed': 0}
    ci = {'added': 0, 'removed': 0, 'changed': 0}
    liste_tables = []
    for t in tables.values():
        st = trad.get(t.get('diff'), 'unchanged')
        ct[st] += 1
        entree = {'table': f"{t['schema']}.{t['nom']}", 'status': st}
        if t.get('renomme_de'):
            entree['renamed_from'] = t['renomme_de']
        if st == 'changed':  # column-level detail only where the table persists
            cols = []
            for c in t['cols']:
                if not c.get('diff'):
                    continue
                s = trad[c['diff']]
                cc[s] += 1
                d = {'name': c['nom'], 'status': s, 'type': c['type']}
                if 'avant' in c:
                    d['was'] = c['avant']
                cols.append(d)
            entree['columns'] = cols
            idx = [{'name': i['nom'], 'columns': i['cols'], 'unique': i['unique'],
                    'status': trad[i['diff']]}
                   for i in t['index'] if i.get('diff')]
            for i in idx:
                ci[i['status']] += 1
            if idx:
                entree['indexes'] = idx
        if st != 'unchanged':
            liste_tables.append(entree)
    liste_fks = []
    for f in fks:
        if not f.get('diff'):
            continue
        s = trad[f['diff']]
        cf[s] += 1
        liste_fks.append({'from': f['de'], 'column': f['col'], 'to': f['vers'],
                          'to_column': f['colcible'], 'status': s})
    return {'diff': True, 'baseline': baseline,
            'counts': {'tables': ct, 'columns': cc, 'foreign_keys': cf, 'indexes': ci},
            'tables': liste_tables, 'foreign_keys': liste_fks}


def vers_mermaid(tables, fks):
    """Render the model as a Mermaid erDiagram. Pasted in a Markdown file, it
    is rendered natively by GitHub and GitLab — a static diagram (not the
    interactive page). Names and types are sanitised to Mermaid's identifier
    grammar; the interactive page stays the way to explore a big model."""
    # a unique, Mermaid-safe entity name per table (prefix the schema on a
    # cross-schema name clash)
    homonymes = defaultdict(list)
    for cle, t in tables.items():
        homonymes[t['nom']].append(cle)
    noms = {}
    for cle, t in tables.items():
        base = t['nom'] if len(homonymes[t['nom']]) == 1 else f"{t['schema']}_{t['nom']}"
        noms[cle] = re.sub(r'\W', '_', base) or 'table'

    def type_court(s):
        m = re.match(r'\w+', s or '')  # Mermaid wants a single-token type
        return m.group(0) if m else 'text'

    fkcols = defaultdict(set)
    for f in fks:
        fkcols[f['de']].add(f['col'])

    lignes = ['erDiagram']
    for cle, t in tables.items():
        lignes.append(f'    {noms[cle]} {{')
        for c in t['cols']:
            marques = (['PK'] if c['nom'] in t['pk'] else []) + \
                      (['FK'] if c['nom'] in fkcols[cle] else [])
            suffixe = ' ' + ', '.join(marques) if marques else ''
            # a backslash inside an f-string expression is a syntax error before
            # Python 3.12, so build the sanitized name outside the f-string
            nom_col = re.sub(r'\W', '_', c['nom'])
            lignes.append(f'        {type_court(c["type"])} {nom_col}{suffixe}')
        lignes.append('    }')
    vues = set()
    for f in fks:
        if f['de'] not in noms or f['vers'] not in noms:
            continue
        paire = (f['vers'], f['de'])
        if paire in vues:
            continue
        vues.add(paire)
        lignes.append(f'    {noms[f["vers"]]} ||--o{{ {noms[f["de"]]} : ""')
    return '\n'.join(lignes) + '\n'


def vers_dico(tables, fks, titre):
    """A Markdown data dictionary: one section per table with a
    column / type / key row. Pastes into a wiki or a .md (GitHub/GitLab render
    the tables). Same shape as the in-page "export → Markdown"."""
    def cell(s):
        return str(s).replace('|', '\\|')
    fk_par = {}
    for f in fks:
        fk_par.setdefault(f['de'], {})[f['col']] = f['vers']
    lignes = ['# ' + titre, '']
    for cle in sorted(tables):
        t = tables[cle]
        fk = fk_par.get(cle, {})
        lignes += ['## ' + cle, '']
        if t.get('comment'):
            lignes += ['> ' + t['comment'].replace('\n', ' '), '']
        lignes += ['| column | type | key |', '| --- | --- | --- |']
        for c in t['cols']:
            if c['nom'] in t['pk']:
                k = 'PK'
            elif c['nom'] in fk:
                k = 'FK → ' + fk[c['nom']].split('.', 1)[-1]
            else:
                k = ''
            typ = c['type'] + (' NOT NULL' if c['nn'] else '')
            lignes.append(f"| {cell(c['nom'])} | {cell(typ)} | {cell(k)} |")
        lignes.append('')
    return '\n'.join(lignes)


def vers_svg(tables, fks, couleurs):
    """A static SVG snapshot of the diagram, for social/OpenGraph cards: the
    auto-layout positions, the same box sizing as the interactive page, table
    headers colored per schema and their columns. No script, no emoji (so a
    server-side rasteriser renders it cleanly)."""
    def taille(t):
        ncols = len(t['cols'])
        long_ = max([len(t['nom']) + 4] +
                    [len(c['nom']) + len(c['type']) + 3 for c in t['cols']] + [14])
        return max(160, long_ * CHAR_W + 30), HDR_H + ROW_H * ncols
    boxes = {cle: (t['x'], t['y'], *taille(t)) for cle, t in tables.items()}
    if not boxes:
        return '<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>'
    m = 40
    x0 = min(b[0] for b in boxes.values()) - m
    y0 = min(b[1] for b in boxes.values()) - m
    x1 = max(b[0] + b[2] for b in boxes.values()) + m
    y1 = max(b[1] + b[3] for b in boxes.values()) + m
    W, H = x1 - x0, y1 - y0
    p = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W:.0f}" height="{H:.0f}" '
         f'viewBox="{x0:.0f} {y0:.0f} {W:.0f} {H:.0f}" '
         f'font-family="system-ui, -apple-system, sans-serif">',
         f'<rect x="{x0:.0f}" y="{y0:.0f}" width="{W:.0f}" height="{H:.0f}" fill="#f4f4f6"/>']
    for f in fks:
        if f['de'] not in boxes or f['vers'] not in boxes:
            continue
        ax, ay, aw, ah = boxes[f['de']]
        bx, by, bw, bh = boxes[f['vers']]
        cx1, cy1, cx2, cy2 = ax + aw / 2, ay + ah / 2, bx + bw / 2, by + bh / 2
        mx = (cx1 + cx2) / 2
        p.append(f'<path d="M {cx1:.0f} {cy1:.0f} C {mx:.0f} {cy1:.0f}, {mx:.0f} {cy2:.0f}, '
                 f'{cx2:.0f} {cy2:.0f}" stroke="#9aa3ad" stroke-width="1.2" fill="none" opacity=".5"/>')
    for cle, t in tables.items():
        x, y, w, h = boxes[cle]
        coul = echapper(str(couleurs.get(t['schema'], '#cdebc5')))
        p.append(f'<rect x="{x:.0f}" y="{y:.0f}" width="{w:.0f}" height="{h:.0f}" rx="6" '
                 f'fill="#ffffff" stroke="#d5d8dd" stroke-width="1.5"/>')
        p.append(f'<path d="M {x:.0f} {y + 6:.0f} a6 6 0 0 1 6 -6 h {w - 12:.0f} a6 6 0 0 1 6 6 '
                 f'v {HDR_H - 6:.0f} h -{w:.0f} z" fill="{coul}"/>')
        p.append(f'<text x="{x + 10:.0f}" y="{y + 22:.0f}" font-size="13" font-weight="600" '
                 f'fill="#1c1e22">{echapper(t["nom"])}</text>')
        for i, c in enumerate(t['cols']):
            ty = y + HDR_H + ROW_H * i + 15
            p.append(f'<text x="{x + 10:.0f}" y="{ty:.0f}" font-size="12" fill="#1c1e22">'
                     f'{echapper(c["nom"])}<tspan fill="#8b93a0"> {echapper(c["type"])}</tspan></text>')
    p.append('</svg>')
    return '\n'.join(p)


def principal():
    ap = argparse.ArgumentParser(description="interactive HTML explorer for a PostgreSQL data model")
    ap.add_argument('--version', action='version', version=f'mcdview {version_mcdview()}')
    ap.add_argument('sql', nargs='*', metavar='sql|dbm|dbml|mwb|rb|mmd|ts',
                    help='one or more model files (merged into one model); '
                         'omit with --db')
    ap.add_argument('--db', metavar='URL',
                    help='dump a live database schema instead (postgresql://… or '
                         'mysql://…). CLI ONLY — never expose on a public service (SSRF)')
    ap.add_argument('--diff', metavar='BASELINE',
                    help='compare against an older model (any supported format): '
                         'tables/columns/FKs added, removed or changed are colored')
    ap.add_argument('--summary', metavar='FILE',
                    help='with --diff: also write a JSON summary of the changes to FILE')
    ap.add_argument('--diagnose', action='store_true',
                    help='print a JSON diagnosis of the input (status, dialect, '
                         'counts, anomalies) instead of a page; never fails')
    ap.add_argument('--to-mermaid', action='store_true',
                    help='output a Mermaid erDiagram (paste in a .md; GitHub/GitLab '
                         'render it) instead of the HTML page; to -o if given, else stdout')
    ap.add_argument('--to-preview', action='store_true',
                    help='output a static SVG snapshot of the diagram (for a social '
                         'card / OpenGraph image) instead of the HTML page')
    ap.add_argument('--to-dico', action='store_true',
                    help='output a Markdown data dictionary (one section per table, '
                         'column/type/key) instead of the HTML page; to -o if given, '
                         'else stdout')
    ap.add_argument('--lint', action='store_true',
                    help='check the schema against a set of rules (missing PK, '
                         'unindexed FK, naming…) and print JSON violations instead '
                         'of a page; a finer CI gate than --diagnose')
    ap.add_argument('--fail-on', choices=['error', 'warning', 'info'], default=None,
                    metavar='SEVERITY',
                    help='with --lint, exit non-zero when a violation of at least '
                         'this severity is found (error > warning > info)')
    ap.add_argument('--watch', action='store_true',
                    help='regenerate the page whenever the input file changes '
                         '(Ctrl-C to stop); file input only')
    ap.add_argument('-o', '--sortie', help='output HTML file (default: <sql>.html)')
    ap.add_argument('--titre', default=None, help="displayed title (default: file name)")
    ap.add_argument('--dbm', help='pgModeler model to reuse table positions from')
    ap.add_argument('--fk-audit', default=None, metavar='REGEX',
                    help="regex of FK constraint names to tag as audit (hidden by default)")
    ap.add_argument('--lang', default='fr', choices=['fr'] + sorted(TRADUCTIONS),
                    help="language of the page UI (default: fr)")
    ap.add_argument('--dialect', default='auto', choices=DIALECTES,
                    help="input SQL dialect (default: auto; non-PostgreSQL needs sqlglot)")
    ap.add_argument('--home-url', default=None, metavar='URL',
                    help="wrap the header logo in a link to this URL")
    ap.add_argument('--logo', default=None, metavar='FILE',
                    help="replace the header logo (svg/png/jpg…, shown 22×22)")
    ap.add_argument('--credit', default=None, metavar='TEXT',
                    help="attribution badge text, bottom-right; defaults to "
                         "'mcdview' (linking mcdview.dev) unless --no-credit")
    ap.add_argument('--credit-url', default=None, metavar='URL',
                    help="make the --credit badge a link to this URL")
    ap.add_argument('--no-credit', action='store_true',
                    help="do not place the attribution badge")
    args = ap.parse_args()
    if args.summary and not args.diff:
        ap.error('--summary only applies with --diff')

    if args.diagnose:
        diagnostiquer(args, ap)
        return

    if args.lint:
        linter(args, ap)
        return

    generer(args, ap)
    if args.watch:
        if args.db or args.to_mermaid or args.to_preview or args.to_dico or not args.sql:
            ap.error('--watch needs a model file (not --db or --to-mermaid)')
        surveiller(args, ap)


def diagnostiquer(args, ap):
    """Print a JSON diagnosis of the input and exit 0, whatever happens — a
    hosting service calls this alongside generation to decide whether an upload
    is worth reporting (crash / no table / content anomaly), without parsing the
    HTML. One file input (the per-upload case); --db/--diff are not diagnosed."""
    if not args.sql:
        ap.error('--diagnose needs a model file')
    source = args.sql[0]
    diag = {'status': 'ok', 'file': Path(source).name, 'format': Path(source).suffix.lstrip('.') or 'sql',
            'dialect': None, 'tables': 0, 'fks': 0,
            'anomalies': {'empty_tables': 0, 'phantom_columns': 0,
                          'fks_without_target': 0, 'disconnected_tables': 0},
            'error': None, 'mcdview_version': version_mcdview()}
    try:
        tables, fks, dialecte = charger(source, args.dialect)
        diag['dialect'] = dialecte
        if not tables:
            diag['status'] = 'no_table'
        else:
            diag['tables'], diag['fks'] = len(tables), len(fks)
            a = diag['anomalies']
            a['empty_tables'] = sum(1 for t in tables.values() if not t['cols'])
            a['fks_without_target'] = sum(1 for f in fks if not f['colcible'])
            for t in tables.values():
                noms = {c['nom'] for c in t['cols']}
                a['phantom_columns'] += sum(1 for p in t['pk'] if p not in noms)
            for f in fks:
                src = tables.get(f['de'])
                if src and f['col'] and f['col'] not in {c['nom'] for c in src['cols']}:
                    a['phantom_columns'] += 1
            # several tables and not one FK is almost always a parser gap (inline
            # REFERENCES missed, an unsupported dialect…), rarely a real model —
            # a soft flag so the hosting side can surface and sample these
            if diag['tables'] >= 2 and diag['fks'] == 0:
                a['disconnected_tables'] = diag['tables']
            if any(a.values()):
                diag['status'] = 'anomaly'
    except SystemExit as e:          # charger()/converters call sys.exit on failure
        diag['status'] = 'error'
        diag['error'] = str(e)[:500]
    except Exception as e:
        diag['status'] = 'error'
        diag['error'] = f'{type(e).__name__}: {e}'[:500]
    print(json.dumps(diag, ensure_ascii=False, indent=2))


def lint_schema(tables, fks):
    """Rule-based schema checks. Returns a list of violations, each with a rule,
    the table (and column when relevant), a severity and a message. Heuristics,
    not gospel — a stricter, itemised complement to --diagnose's aggregate."""
    viols = []

    def add(rule, table, column, severity, message):
        viols.append({'rule': rule, 'table': table, 'column': column,
                      'severity': severity, 'message': message})

    fk_par_table = defaultdict(list)
    relies = set()
    for f in fks:
        fk_par_table[f['de']].append(f)
        relies.add(f['de'])
        relies.add(f['vers'])
    multi = len(tables) > 1
    for cle, t in sorted(tables.items()):
        nom = f"{t['schema']}.{t['nom']}"
        if not t['cols']:
            add('empty_table', nom, None, 'warning', 'table has no columns')
            continue
        if not t['pk']:
            add('missing_pk', nom, None, 'warning', 'table has no primary key')
        if multi and cle not in relies:
            add('disconnected_table', nom, None, 'info', 'no foreign key in or out')
        if t['nom'] != t['nom'].lower():
            add('naming_case', nom, None, 'info', 'table name is not lower_snake_case')
        # a column is "covered" if it leads a PK or an index (first column)
        couverts = set(t['pk'][:1])
        for ix in t.get('index', []):
            if ix.get('cols'):
                couverts.add(ix['cols'][0])
        for f in fk_par_table[cle]:
            if not f['colcible']:
                add('fk_without_target', nom, f['col'] or None, 'error',
                    f"foreign key to {f['vers']} has no target column")
            elif f['col'] and f['col'] not in couverts:
                add('unindexed_fk', nom, f['col'], 'info',
                    'foreign-key column is not covered by an index')
        for c in t['cols']:
            if c['nom'] != c['nom'].lower():
                add('naming_case', nom, c['nom'], 'info', 'column name is not lower_snake_case')
    return viols


def linter(args, ap):
    """Print JSON schema-lint violations and exit 0, unless --fail-on is set and a
    violation of at least that severity is present (then exit 1) — a CI gate."""
    if not args.sql:
        ap.error('--lint needs a model file')
    source = args.sql[0]
    out = {'file': Path(source).name, 'dialect': None, 'tables': 0, 'fks': 0,
           'violations': [], 'counts': {}, 'error': None,
           'mcdview_version': version_mcdview()}
    try:
        tables, fks, dialecte = charger(source, args.dialect)
        out['dialect'] = dialecte
        out['tables'], out['fks'] = len(tables), len(fks)
        out['violations'] = lint_schema(tables, fks)
        for v in out['violations']:
            out['counts'][v['rule']] = out['counts'].get(v['rule'], 0) + 1
    except SystemExit as e:
        out['error'] = str(e)[:500]
    except Exception as e:
        out['error'] = f'{type(e).__name__}: {e}'[:500]
    print(json.dumps(out, ensure_ascii=False, indent=2))
    if args.fail_on:
        rang = {'info': 1, 'warning': 2, 'error': 3}
        seuil = rang[args.fail_on]
        if any(rang[v['severity']] >= seuil for v in out['violations']):
            sys.exit(1)


def surveiller(args, ap):
    """Regenerate on every change to the input file(s). Polls mtimes — no
    dependency — and swallows a transient parse error so a mid-edit save does
    not stop the loop."""
    import time
    fichiers = list(args.sql) + [f for f in (args.diff, args.dbm) if f]
    print(f'watching {", ".join(fichiers)} (Ctrl-C to stop)…')
    empreinte = {f: os.path.getmtime(f) for f in fichiers if os.path.exists(f)}
    try:
        while True:
            time.sleep(0.5)
            actuel = {f: os.path.getmtime(f) for f in fichiers if os.path.exists(f)}
            if actuel != empreinte:
                empreinte = actuel
                try:
                    generer(args, ap)
                except SystemExit as e:  # a bad mid-edit save: report, keep going
                    print(f'  (skipped: {e})')
    except KeyboardInterrupt:
        print('\nstopped.')


def generer(args, ap):
    if args.db:
        source, dialecte = sql_depuis_db(args.db)
        tables, fks, dialecte = analyser(source, dialecte)
        nom_defaut = re.sub(r'\W+', '_', args.db.rstrip('/').rsplit('/', 1)[-1].split('?')[0]) or 'database'
        sortie_defaut = nom_defaut + '.html'
    else:
        if not args.sql:
            ap.error('provide a model file, or --db URL to read a live database')
        source = args.sql[0]
        nom_defaut = Path(source).stem
        sortie_defaut = str(Path(source).with_suffix('.html'))
        # a single .dbm carries its own table positions: reuse them
        if len(args.sql) == 1 and source.endswith('.dbm') and not args.dbm:
            args.dbm = source
        # several files are merged into one model (a schema split across files).
        # Plain SQL/dialect files are concatenated and parsed together, so a FK
        # pointing from one file to a table in another still resolves; special
        # formats (.dbm/.dbml/…) are parsed each and merged (a cross-file FK to
        # a different file may not resolve).
        speciales = ('.dbm', '.dbml', '.prisma', '.mwb', '.rb',
                     '.mmd', '.mermaid', '.md', '.ts')
        if len(args.sql) == 1:
            tables, fks, dialecte = charger(source, args.dialect)
        elif all(not f.endswith(speciales) for f in args.sql):
            combine = '\n\n'.join(lire_texte(f) for f in args.sql)
            tmp = Path(tempfile.mkdtemp(prefix='mcdview-')) / 'merged.sql'
            tmp.write_text(combine)
            tables, fks, dialecte = analyser(str(tmp), args.dialect)
        else:
            tables, fks, dialecte = {}, [], 'auto'
            vus = set()
            for f in args.sql:
                tt, ff, dd = charger(f, args.dialect)
                tables.update(tt)
                for lien in ff:
                    cle = (lien['de'], lien['col'], lien['vers'], lien['colcible'])
                    if cle not in vus:
                        vus.add(cle)
                        fks.append(lien)
                if dd != 'auto':
                    dialecte = dd
    if not tables:
        sys.exit('no table found: the DDL must contain CREATE TABLE statements'
                 + indice_dialecte(source))

    if args.to_mermaid:
        mmd = vers_mermaid(tables, fks)
        if args.sortie:
            Path(args.sortie).write_text(mmd)
            print(f'{len(tables)} tables, {len(fks)} FKs → {args.sortie} (Mermaid)')
        else:
            sys.stdout.write(mmd)
        return

    if args.to_dico:
        md = vers_dico(tables, fks, args.titre or nom_defaut)
        if args.sortie:
            Path(args.sortie).write_text(md)
            print(f'{len(tables)} tables, {len(fks)} FKs → {args.sortie} (data dictionary)')
        else:
            sys.stdout.write(md)
        return

    if args.diff:
        vieux = charger(args.diff, args.dialect)[:2]
        tables, fks = comparer(vieux, (tables, fks))
        args.dbm = None  # the merged model has removed tables: auto-layout it

    couleurs = {}
    if args.dbm:
        couleurs = positions_dbm(args.dbm, tables)
    if not args.dbm or all(t['x'] == 0 and t['y'] == 0 for t in tables.values()):
        placement_auto(tables, fks)

    if args.to_preview:
        for i, s in enumerate(sorted({t['schema'] for t in tables.values()})):
            couleurs.setdefault(s, PALETTE[i % len(PALETTE)])
        svg = vers_svg(tables, fks, couleurs)
        if args.sortie:
            Path(args.sortie).write_text(svg)
            print(f'{len(tables)} tables, {len(fks)} FKs → {args.sortie} (SVG preview)')
        else:
            sys.stdout.write(svg)
        return

    if args.fk_audit:
        motif = re.compile(args.fk_audit)
        for f in fks:
            f['audit'] = bool(motif.search(f['nom']))

    titre = args.titre or nom_defaut
    sortie = args.sortie or sortie_defaut
    # Attribution stamp: on by default (composer_page defaults it to a discreet
    # "mcdview" linking mcdview.dev); --no-credit turns it off, --credit sets a
    # custom text/url. The official site turns it off for its own branded render.
    credit = None if args.no_credit else args.credit
    Path(sortie).write_text(composer_page(tables, fks, titre, args.lang, couleurs,
                                          dialecte, args.home_url, args.logo,
                                          credit, args.credit_url, bool(args.diff),
                                          tampon=not args.no_credit))
    if args.diff:
        if args.summary:
            resume = resume_diff(tables, fks, args.diff)
            Path(args.summary).write_text(json.dumps(resume, ensure_ascii=False, indent=2))
        nt = [t for t in tables.values() if t.get('diff')]
        cpt = {s: sum(t.get('diff') == s for t in tables.values())
               for s in ('ajoute', 'supprime', 'modifie')}
        print(f'diff vs {args.diff}: {cpt["ajoute"]} tables added, '
              f'{cpt["supprime"]} removed, {cpt["modifie"]} changed'
              f' ({len(nt)} of {len(tables)} touched) → {sortie}')
    else:
        naudit = sum(1 for f in fks if f['audit'])
        print(f'{len(tables)} tables, {len(fks)} FKs'
              + (f' (including {naudit} audit FKs)' if naudit else '') + f' → {sortie}')


if __name__ == '__main__':
    principal()
