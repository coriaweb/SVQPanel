"""detect_app: la página de bienvenida del panel no debe ocultar el instalador."""

import inspect

from scripts import domain_manager
from scripts.wp_manager import detect_app, is_panel_welcome_page


def _welcome_html():
    # Mismos textos que escribe create_domain() (si cambian allí, este test avisa).
    src = inspect.getsource(domain_manager)
    assert "¡Dominio configurado!" in src and "Gestionado con SVQPanel" in src
    return ("<!DOCTYPE html><html><body><h1>¡Dominio configurado!</h1>"
            "<div class=\"badge\">Gestionado con SVQPanel</div></body></html>")


def test_solo_bienvenida_cuenta_como_vacio(tmp_path):
    (tmp_path / "index.html").write_text(_welcome_html(), encoding="utf-8")
    (tmp_path / ".well-known").mkdir()
    assert is_panel_welcome_page(str(tmp_path / "index.html"))
    assert detect_app(str(tmp_path), "nobody")["app"] == "empty"


def test_index_html_del_cliente_no_es_vacio(tmp_path):
    (tmp_path / "index.html").write_text("<h1>Mi web</h1>", encoding="utf-8")
    assert detect_app(str(tmp_path), "nobody")["app"] == "unknown"


def test_bienvenida_mas_otros_archivos_no_es_vacio(tmp_path):
    (tmp_path / "index.html").write_text(_welcome_html(), encoding="utf-8")
    (tmp_path / "logo.png").write_bytes(b"x")
    assert detect_app(str(tmp_path), "nobody")["app"] == "unknown"
