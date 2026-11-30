#!/usr/bin/env python3
"""Non-PostgreSQL dialects through the optional sqlglot backend.

Checks that committed MySQL and SQLite fixtures parse to the expected tables,
FKs and primary keys, and that a page is produced. Skips (exit 0) when sqlglot
is not installed, since it is an optional dependency; CI installs it.
"""
import importlib.util
import sys
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('mcdview', RACINE / 'mcdview.py')
mcdview = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mcdview)

# fichier : (dialecte, tables, fks, {table: pk}, {fk cols → nom attendu})
CAS = {
    'dialectes/boutique.mysql.sql': ('auto', 3, 2, {
        'public.client': ['id'], 'public.commande': ['id'], 'public.ligne': ['id']}, {}),
    # real `mysqldump --no-data` output: backtick quoting, named inline
    # CONSTRAINT FKs, composite PK. Locks the FK-name recovery on the sqlglot
    # path (the exact SQL a `--db mysql://…` dump feeds the parser).
    'dialectes/boutique.mariadb.sql': ('auto', 3, 2, {
        'public.client': ['id'], 'public.commande': ['id'],
        'public.ligne': ['commande_id', 'produit']},
        {'client_id': 'fk_cmd_client', 'commande_id': 'fk_ligne_cmd'}),
    'dialectes/notes.sqlite.sql': ('auto', 4, 3, {
        'public.note_etiquette': ['note_id', 'etiquette_id']}, {}),
    'dialectes/ventes.tsql.sql': ('auto', 2, 1, {
        'dbo.Customer': ['CustomerID'], 'dbo.Order': ['OrderID']}, {}),
}


def principal():
    try:
        import sqlglot  # noqa: F401
    except ImportError:
        print('sqlglot absent: dialects test skipped (optional dependency)')
        return
    echecs = []
    for rel, (dialecte, nt, nf, pks, noms_fk) in CAS.items():
        chemin = RACINE / 'tests' / rel
        tables, fks, _ = mcdview.analyser(str(chemin), dialecte)
        if len(tables) != nt:
            echecs.append(f'{rel}: {len(tables)} tables != {nt}')
        if len(fks) != nf:
            echecs.append(f'{rel}: {len(fks)} FKs != {nf}')
        for col, nom in noms_fk.items():
            trouve = next((f['nom'] for f in fks if f['col'] == col), None)
            if trouve != nom:
                echecs.append(f'{rel}: FK {col} nom = {trouve!r} != {nom!r}')
        for cle, pk in pks.items():
            if cle not in tables:
                echecs.append(f'{rel}: table {cle} absente')
            elif tables[cle]['pk'] != pk:
                echecs.append(f'{rel}: PK {cle} = {tables[cle]["pk"]} != {pk}')
        if tables:
            mcdview.placement_auto(tables, fks)
            html = mcdview.composer_page(tables, fks, 'x', 'en')
            if '__DONNEES__' in html:
                echecs.append(f'{rel}: page non produite')
        print(f'{"FAIL" if any(rel in e for e in echecs) else "ok  "} {rel}: '
              f'{len(tables)} tables, {len(fks)} FKs')
    # indexes on the sqlglot path (single-line DDL falls here too): CREATE
    # [UNIQUE] INDEX, ALTER ADD CONSTRAINT UNIQUE, inline UNIQUE
    import tempfile
    from pathlib import Path
    ddl = ("CREATE TABLE client (id serial PRIMARY KEY, email text, ville text);\n"
           "CREATE UNIQUE INDEX client_email_idx ON client (email);\n"
           "CREATE INDEX client_ville_idx ON client (ville);\n")
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / 'x.sql'
        p.write_text(ddl)
        tables, _, _ = mcdview.analyser(str(p), 'auto')
    idx = {i['nom']: i for i in tables['public.client']['index']}
    if idx.get('client_email_idx', {}).get('unique') is not True:
        echecs.append(f'sqlglot index: UNIQUE non capté ({list(idx)})')
    if idx.get('client_ville_idx', {}).get('unique') is not False:
        echecs.append(f'sqlglot index: index non-unique non capté ({list(idx)})')

    # indexes declared in the body: MySQL KEY / INDEX (mysqldump writes one per
    # FK) and column-level UNIQUE, which --lint must count as covering the FK
    for dial, ddl in (
            ('mysql', "CREATE TABLE u (`id` int PRIMARY KEY);\n"
                      "CREATE TABLE b (`id` int PRIMARY KEY, `u_id` int UNIQUE, `v_id` int,"
                      " KEY `b_v` (`v_id`), UNIQUE KEY `b_uk` (`v_id`, `id`),"
                      " FOREIGN KEY (`u_id`) REFERENCES u (`id`),"
                      " FOREIGN KEY (`v_id`) REFERENCES u (`id`));"),
            ('sqlite', "CREATE TABLE u (id INTEGER PRIMARY KEY);\n"
                       "CREATE TABLE b (id INTEGER PRIMARY KEY, u_id INTEGER UNIQUE REFERENCES u(id),"
                       " v_id INTEGER REFERENCES u(id), CONSTRAINT b_v UNIQUE (v_id));")):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'x.sql'
            p.write_text(ddl)
            tables, fks, _ = mcdview.analyser(str(p), dial)
        ix = {(tuple(i['cols']), i['unique']) for i in tables['public.b']['index']}
        attendu = {(('u_id',), True), (('v_id',), dial == 'sqlite')}
        signales = [v['column'] for v in mcdview.lint_schema(tables, fks) if v['rule'] == 'unindexed_fk']
        if not attendu <= ix or signales:
            echecs.append(f'{dial} body indexes: {sorted(ix)}, unindexed_fk={signales}')

    # MySQL without backticks, CREATE TABLE in upper case on some tables only:
    # the PostgreSQL regex parser (upper case only) used to win and drop every
    # lower-case table. AUTO_INCREMENT / ENGINE= mark it as MySQL
    mixte = ("CREATE TABLE llx_axis (\n  rowid integer AUTO_INCREMENT PRIMARY KEY,\n"
             "  label varchar(255) NOT NULL,\n"
             "  tms timestamp DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP\n) ENGINE=innodb;\n"
             "create table llx_account\n(\n  rowid integer AUTO_INCREMENT PRIMARY KEY,\n"
             "  fk_axis integer NULL\n) ENGINE=innodb;\n"
             "ALTER TABLE llx_account ADD COLUMN note varchar(32) NULL;\n"
             "ALTER TABLE llx_account ADD CONSTRAINT fk_account_axis FOREIGN KEY (fk_axis)"
             " REFERENCES llx_axis (rowid);\n")
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / 'mixte.sql'
        p.write_text(mixte)
        tables, fks, dial = mcdview.analyser(str(p), 'auto')
        p.write_text(mixte.split('create table')[0])
        _, _, dial_seul = mcdview.analyser(str(p), 'auto')
    compte = tables.get('public.llx_account', {}).get('cols', [])
    nn = {c['nom']: c['nn'] for c in compte}
    if (dial, len(tables), len(fks)) != ('mysql', 2, 1) or dial_seul != 'mysql':
        echecs.append(f'MySQL mixed case: {dial} {len(tables)} tables {len(fks)} FKs, '
                      f'single upper-case table -> {dial_seul}')
    # ALTER TABLE ADD COLUMN is read on the sqlglot path, and an explicit NULL
    # is not NOT NULL (sqlglot models it as a NotNull constraint with allow_null)
    if nn != {'rowid': False, 'fk_axis': False, 'note': False}:
        echecs.append(f'MySQL ADD COLUMN / NULL: {nn}')

    # mixed case with no MySQL marker at all: the lower-case head alone sends
    # auto to sqlglot, which reads both tables. A PostgreSQL file whose only
    # odd head sits in a comment ties and keeps the regex parser's reading
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / 'casse.sql'
        p.write_text('create table a (id integer primary key);\n'
                     'CREATE TABLE b (id integer primary key);\n')
        tables, _, dial = mcdview.analyser(str(p), 'auto')
        p.write_text('-- create table notes: see below\n'
                     'CREATE TABLE a (\n    id integer NOT NULL,\n    b_id integer\n);\n'
                     'CREATE TABLE b (\n    id integer NOT NULL\n);\n'
                     'ALTER TABLE ONLY b ADD CONSTRAINT b_pkey PRIMARY KEY (id);\n'
                     'ALTER TABLE ONLY a ADD CONSTRAINT a_b FOREIGN KEY (b_id) REFERENCES b(id);\n')
        _, _, dial_pg = mcdview.analyser(str(p), 'auto')
    if sorted(tables) != ['public.a', 'public.b'] or dial_pg != 'postgresql':
        echecs.append(f'mixed case, no marker: {sorted(tables)} via {dial}; '
                      f'PostgreSQL with a commented lower-case head -> {dial_pg}')

    # MySQL spatial types: sqlglot's MySQL dialect rejects all but GEOMETRY,
    # and SRID, which used to drop the whole table (Dolibarr's llx_socpeople).
    # The type must come back as written; a POINT(…) default and a column
    # named `point` are left alone. mariadb is read as MySQL
    spatial = ("create table lieux (\n  rowid integer AUTO_INCREMENT PRIMARY KEY,\n"
               "  `point` int DEFAULT NULL,\n  geopoint point DEFAULT NULL,\n"
               "  pos POINT NOT NULL SRID 4326, zone polygon,\n"
               "  centre point NOT NULL DEFAULT (POINT(0, 0)),\n"
               "  SPATIAL KEY sp (pos)\n) ENGINE=innodb;\n"
               "ALTER TABLE lieux ADD COLUMN trace LineString NULL;\n")
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / 'spatial.sql'
        p.write_text(spatial)
        res = {d: mcdview.analyser(str(p), d) for d in ('auto', 'mysql', 'mariadb')}
    attendu = [('rowid', 'int'), ('point', 'int'), ('geopoint', 'point'), ('pos', 'point'),
               ('zone', 'polygon'), ('centre', 'point'), ('trace', 'linestring')]
    for d, (tables, _, dial) in res.items():
        cols = [(c['nom'], c['type']) for c in tables.get('public.lieux', {}).get('cols', [])]
        if cols != attendu:
            echecs.append(f'MySQL spatial types ({d} -> {dial}): {cols}')

    # SQLite keeps the declared type: sqlglot's sqlite rendering gave the
    # affinity (VARCHAR(255) -> text(255), DECIMAL -> real) and its neutral one
    # still normalizes (INT8 -> tinyint). A column may also have no type at all
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / 'types.sqlite.sql'
        p.write_text('CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT,\n'
                     '  nom VARCHAR(255) NOT NULL, prix DECIMAL(10,2), ok BOOLEAN,\n'
                     '  "q nom" NVARCHAR (20) COLLATE NOCASE, i8 INT8,\n'
                     '  dp DOUBLE PRECISION DEFAULT 0, sanstype, fin);\n'
                     "ALTER TABLE t ADD COLUMN code CHAR(3) DEFAULT 'x';\n")
        tables, _, dial = mcdview.analyser(str(p), 'auto')
    types = [(c['nom'], c['type']) for c in tables.get('public.t', {}).get('cols', [])]
    attendu = [('id', 'integer'), ('nom', 'varchar(255)'), ('prix', 'decimal(10,2)'),
               ('ok', 'boolean'), ('q nom', 'nvarchar(20)'), ('i8', 'int8'),
               ('dp', 'double precision'), ('sanstype', ''), ('fin', ''), ('code', 'char(3)')]
    if dial != 'sqlite' or types != attendu:
        echecs.append(f'SQLite declared types ({dial}): {types}')

    # SQLite's conflict clause made sqlglot drop the whole table to a Command
    conflit = ('CREATE TABLE s (\n  "id" INTEGER NOT NULL PRIMARY KEY ON CONFLICT FAIL,\n'
               '  "v" TEXT NOT NULL UNIQUE ON CONFLICT ABORT\n);\n'
               'CREATE TABLE r (\n  "id" INTEGER PRIMARY KEY AUTOINCREMENT,\n'
               '  "s_id" INTEGER NOT NULL ON CONFLICT REPLACE REFERENCES s (id)\n);\n')
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / 'conflit.sql'
        p.write_text(conflit)
        tables, fks, dial = mcdview.analyser(str(p), 'sqlite')
    cols = {k: [c['nom'] for c in t['cols']] for k, t in tables.items()}
    if (cols != {'public.s': ['id', 'v'], 'public.r': ['id', 's_id']} or len(fks) != 1
            or tables['public.s']['pk'] != ['id']):
        echecs.append(f'SQLite ON CONFLICT: {cols}, {len(fks)} FK, pk {tables.get("public.s", {}).get("pk")}')

    # a full-text table: sqlglot cannot parse its arguments and left it empty;
    # an argument that sets an option is no column
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / 'fts.sql'
        p.write_text('CREATE TABLE docs (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT);\n'
                     'CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(\n  title,\n'
                     '  "body" UNINDEXED,\n  content=\'docs\',\n  tokenize="trigram case_sensitive 0"\n);\n')
        tables, _, dial = mcdview.analyser(str(p), 'sqlite')
    cols = [(c['nom'], c['type']) for c in tables.get('public.docs_fts', {}).get('cols', [])]
    if cols != [('title', ''), ('body', '')]:
        echecs.append(f'SQLite FTS5 columns: {cols}')

    # a file the native parser reads although it is another dialect keeps
    # its tables and gets its own label; a PostgreSQL file that names a
    # foreign type in a comment, a string or its own domain stays postgresql
    cas = {
        'oracle': 'CREATE TABLE emp (\n  id NUMBER(10) NOT NULL,\n  nom VARCHAR2(50),\n'
                  '  CONSTRAINT emp_pk PRIMARY KEY (id)\n);\n/\n',
        'oracle ': 'CREATE TABLE a (\n  id integer\n);\nCREATE OR REPLACE PROCEDURE p IS\n'
                   '  PRAGMA AUTONOMOUS_TRANSACTION;\nBEGIN NULL; END;\n',
        'tsql': 'CREATE TABLE client (\n  id UNIQUEIDENTIFIER NOT NULL,\n  nom NVARCHAR(MAX)\n);\nGO\n',
        'sqlite': 'PRAGMA foreign_keys = ON;\nCREATE TABLE note (\n  id INTEGER PRIMARY KEY,\n  txt TEXT\n);\n',
        'mysql': 'CREATE TABLE log (\n  id integer NOT NULL,\n  quand DATETIME,\n  n TINYINT\n);\n',
        'tsql  ': 'CREATE TABLE c (\n  id INT IDENTITY(1,1) NOT NULL,\n  nom VARCHAR(50)\n);\n',
        'sqlite ': "CREATE TABLE n (\n  id integer NOT NULL,\n  cree TEXT DEFAULT (datetime('now'))\n);\n",
        'postgresql': "CREATE DOMAIN number AS numeric(10);\n/* old schema: nom VARCHAR2(50)\n/\n*/\n"
                      "-- keys stay unique (no INSERT OR IGNORE)\nCOMMENT ON SCHEMA public IS '\nGO\n';\n"
                      "CREATE TABLE public.p (\n  id number NOT NULL,\n  -- was NVARCHAR(MAX)\n"
                      "  note text DEFAULT 'VARCHAR2',\n  prix money,\n  drapeau bit(1),\n"
                      "  n bigint GENERATED ALWAYS AS IDENTITY (START WITH 1 INCREMENT BY 1)\n);\n",
    }
    for attendu, ddl in cas.items():
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'm.sql'
            p.write_text(ddl)
            tables, _, dial = mcdview.analyser(str(p), 'auto')
        if dial != attendu.strip() or not tables:
            echecs.append(f'dialect label: {dial} for the {attendu.strip()!r} case, {len(tables)} tables')

    # type names of several words from SQLite's documentation: sqlglot cannot
    # parse them and dropped the table; a literal saying the same is left alone
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / 'doc.sqlite.sql'
        p.write_text('CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT,\n'
                     '  a UNSIGNED BIG INT NOT NULL,\n  b VARYING CHARACTER(255),\n'
                     "  c NATIVE  CHARACTER(70),\n  d varchar(9) DEFAULT 'x NATIVE CHARACTER y');\n")
        tables, _, dial = mcdview.analyser(str(p), 'auto')
    cols = [(c['nom'], c['type'], c['defaut']) for c in tables.get('public.t', {}).get('cols', [])]
    if dial != 'sqlite' or cols != [('id', 'integer', ''), ('a', 'unsigned big int', ''),
                                    ('b', 'varying character(255)', ''), ('c', 'native character(70)', ''),
                                    ('d', 'varchar(9)', "'x NATIVE CHARACTER y'")]:
        echecs.append(f'SQLite type names of several words ({dial}): {cols}')

    # a MySQL `KEY name (cols)` in a file read as SQLite: sqlglot's SQLite
    # grammar takes it for a column named KEY; it is an index. A real column
    # named key stays a column
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / 'index.sqlite.sql'
        p.write_text('CREATE TABLE produit (\n  id INTEGER PRIMARY KEY AUTOINCREMENT,\n'
                     '  key TEXT,\n  sku varchar(20),\n  INDEX idx_sku(sku),\n'
                     '  KEY idx_k (key(10), id DESC)\n);\n')
        tables, _, dial = mcdview.analyser(str(p), 'auto')
    produit = tables.get('public.produit', {})
    cols = [c['nom'] for c in produit.get('cols', [])]
    ix = sorted((i['nom'], tuple(i['cols'])) for i in produit.get('index', []))
    if dial != 'sqlite' or cols != ['id', 'key', 'sku'] or ix != [('idx_k', ('key', 'id')), ('idx_sku', ('sku',))]:
        echecs.append(f'SQLite KEY lines ({dial}): cols={cols}, index={ix}')

    # phpMyAdmin exports add the PK and indexes afterwards, several ADD in one
    # ALTER (sqlglot cannot parse it and keeps a raw Command)
    pma = ("CREATE TABLE `u` (`id` int NOT NULL);\n"
           "CREATE TABLE `b` (`id` int NOT NULL, `u_id` int NOT NULL, `nom` varchar(191) NOT NULL);\n"
           "ALTER TABLE `u`\n  ADD PRIMARY KEY (`id`);\n"
           "ALTER TABLE `b`\n  ADD PRIMARY KEY (`id`),\n  ADD UNIQUE KEY `b_nom` (`nom`(100)),\n"
           "  ADD KEY `b_u_fk` (`u_id`);\n"
           "ALTER TABLE `b`\n  ADD CONSTRAINT `b_u_fk` FOREIGN KEY (`u_id`) REFERENCES `u` (`id`);\n")
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / 'pma.sql'
        p.write_text(pma)
        tables, fks, _ = mcdview.analyser(str(p), 'mysql')
    b = tables.get('public.b', {})
    ix = {(i['nom'], tuple(i['cols']), i['unique']) for i in b.get('index', [])}
    regles = [v['rule'] for v in mcdview.lint_schema(tables, fks)]
    if (b.get('pk') != ['id'] or tables['public.u']['pk'] != ['id']
            or ix != {('b_nom', ('nom',), True), ('b_u_fk', ('u_id',), False)}
            or 'missing_pk' in regles or 'unindexed_fk' in regles):
        echecs.append(f"phpMyAdmin ALTER: pk={b.get('pk')}, index={sorted(ix)}, lint={regles}")

    # flair: a stray `name[key] word` inside a MySQL COMMENT string must not turn
    # a backquoted dump into SQL Server; a real bracket-quoted DDL stays tsql
    melange = ("CREATE TABLE `t` (\n  `lang` char(10) COMMENT 'see CFG[language] array',\n"
               "  `a` int, `b` int, `c` int\n);")
    if mcdview.flairer_dialecte(None, melange) != 'mysql':
        echecs.append(f'flair: MySQL with a stray [x] y -> {mcdview.flairer_dialecte(None, melange)}')
    tsql = 'CREATE TABLE [dbo].[t] (\n [id] int NOT NULL,\n [nom] nvarchar(50)\n);'
    if mcdview.flairer_dialecte(None, tsql) != 'tsql':
        echecs.append(f'flair: bracket-quoted DDL -> {mcdview.flairer_dialecte(None, tsql)}')

    # auto on a MySQL file over the sampling threshold: whatever statement the
    # threshold cuts through, every table must come back, as MySQL, with its
    # types intact. (The old 25 KB prefix pick, cut mid-statement, could choose
    # sqlite here and rewrite VARCHAR(191) to text(191).)
    def ddl_prisma(pad):
        b = ['-- ' + 'x' * pad]
        for i in range(110):
            b.append(f"-- CreateTable\nCREATE TABLE `t{i}` (\n    `id` INTEGER NOT NULL AUTO_INCREMENT,\n"
                     f"    `name` VARCHAR(191) NOT NULL,\n    `flag` BOOLEAN NOT NULL DEFAULT false,\n"
                     f"    `created_at` DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),\n"
                     f"    PRIMARY KEY (`id`)\n) DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;\n")
        return '\n'.join(b)
    with tempfile.TemporaryDirectory() as td:
        for pad in range(0, 400, 20):
            p = Path(td) / f'gros{pad}.sql'
            p.write_text(ddl_prisma(pad))
            tables, _, dial = mcdview.analyser(str(p), 'auto')
            typ = tables.get('public.t0', {}).get('cols', [{}, {}])[1].get('type')
            if (dial, len(tables), typ) != ('mysql', 110, 'varchar(191)'):
                echecs.append(f'auto > seuil (coupe décalée de {pad}) : {dial}, '
                              f'{len(tables)} tables, name {typ!r} (attendu mysql, 110, varchar(191))')

    if echecs:
        print('\nÉCHECS dialectes :')
        for e in echecs:
            print('  !', e)
        sys.exit(1)
    print('\ndialectes : MySQL/SQLite + index + flair + choix auto > 25 Ko (chemin sqlglot) OK')


if __name__ == '__main__':
    principal()
