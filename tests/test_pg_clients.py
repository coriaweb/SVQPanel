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
    assert all(l[-1] == "scram-sha-256" for l in lines[1:])
    assert not any("trust" in l for l in lines)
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
