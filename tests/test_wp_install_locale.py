"""install_wordpress: si wordpress.org no tiene aún el paquete traducido, se
descarga en inglés y se traduce después, sin crear la BD antes de tiempo."""

from scripts import app_installer as ai


def _setup(monkeypatch, tmp_path, download_results):
    calls, sql = [], []
    results = iter(download_results)

    def fake_run(cmd, as_user=None, timeout=None, **kw):
        calls.append(cmd)
        if cmd[1:3] == ["core", "download"]:
            return next(results)
        return 0, "", ""

    monkeypatch.setattr(ai, "_run", fake_run)
    monkeypatch.setattr(ai, "ensure_wp_cli", lambda: True)
    monkeypatch.setattr(ai, "_chown_tree", lambda *a, **k: None)
    return ai.AppInstaller(sql.append), calls, sql


def test_locale_sin_paquete_cae_a_ingles_y_traduce(monkeypatch, tmp_path):
    inst, calls, sql = _setup(monkeypatch, tmp_path, [
        (1, "", "Error: The requested locale (es_ES) was not found."),
        (0, "", ""),
    ])
    res = inst.install_wordpress("ej.test", "pepe", str(tmp_path),
                                 "admin", "x" * 12, "a@b.test", "es_ES")
    downloads = [c for c in calls if c[1:3] == ["core", "download"]]
    assert len(downloads) == 2
    assert not any(a.startswith("--locale") for a in downloads[1])
    assert any(c[1:4] == ["language", "core", "install"] and "es_ES" in c for c in calls)
    assert res["locale"] == "es_ES" and sql


def test_descarga_fallida_no_crea_bd(monkeypatch, tmp_path):
    inst, calls, sql = _setup(monkeypatch, tmp_path, [(1, "", "Error: sin red")])
    try:
        inst.install_wordpress("ej.test", "pepe", str(tmp_path),
                               "admin", "x" * 12, "a@b.test", "es_ES")
    except RuntimeError:
        pass
    else:
        raise AssertionError("debía fallar")
    assert sql == []
