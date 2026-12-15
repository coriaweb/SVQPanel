"""Tamaño del dataset InnoDB: primero mysql.innodb_table_stats (rápido) y solo
si falla information_schema (lento con miles de tablas)."""

from types import SimpleNamespace

from scripts import mysql_tuner as mt


def _tuner(monkeypatch, answers):
    calls = []

    def fake_run(cmd, **kw):
        sql = cmd[-1]
        calls.append(sql)
        rc, out = answers["fast" if "innodb_table_stats" in sql else "slow"]
        return SimpleNamespace(returncode=rc, stdout=out, stderr="")

    monkeypatch.setattr(mt.subprocess, "run", fake_run)
    t = mt.MySQLTuner("localhost", "u", "p")
    monkeypatch.setattr(t, "_binary", lambda: "/usr/bin/mariadb")
    return t, calls


def test_usa_las_estadisticas_persistentes(monkeypatch):
    t, calls = _tuner(monkeypatch, {"fast": (0, "3489202176\n"), "slow": (0, "1\n")})
    assert t.get_innodb_dataset_bytes() == 3489202176
    assert len(calls) == 1 and "innodb_table_stats" in calls[0]


def test_sin_permiso_cae_a_information_schema(monkeypatch):
    t, calls = _tuner(monkeypatch, {"fast": (1, ""), "slow": (0, "123\n")})
    assert t.get_innodb_dataset_bytes() == 123
    assert "information_schema" in calls[1]


def test_nada_disponible_devuelve_cero(monkeypatch):
    t, _ = _tuner(monkeypatch, {"fast": (1, ""), "slow": (1, "")})
    assert t.get_innodb_dataset_bytes() == 0
