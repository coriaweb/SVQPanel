"""Dominios de tipo «Aplicación»: vhost en modo proxy y unidad systemd (sin systemd real)."""
import os
import pwd

import pytest

from scripts import app_manager as am
from scripts.app_manager import AppError
from scripts.utils import generate_nginx_config

ME = pwd.getpwuid(os.getuid()).pw_name


# ── Vhost nginx ──────────────────────────────────────────────────────────────
def _vhost(**kw):
    return generate_nginx_config("ej.com", "user1", "8.3", ssl_enabled=False, **kw)


def test_vhost_app_con_estaticos():
    cfg = _vhost(app_proxy={"port": 21007, "static_root": "/home/user1/web/ej.com/public_html/public"})
    assert "root /home/user1/web/ej.com/public_html/public;" in cfg
    assert "try_files $uri @svqapp;" in cfg
    assert "location @svqapp {" in cfg
    assert "proxy_pass http://127.0.0.1:21007;" in cfg
    assert "proxy_set_header Connection $svq_app_connection;" in cfg
    # Nada de PHP ni de Apache en el camino de la petición
    assert "fastcgi_pass" not in cfg
    assert "8181" not in cfg
    assert "$uri/" not in cfg            # no se listan ni sirven carpetas
    # La raíz de la app (binario, .env, base) NUNCA es el root de nginx
    assert "root /home/user1/web/ej.com/public_html;" not in cfg


def test_vhost_app_sin_estaticos_todo_va_al_proceso():
    cfg = _vhost(app_proxy={"port": 21001, "static_root": None})
    assert "root /nonexistent;" in cfg
    assert "try_files" not in cfg.split("location / {")[1].split("}")[0]
    assert "proxy_pass http://127.0.0.1:21001;" in cfg


def test_vhost_app_gana_al_modo_apache_y_a_lo_de_php():
    cfg = _vhost(app_proxy={"port": 21001, "static_root": "/home/user1/web/ej.com/public_html/public"},
                 proxy_to_apache=True, fastcgi_cache_enabled=True, xmlrpc_blocked=True,
                 wp_login_ratelimit=5, docroot_subdir="web",
                 template_nginx_extra="    location / { try_files $uri /index.php; }\n")
    assert "8181" not in cfg
    assert "xmlrpc" not in cfg and "wp-login" not in cfg
    assert "fastcgi_cache " not in cfg and "proxy_cache " not in cfg
    assert cfg.count("location / {") == 1          # sin duplicate location
    assert "/public_html/web" not in cfg


def test_vhost_app_en_https_tambien():
    cfg = generate_nginx_config("ej.com", "user1", "8.3", ssl_enabled=True, force_https=False,
                                app_proxy={"port": 21001, "static_root": "/home/user1/web/ej.com/public_html/public"})
    assert cfg.count("proxy_pass http://127.0.0.1:21001;") == 2


def test_vhost_app_conserva_protecciones():
    cfg = _vhost(app_proxy={"port": 21001, "static_root": None}, security_headers_enabled=True)
    assert "$bad_bot" in cfg
    assert "X-Content-Type-Options" in cfg
    assert r"location ~ /\.(git|svn|hg|env|bzr)(/|$)" in cfg


@pytest.mark.parametrize("proxy", [
    {"port": 80, "static_root": None},
    {"port": 21001, "static_root": "/home/u/x;\n    autoindex on"},
    {"port": 21001, "static_root": "/home/u/mi carpeta"},
])
def test_vhost_app_rechaza_valores_peligrosos(proxy):
    with pytest.raises(ValueError):
        _vhost(app_proxy=proxy)


def test_vhost_sin_app_no_cambia():
    """app_proxy=None/{} no altera nada: los dominios actuales salen igual."""
    base = _vhost()
    assert _vhost(app_proxy=None) == base
    assert _vhost(app_proxy={}) == base
    assert "@svqapp" not in base and "fastcgi_pass" in base


# ── Comando ──────────────────────────────────────────────────────────────────
def test_comando_valido():
    assert am.validate_command("./app serve --host 127.0.0.1 --port {port}") == \
        ["./app", "serve", "--host", "127.0.0.1", "--port", "{port}"]
    assert am.validate_command('node server.js --name "mi app"') == ["node", "server.js", "--name", "mi app"]


@pytest.mark.parametrize("cmd", ["", "   ", "a\nb", "./app && rm -rf /", "./app | tee x", "./app > log",
                                 "PORT=3000 node x.js", "./app 'sin cerrar", "x" * 501, "./app ; ls"])
def test_comando_rechazado(cmd):
    with pytest.raises(AppError):
        am.validate_command(cmd)


def test_resolve_exec(tmp_path):
    w = str(tmp_path)
    assert am.resolve_exec(["./app", "--port", "{port}"], w, 21005) == [f"{w}/app", "--port", "21005"]
    assert am.resolve_exec(["bin/srv"], w, 1)[0] == f"{w}/bin/srv"
    assert am.resolve_exec(["sh", "-c", "x"], w, 1)[0].endswith("/sh")
    with pytest.raises(AppError):
        am.resolve_exec(["../../bin/otro"], w, 1)
    with pytest.raises(AppError):
        am.resolve_exec(["programa-que-no-existe-xyz"], w, 1)


def test_sd_quote():
    assert am._sd_quote("simple") == '"simple"'
    assert am._sd_quote('a "b" c') == '"a \\"b\\" c"'
    assert am._sd_quote("100%") == '"100%%"'
    assert am._sd_quote("$HOME") == '"$$HOME"'
    with pytest.raises(AppError):
        am._sd_quote("a\nExecStartPre=/bin/sh")


# ── Unidad ───────────────────────────────────────────────────────────────────
def _cfg(**kw):
    c = dict(am.DEFAULTS, enabled=True, port=21003, command="./app serve --port {port}", memory=512)
    c.update(kw)
    return c


def test_render_unit():
    u = am.render_unit("ej.com", ME, "/home/u/web/ej.com/public_html", _cfg())
    assert f"User={ME}" in u
    assert "WorkingDirectory=/home/u/web/ej.com/public_html" in u
    assert 'ExecStart="/home/u/web/ej.com/public_html/app" "serve" "--port" "21003"' in u
    assert "Environment=PORT=21003" in u and "Environment=HOST=127.0.0.1" in u
    assert "MemoryMax=512M" in u and "Restart=always" in u and "NoNewPrivileges=true" in u
    assert "StandardOutput=append" not in u


def test_render_unit_no_admite_inyeccion():
    u = am.render_unit("ej.com", ME, "/home/u/x", _cfg(command='./app "a b" 50% $X'))
    exec_lines = [l for l in u.splitlines() if l.startswith("ExecStart")]
    assert exec_lines == ['ExecStart="/home/u/x/app" "a b" "50%%" "$$X"']
    for bad in ("ej.com\n", "EJ.com", "ej.com\nUser=root"):
        with pytest.raises(AppError):
            am.render_unit(bad, ME, "/home/u/x", _cfg())
    for bad in ("/home/u/mi app", "/home/u/../etc", "/home/u/x\n"):
        with pytest.raises(AppError):
            am.render_unit("ej.com", ME, bad, _cfg())


# ── Config y carpetas ────────────────────────────────────────────────────────
def test_validate_config():
    c = am.validate_config({"enabled": True, "dir": "/public_html/", "command": "./app",
                            "static_dir": "public", "memory": 256}, True)
    assert c["dir"] == "public_html" and c["static_dir"] == "public" and c["memory"] == 256
    for bad in ({"enabled": True, "command": ""}, {"enabled": True, "command": "./a", "dir": "../x"},
                {"enabled": True, "command": "./a", "static_dir": "a b"},
                {"enabled": True, "command": "./a", "memory": 300},
                {"enabled": True, "command": "./a", "dir": "public\n_html"}):
        with pytest.raises(AppError):
            am.validate_config(bad, True)
    # Desactivar no exige comando
    assert am.validate_config({"enabled": False}, True)["enabled"] is False


def test_static_root(tmp_path):
    root = tmp_path / "web" / "ej.com"
    (root / "public_html" / "public").mkdir(parents=True)
    (root / "private").mkdir()
    cfg = dict(am.DEFAULTS, dir="public_html", static_dir="public")
    assert am.static_root(str(root), cfg) == os.path.realpath(root / "public_html" / "public")
    assert am.static_root(str(root), dict(cfg, static_dir="")) is None
    # un enlace que saque los estáticos fuera de la app no vale
    os.symlink("/etc", root / "public_html" / "fuera")
    with pytest.raises(AppError):
        am.static_root(str(root), dict(cfg, static_dir="fuera"))
    # la carpeta de la app debe estar dentro de public_html/ o private/
    (root / "logs").mkdir()
    with pytest.raises(AppError):
        am.app_dir(str(root), dict(cfg, dir="logs"))


def test_get_config_e_is_app():
    class D:
        app_config = None
    assert am.is_app(D()) is False
    D.app_config = '{"enabled": true, "port": 21001, "command": "./a"}'
    assert am.is_app(D()) is True
    D.app_config = "{basura"
    assert am.is_app(D()) is False


def test_puerto_libre():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    try:
        assert am._port_free(s.getsockname()[1]) is False
        assert am.wait_listening(s.getsockname()[1], 1) is True
    finally:
        s.close()
