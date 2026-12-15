"""Las apps se instalan con la URL que sirve nginx (dominio canónico).

Con canonical "www" nginx redirige dominio.com → www.dominio.com; si WordPress
quedaba con https://dominio.com redirigía de vuelta y la web entraba en bucle
(liberadictsevilla.es, dic 2026)."""

import inspect

from scripts import app_installer as ai


def test_public_url_respeta_el_canonico():
    assert ai.public_url("ej.test", "www") == "https://www.ej.test"
    assert ai.public_url("ej.test", "non-www") == "https://ej.test"
    assert ai.public_url("ej.test", "none") == "https://ej.test"
    # Los subdominios no llevan redirección canónica en el vhost
    assert ai.public_url("blog.ej.test", "www", is_subdomain=True) == "https://blog.ej.test"
    assert ai.public_url("www.ej.test", "www") == "https://www.ej.test"


def test_wordpress_se_instala_con_la_url_canonica(monkeypatch, tmp_path):
    calls = []

    def fake_run(cmd, as_user=None, timeout=None, **kw):
        calls.append(cmd)
        return 0, "", ""

    monkeypatch.setattr(ai, "_run", fake_run)
    monkeypatch.setattr(ai, "ensure_wp_cli", lambda: True)
    monkeypatch.setattr(ai, "_chown_tree", lambda *a, **k: None)
    res = ai.AppInstaller(lambda sql: None).install_wordpress(
        "ej.test", "pepe", str(tmp_path), "admin", "x" * 12, "a@b.test",
        "es_ES", url="https://www.ej.test")
    install = next(c for c in calls if c[1:3] == ["core", "install"])
    assert "--url=https://www.ej.test" in install
    assert res["admin_url"] == "https://www.ej.test/wp-admin"


def test_todas_las_apps_aceptan_url():
    for name in ("install_wordpress", "install_laravel",
                 "install_nextcloud", "install_prestashop"):
        assert "url" in inspect.signature(getattr(ai.AppInstaller, name)).parameters, name


def test_el_endpoint_pasa_la_url_canonica():
    from api.routes import domains
    src = inspect.getsource(domains.install_app)
    assert "public_url(" in src
    assert src.count("url=site_url") == 4
