"""PostgreSQL de clientes (scripts/pg_clients.py): validación y SQL, sin PostgreSQL real."""
import pytest

from scripts import pg_clients as pg
from scripts.pg_clients import PgError


@pytest.mark.parametrize("name", ["juan_tienda", "a", "u1_db_2", "x" * 63])
def test_ident_valido(name):
    assert pg.ident(name) == f'"{name}"'


@pytest.mark.parametrize("name", [
    "", "1juan", "Juan", "juan-tienda", "juan tienda", 'a"; DROP DATABASE x; --', "a\n", "x" * 64,
    "postgres", "template1", "pg_monitor", "público",
])
def test_ident_rechazado(name):
    with pytest.raises(PgError):
        pg.ident(name)


def test_literal_escapa_comillas():
    assert pg.literal("a'b") == "'a''b'"
    assert pg.literal("x'; DROP ROLE y; --") == "'x''; DROP ROLE y; --'"
    with pytest.raises(PgError):
        pg.literal("a\x00b")


def test_hba_y_conf():
    # El panel entra por el socket como postgres; el resto, siempre con contraseña.
    lines = [l.split() for l in pg.HBA.splitlines() if l and not l.startswith("#")]
    assert lines[0] == ["local", "all", "postgres", "peer"]
    # Por el socket solo entra el usuario del sistema postgres (mapa svqpanel);
    # por TCP, siempre con contraseña.
    assert lines[1] == ["local", "all", "all", "peer", "map=svqpanel"]
    assert all(l[-1] == "scram-sha-256" for l in lines if l[0] == "host")
    assert not any("trust" in l for l in lines)
    ident = [l.split() for l in pg.IDENT.splitlines() if l and not l.startswith("#")]
    # Solo los dos usuarios del sistema que ya administran la instancia usan el mapa
    assert ident == [["svqpanel", "postgres", "all"], ["svqpanel", "root", "all"]]
    assert not any(l[0] == "host" and l[3] not in ("127.0.0.1/32", "::1/128") for l in lines)
    conf = pg._conf(5433)
    assert "listen_addresses = 'localhost'" in conf and "port = 5433" in conf
    assert "log_min_error_statement = 'panic'" in conf      # las contraseñas no van al log


class _Fake:
    """Sustituye a psql: guarda el SQL y simula qué existe."""
    def __init__(self, existing=(), fail_on=None):
        self.sql, self.existing, self.fail_on = [], set(existing), fail_on

    def __call__(self, sql, dbname="postgres", timeout=120):
        self.sql.append(sql)
        if self.fail_on and self.fail_on in sql:
            raise PgError("fallo simulado")
        if sql.startswith("SELECT 1 FROM"):
            return "1" if any(f"'{e}'" in sql for e in self.existing) else ""
        return ""


def test_create_database_sql(monkeypatch):
    fake = _Fake()
    monkeypatch.setattr(pg, "psql", fake)
    pg.create_database("juan_tienda", "juan_tienda", "pa'ss")
    role = next(s for s in fake.sql if s.startswith("CREATE ROLE"))
    assert 'CREATE ROLE "juan_tienda" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION' in role
    assert "CONNECTION LIMIT 20" in role and "PASSWORD 'pa''ss'" in role
    base = next(s for s in fake.sql if s.startswith("CREATE DATABASE"))
    assert 'CREATE DATABASE "juan_tienda" OWNER "juan_tienda"' in base and "TEMPLATE template0" in base
    assert 'REVOKE ALL ON DATABASE "juan_tienda" FROM PUBLIC' in base    # nadie más entra


def test_create_database_no_pisa_existentes(monkeypatch):
    monkeypatch.setattr(pg, "psql", _Fake(existing={"juan_tienda"}))
    with pytest.raises(PgError, match="ya existe"):
        pg.create_database("juan_tienda", "juan_otro", "x")


def test_create_database_limpia_si_falla(monkeypatch):
    fake = _Fake(fail_on="CREATE DATABASE")
    monkeypatch.setattr(pg, "psql", fake)
    with pytest.raises(PgError):
        pg.create_database("juan_tienda", "juan_tienda", "x")
    assert any("DROP ROLE IF EXISTS" in s for s in fake.sql)             # no queda el rol suelto


def test_drop_y_suspension(monkeypatch):
    fake = _Fake()
    monkeypatch.setattr(pg, "psql", fake)
    pg.drop_database("juan_tienda", "juan_tienda")
    assert 'DROP DATABASE IF EXISTS "juan_tienda" WITH (FORCE);' in fake.sql
    assert 'DROP ROLE IF EXISTS "juan_tienda";' in fake.sql
    fake.sql.clear()
    pg.set_login("juan_tienda", False)
    assert 'ALTER ROLE "juan_tienda" NOLOGIN;' in fake.sql
    assert any("pg_terminate_backend" in s for s in fake.sql)            # corta las sesiones abiertas
    fake.sql.clear()
    pg.set_login("juan_tienda", True)
    assert fake.sql == ['ALTER ROLE "juan_tienda" LOGIN;']


def test_nombres_peligrosos_no_llegan_a_psql(monkeypatch):
    fake = _Fake()
    monkeypatch.setattr(pg, "psql", fake)
    for fn, args in ((pg.create_database, ('x"; DROP', "u", "p")), (pg.drop_database, ("postgres", "u")),
                     (pg.set_password, ("pg_admin", "p")), (pg.set_login, ("a b", True))):
        with pytest.raises(PgError):
            fn(*args)
    assert fake.sql == []


def test_sin_instancia(monkeypatch):
    monkeypatch.setattr(pg, "cluster_conf_dir", lambda: None)
    assert pg.enabled() is False and pg.status() == {"enabled": False}
    with pytest.raises(PgError, match="no está activado"):
        pg.psql("SELECT 1;")


def test_limite_del_plan_cuenta_los_dos_motores():
    """total_databases suma MariaDB + PostgreSQL."""
    from api.routes import pg_databases

    class _Q:
        def __init__(self, n):
            self.n = n

        def filter(self, *a, **k):
            return self

        def count(self):
            return self.n

    class _DB:
        def query(self, model):
            return _Q(3 if model.__tablename__ == "client_databases" else 2)

    assert pg_databases.total_databases(_DB(), 7) == 5


# ── Copias y restauración ────────────────────────────────────────────────────
def test_dump_argv(monkeypatch):
    monkeypatch.setattr(pg, "port", lambda: 5433)
    argv = pg.dump_argv("juan_tienda")
    assert argv[:4] == ["runuser", "-u", "postgres", "--"]
    assert "--no-owner" in argv and "--no-acl" in argv and argv[-1] == "juan_tienda"
    with pytest.raises(PgError):
        pg.dump_argv("x; rm -rf /")


def test_restore_exige_base_registrada(monkeypatch):
    monkeypatch.setattr(pg, "psql", _Fake())
    monkeypatch.setattr(pg, "_panel_owner", lambda n: None)
    with pytest.raises(PgError, match="no existe en el panel"):
        pg.restore_from_argv("juan_tienda", ["cat", "/dev/null"])


def test_restore_no_toca_una_base_suspendida(monkeypatch):
    class F(_Fake):
        def __call__(self, sql, dbname="postgres", timeout=120):
            self.sql.append(sql)
            if "pg_get_userbyid" in sql:
                return "juan_tienda"
            if "rolcanlogin" in sql:
                return "f"
            return ""
    fake = F()
    monkeypatch.setattr(pg, "psql", fake)
    with pytest.raises(PgError, match="suspendida"):
        pg.restore_from_argv("juan_tienda", ["cat", "/dev/null"])
    assert not any("DROP DATABASE" in s or "CREATE DATABASE" in s for s in fake.sql)


def test_restore_fallido_conserva_la_base(monkeypatch):
    """Si la carga falla, se borra la temporal y NUNCA se toca la base real."""
    class F(_Fake):
        def __call__(self, sql, dbname="postgres", timeout=120):
            self.sql.append(sql)
            if "pg_get_userbyid" in sql:
                return "juan_tienda"
            if "rolcanlogin" in sql:
                return "t"
            return ""
    fake = F()
    monkeypatch.setattr(pg, "psql", fake)
    monkeypatch.setattr(pg, "ensure_auth", lambda: None)
    monkeypatch.setattr(pg, "port", lambda: 5433)
    # runuser no existe/no puede aquí → la carga falla seguro.
    with pytest.raises(PgError, match="no se han tocado"):
        pg.restore_from_argv("juan_tienda", ["cat", "/dev/null"])
    assert not any('DROP DATABASE IF EXISTS "juan_tienda"' in s for s in fake.sql)
    assert not any("RENAME TO" in s for s in fake.sql)
    assert any("DROP DATABASE IF EXISTS \"svqrestore_" in s for s in fake.sql[2:])


def test_backup_clasico_enruta_por_motor(tmp_path, monkeypatch):
    """{db}.pgsql.sql.zst → PostgreSQL; {db}.sql.zst → MariaDB (como siempre)."""
    from scripts import backup_manager as bm
    mgr = bm.BackupManager.__new__(bm.BackupManager)
    calls = []
    monkeypatch.setattr(pg, "restore_from_argv", lambda name, argv: calls.append((name, argv[0])))
    for fname, decomp in (("juan_tienda.pgsql.sql.zst", "zstd"), ("juan_tienda.pgsql.sql.gz", "gzip")):
        f = tmp_path / fname
        f.write_bytes(b"x")
        ok, log = mgr._restore_database(f)
        assert ok and "PostgreSQL" in log[0]
    assert calls == [("juan_tienda", "zstd"), ("juan_tienda", "gzip")]
    # Un volcado MariaDB NO pasa por PostgreSQL
    calls.clear()
    monkeypatch.setattr(bm, "_mariadb_binary", lambda: None)
    f = tmp_path / "juan_wp.sql.zst"
    f.write_bytes(b"x")
    ok, log = mgr._restore_database(f)
    assert calls == [] and not ok and "mariadb" in log[0].lower()


def test_backup_clasico_dump_pg_delega(monkeypatch, tmp_path):
    from scripts import backup_manager as bm
    mgr = bm.BackupManager.__new__(bm.BackupManager)
    seen = []
    monkeypatch.setattr(mgr, "_dump_pg_database", lambda name, dest: (seen.append(name), (True, []))[1],
                        raising=False)
    assert mgr._dump_database({"db_name": "juan_tienda", "engine": "pgsql"}, str(tmp_path))[0] is True
    assert seen == ["juan_tienda"]


def test_restic_enruta_por_motor(monkeypatch):
    from scripts import restic_manager as rm
    calls = []
    monkeypatch.setattr(pg, "restore_from_argv", lambda name, argv: calls.append((name, argv)))
    log = []
    assert rm._import_database("juan_tienda.pgsql", "/tmp/x/juan_tienda.pgsql.sql", log) is True
    assert calls == [("juan_tienda", ["cat", "/tmp/x/juan_tienda.pgsql.sql"])]


# ── Acceso remoto ────────────────────────────────────────────────────────────
def test_hba_remoto():
    assert pg.hba_content([]) == pg.HBA                       # sin IPs: nada cambia
    h = pg.hba_content([("juan_tienda", "juan_tienda", "203.0.113.7"), ("ana_db", "ana_u", "198.51.100.9")])
    assert h.startswith(pg.HBA)
    extra = [l.split() for l in h[len(pg.HBA):].splitlines() if l and not l.startswith("#")]
    # Cada IP solo en SU base, con SU rol, cifrado y con contraseña; nunca «all» ni rangos.
    assert extra == [["hostssl", "juan_tienda", "juan_tienda", "203.0.113.7/32", "scram-sha-256"],
                     ["hostssl", "ana_db", "ana_u", "198.51.100.9/32", "scram-sha-256"]]


def test_escucha_publica_solo_con_ips():
    assert "listen_addresses = 'localhost'" in pg._conf(5433)
    assert "listen_addresses = '*'" in pg._conf(5433, public=True)


@pytest.mark.parametrize("ip", ["%", "*", "", "0.0.0.0", "0.0.0.0/0", "::/0", "203.0.113.0/24", "::1", "no-es-ip",
                                "203.0.113.7; DROP"])
def test_ip_remota_rechazada(ip):
    from fastapi import HTTPException
    from api.routes.databases import _validate_remote_ip
    with pytest.raises(HTTPException):
        _validate_remote_ip(ip)


def _fw(monkeypatch, listing, entries):
    """Simula nft: devuelve `listing` al listar y guarda el resto de órdenes."""
    calls = []

    def run(cmd, input_text=None, timeout=120):
        if "list" in cmd:
            return 0, listing, ""
        calls.append(cmd[1:])
        return 0, "", ""
    monkeypatch.setattr(pg, "_run", run)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "port", lambda: 5433)
    monkeypatch.setattr(pg.os.path, "exists", lambda p: True)
    changed = pg.sync_firewall(entries)
    return changed, calls


def test_cortafuegos_abre_solo_a_las_ips_autorizadas(monkeypatch):
    changed, calls = _fw(monkeypatch, "table inet svqpanel {\n chain input {\n }\n}", [("d", "u", "203.0.113.7")])
    assert changed and calls == [["insert", "rule", "inet", "svqpanel", "input", "ip", "saddr", "203.0.113.7",
                                  "tcp", "dport", "5433", "accept", "comment", '"svq-pgsql-remote"']]


def test_cortafuegos_quita_revocadas_y_no_toca_reglas_ajenas(monkeypatch):
    listing = ('  ip saddr 203.0.113.7 tcp dport 5433 accept comment "svq-pgsql-remote" # handle 41\n'
               '  ip saddr 198.51.100.9 tcp dport 5433 accept comment "svq-pgsql-remote" # handle 42\n'
               '  ip saddr 203.0.113.7 tcp dport 5433 accept comment "svq-pgsql-remote" # handle 43\n'
               '  tcp dport 22 accept # handle 7\n'
               '  ip saddr 1.2.3.4 tcp dport 3306 accept comment "otra cosa" # handle 9\n')
    changed, calls = _fw(monkeypatch, listing, [("d", "u", "203.0.113.7")])
    deleted = sorted(c[-1] for c in calls if c[0] == "delete")
    assert changed and deleted == ["42", "43"]            # la revocada y la repetida; nunca la 7 ni la 9
    assert not [c for c in calls if c[0] == "insert"]     # la buena ya estaba


def test_cortafuegos_sin_cambios_no_hace_nada(monkeypatch):
    listing = '  ip saddr 203.0.113.7 tcp dport 5433 accept comment "svq-pgsql-remote" # handle 41\n'
    changed, calls = _fw(monkeypatch, listing, [("d", "u", "203.0.113.7")])
    assert not changed and calls == []


def test_cortafuegos_sin_leer_la_bd_no_toca_nada(monkeypatch):
    """Si no se pudo leer la lista de IPs (None), ni se abre ni se cierra nada."""
    listing = '  ip saddr 203.0.113.7 tcp dport 5433 accept comment "svq-pgsql-remote" # handle 41\n'
    monkeypatch.setattr(pg, "remote_entries", lambda: None)
    changed, calls = _fw(monkeypatch, listing, None)
    assert not changed and calls == []


# ── Migrador entre servidores ────────────────────────────────────────────────
VERIFIER = "SCRAM-SHA-256$4096:c2FsdHNhbHRzYWx0$c3RvcmVka2V5c3RvcmVka2V5c3RvcmVk:c2VydmVya2V5c2VydmVya2V5c2VydmVy"


def test_verificador_scram():
    assert pg.is_scram_verifier(VERIFIER)
    for bad in ("", "md5" + "a" * 32, "contraseña normal", VERIFIER + "\n", VERIFIER + "'; DROP ROLE x; --",
                "SCRAM-SHA-256$4096:sal", None):
        assert not pg.is_scram_verifier(bad)


def test_crear_con_verificador_conserva_la_contrasena(monkeypatch):
    """Migración: el rol se crea con el verificador tal cual, sin conocer la contraseña."""
    fake = _Fake()
    monkeypatch.setattr(pg, "psql", fake)
    pg.create_database("marta_tienda", "marta_tienda", VERIFIER, conn_limit=15)
    role = next(s for s in fake.sql if s.startswith("CREATE ROLE"))
    assert f"PASSWORD '{VERIFIER}'" in role and "CONNECTION LIMIT 15" in role


def test_roles_info(monkeypatch):
    def fake(sql, dbname="postgres", timeout=120):
        if "'marta_tienda'" in sql:
            return VERIFIER + "|20|t"
        if "'vieja_md5'" in sql:
            return "md5" + "a" * 32 + "|-1|f"
        return ""
    monkeypatch.setattr(pg, "psql", fake)
    info = pg.roles_info(["marta_tienda", "vieja_md5", "no_existe"])
    assert info == [{"name": "marta_tienda", "password": VERIFIER, "conn_limit": 20, "can_login": True},
                    {"name": "vieja_md5", "password": None, "conn_limit": -1, "can_login": False}]


def test_export_incluye_las_tablas_pg():
    from scripts import svq_export as X
    plan = {(t, c, o) for t, c, o in X.EXPORT_PLAN}
    assert ("client_pg_databases", "user_id", "users") in plan
    assert ("client_pg_remote_hosts", "database_id", "client_pg_databases") in plan
    assert X.NATURAL_KEYS["client_pg_databases"] == "db_name"
    # Sin bases PG no se toca PostgreSQL (servidores sin el componente)
    assert X.export_pgsql({"client_pg_databases": []}, []) == {"port": None, "roles": [], "databases": []}


def test_copia_pg_en_streaming():
    """El volcado sale del ORIGEN por SSH y entra por la restauración segura del destino."""
    from scripts import svq_copy as C
    seen = {}

    def restore(name, argv, timeout=0, source_env=None):
        seen.update(name=name, argv=argv, env=source_env)
    r = C.Remote({"host": "origen.example", "password": "secreta"})
    C.copy_pg_database(r, "marta_tienda", 5433, restore=restore)
    assert seen["name"] == "marta_tienda"
    assert seen["argv"][0] in ("sshpass", "ssh") and "-C" in seen["argv"]
    cmd = seen["argv"][-1]
    assert "runuser -u postgres -- pg_dump -p 5433 --no-owner --no-acl marta_tienda" in cmd
    assert "secreta" not in " ".join(seen["argv"])          # la contraseña SSH va por entorno
    assert seen["env"] and seen["env"].get("SSHPASS") == "secreta"
    for bad in ("x; rm -rf /", "Marta", "a b", "$(id)"):
        with pytest.raises(C.CopyError):
            C.copy_pg_database(r, bad, 5433, restore=restore)

    def falla(name, argv, timeout=0, source_env=None):
        raise pg.PgError("no se han tocado")
    with pytest.raises(C.CopyError, match="marta_tienda"):
        C.copy_pg_database(r, "marta_tienda", 5433, restore=falla)


class _Rep:
    def __init__(self):
        self.oks, self.fails = [], []

    def ok(self, kind, name, note=""):
        self.oks.append((kind, name, note))

    def fail(self, kind, name, err):
        self.fails.append((kind, name, str(err)))


def test_run_copy_copia_las_pg(monkeypatch):
    from scripts import svq_copy as C
    monkeypatch.setattr(C, "copy_home", lambda *a, **k: {"files": 0})
    monkeypatch.setattr(C, "fix_after_copy", lambda *a, **k: None)
    done = []
    rep = _Rep()
    data = {"username": "marta", "pgsql": {"port": 5433},
            "tables": {"domains": [], "mail_domains": [], "client_databases": [],
                       "client_pg_databases": [{"db_name": "marta_tienda", "db_user": "marta_tienda"}]}}
    C.run_copy({"host": "h"}, data, rep, do_verify=False,
               pg_restore=lambda name, argv, timeout=0, source_env=None: done.append(name))
    assert done == ["marta_tienda"] and ("copy-pg", "marta_tienda", "volcado completo") in rep.oks
    # Sin el puerto del origen no se intenta a ciegas
    rep2 = _Rep()
    C.run_copy({"host": "h"}, dict(data, pgsql={}), rep2, do_verify=False,
               pg_restore=lambda *a, **k: done.append("no"))
    assert "no" not in done and rep2.fails and rep2.fails[0][0] == "copy-pg"


# ── Explorador (consultas desde el panel) ────────────────────────────────────
def test_ident_permite_al_panel_abrir_sesion_como_el_rol():
    ident = [l.split() for l in pg.IDENT.splitlines() if l and not l.startswith("#")]
    assert ["svqpanel", "postgres", "all"] in ident and ["svqpanel", "root", "all"] in ident
    assert len(ident) == 2                                   # nadie más


def test_celdas_listas_para_json():
    import datetime, decimal, json
    vals = [None, True, 3, 1.5, float("nan"), b"\x01\xff", "hola", datetime.date(2026, 1, 2),
            decimal.Decimal("1.10"), {"a": 1}, [1, 2]]
    out = [pg._cell(v) for v in vals]
    json.dumps(out)                                          # todo serializable
    assert out[:4] == [None, True, 3, 1.5] and out[4] == "nan"
    assert out[5] == "\\x01ff" and out[7] == "2026-01-02" and out[8] == "1.10"
    assert len(pg._cell("x" * 9000)) == pg.QUERY_MAX_CELL + 1   # recortado


class _Cur:
    def __init__(self, rows=None, cols=None, fail=None):
        self.rows, self.cols, self.fail = rows or [], cols, fail
        self.rowcount, self.statusmessage, self.executed = len(self.rows), "SELECT", None
        self.description = [(c,) for c in cols] if cols else None

    def __enter__(self): return self
    def __exit__(self, *a): return False

    def execute(self, sql, params=None):
        self.executed = (sql, params)
        if self.fail:
            raise self.fail

    def fetchmany(self, n): return self.rows[:n]


class _Conn:
    def __init__(self, cur):
        self.cur, self.closed, self.autocommit = cur, False, False

    def cursor(self): return self.cur
    def close(self): self.closed = True
    def cancel(self): pass


def _con_conexion(monkeypatch, cur):
    conn = _Conn(cur)
    seen = {}
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "_connect", lambda d, r: (seen.update(db=d, role=r), conn)[1])
    return conn, seen


def test_run_query_como_el_rol_y_con_tope_de_filas(monkeypatch):
    cur = _Cur(rows=[(i, "x") for i in range(pg.QUERY_MAX_ROWS + 50)], cols=["id", "v"])
    conn, seen = _con_conexion(monkeypatch, cur)
    res = pg.run_query("juan_tienda", "juan_tienda", "SELECT * FROM t")
    assert seen == {"db": "juan_tienda", "role": "juan_tienda"}      # sesión como el dueño
    assert res["columns"] == ["id", "v"] and len(res["rows"]) == pg.QUERY_MAX_ROWS and res["truncated"]
    assert conn.autocommit is True and conn.closed is True


def test_run_query_devuelve_el_error_de_postgres(monkeypatch):
    import psycopg2
    conn, _ = _con_conexion(monkeypatch, _Cur(fail=psycopg2.ProgrammingError("permission denied for table x")))
    res = pg.run_query("juan_tienda", "juan_tienda", "SELECT 1")
    assert "permission denied" in res["error"] and conn.closed


def test_run_query_valida_antes_de_conectar(monkeypatch):
    called = []
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "_connect", lambda d, r: called.append(1))
    for args in (("postgres", "juan", "SELECT 1"), ("juan_db", "pg_x", "SELECT 1"), ("juan_db", "juan", "   "),
                 ("juan_db", "juan", "SELECT 1\x00"), ("juan_db", "juan", "x" * (pg.QUERY_MAX_SQL + 1))):
        with pytest.raises(PgError):
            pg.run_query(*args)
    assert called == []


def test_filas_de_tabla_entrecomilla_el_nombre(monkeypatch):
    """Un nombre de tabla raro (o malicioso) va como identificador, nunca como SQL."""
    from psycopg2 import sql as pgsql
    cur = _Cur(rows=[(1,)], cols=["id"])
    _con_conexion(monkeypatch, cur)
    pg.table_rows("juan_tienda", "juan_tienda", "public", 't"; DROP TABLE x; --', offset=-5, limit=99999)
    q, params = cur.executed
    assert isinstance(q, pgsql.Composed)
    idents = [p for p in q.seq if isinstance(p, pgsql.Identifier)]
    assert [i.strings for i in idents] == [("public",), ('t"; DROP TABLE x; --',)]
    assert params == (pg.QUERY_MAX_ROWS, 0)                  # límites saneados
