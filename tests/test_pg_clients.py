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
    assert ident == [["svqpanel", "postgres", "all"]]       # nadie más que postgres usa el mapa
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
