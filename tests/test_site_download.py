"""«Descargar sitio» en segundo plano: prepara el .tar.gz en un hilo y lo entrega
solo con el token del trabajo."""

import tarfile
import time

import pytest

from scripts import site_download as sd


@pytest.fixture(autouse=True)
def _dir(tmp_path, monkeypatch):
    monkeypatch.setattr(sd, "SITE_DL_DIR", str(tmp_path / "dl"))
    monkeypatch.setattr(sd, "FREE_MARGIN_BYTES", 0)
    sd._jobs.clear()
    yield
    sd._jobs.clear()


def _wait(job_id, domain_id):
    for _ in range(200):
        j = sd.get(job_id, domain_id)
        if j["state"] != "running":
            return j
        time.sleep(0.05)
    raise AssertionError("el trabajo no terminó")


def _site(tmp_path):
    root = tmp_path / "ej.test"
    (root / "public_html").mkdir(parents=True)
    (root / "public_html" / "index.php").write_text("<?php echo 1;")
    return root


def test_prepara_y_entrega_con_token(tmp_path):
    root = _site(tmp_path)
    job = sd.start(7, "ej.test", str(root), user_id=1)
    j = _wait(job["id"], 7)
    assert j["state"] == "ready" and j["done_bytes"] == j["total_bytes"] > 0
    pub = sd.public(j)
    assert "path" not in pub and pub["token"]
    assert sd.by_token(job["id"], "malo") is None
    got = sd.by_token(job["id"], pub["token"])
    with tarfile.open(got["path"]) as t:
        assert "ej.test/public_html/index.php" in t.getnames()


def test_otro_dominio_no_ve_el_trabajo(tmp_path):
    job = sd.start(7, "ej.test", str(_site(tmp_path)), user_id=1)
    _wait(job["id"], 7)
    assert sd.get(job["id"], 8) is None


def test_sin_espacio_da_error_y_no_deja_archivo(tmp_path, monkeypatch):
    monkeypatch.setattr(sd, "FREE_MARGIN_BYTES", 1 << 60)
    job = sd.start(7, "ej.test", str(_site(tmp_path)), user_id=1)
    j = _wait(job["id"], 7)
    assert j["state"] == "error" and "espacio" in j["error"]
    assert sd.by_token(job["id"], "x") is None
    assert not (tmp_path / "dl" / f"{job['id']}.tar.gz").exists()


def test_caducado_se_borra(tmp_path, monkeypatch):
    job = sd.start(7, "ej.test", str(_site(tmp_path)), user_id=1)
    j = _wait(job["id"], 7)
    j["finished_at"] -= sd.TTL_SECONDS + 1
    sd.sweep()
    assert sd.get(job["id"], 7) is None
    assert list((tmp_path / "dl").iterdir()) == []
