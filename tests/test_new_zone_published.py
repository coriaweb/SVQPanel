"""Una zona nueva debe PUBLICARSE (cluster si lo hay, si no BIND local), no
solo escribirse en el BIND local del panel.

Caso real (liberadictsevilla.es, .223, dic 2026): el alta de dominio con DNS
creaba la zona y recargaba el BIND local, pero nunca la enviaba al cluster;
nssvq1/nssvq2 respondían REFUSED y el dominio no resolvía. El importador de
Hestia tenía el mismo hueco.
"""
import ast
import inspect
from unittest.mock import MagicMock

from api.models.database import load_all_models
load_all_models()

import api.routes.dns as dns_routes
import scripts.hestia_import as hi
from api.routes import domains


def test_importador_publica_la_zona(monkeypatch):
    calls = []
    monkeypatch.setattr(dns_routes, "_sync_zone_to_bind", lambda z, db: calls.append(z))
    report = hi.ImportReport()
    zone = MagicMock()
    hi._publish_zone(zone, MagicMock(), "ej.test", report)
    assert calls == [zone]
    assert not report.errors


def test_importador_apunta_el_fallo_de_publicacion(monkeypatch):
    def boom(z, db):
        raise RuntimeError("ssh caído")
    monkeypatch.setattr(dns_routes, "_sync_zone_to_bind", boom)
    report = hi.ImportReport()
    hi._publish_zone(MagicMock(), MagicMock(), "ej.test", report)
    assert any("NO publicada" in e["error"] and e["type"] == "dns" for e in report.errors)


def test_alta_de_dominio_publica_la_zona():
    src = inspect.getsource(domains.create_domain)
    names = {n.func.id for n in ast.walk(ast.parse(src))
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    assert "_sync_zone_to_bind" in names
    assert "reload_zone" not in src, "recargar solo el BIND local no publica en el cluster"
