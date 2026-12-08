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


def test_vhost_app_cachea_los_estaticos_del_disco():
    """Los estáticos servidos desde disco llevan caducidad; lo que genera la app, no."""
    cfg = _vhost(app_proxy={"port": 21007, "static_root": "/home/user1/web/ej.com/public_html/public"})
    cabecera, resto = cfg.split("location ~* ^(?!.*/\\.).+\\.(?:css|js|", 1)[1].split("{", 1)
    bloque = resto.split("}", 1)[0]
    assert "expires 30d;" in bloque
    # Si el fichero no está en disco responde la app (y no hereda la caducidad)
    assert "try_files $uri @svqapp;" in bloque
    # Sin add_header: no pisa las cabeceras del server (seguridad, X-Robots-Tag…)
    assert "add_header" not in bloque
    # No cachea documentos que la app pueda generar
    assert "woff2" in cabecera and "pdf" not in cabecera
    # Va antes del `location /`
    assert cfg.index("expires 30d;") < cfg.index("location / {")


def test_vhost_app_sin_carpeta_publica_no_lleva_cache_de_estaticos():
    cfg = _vhost(app_proxy={"port": 21001, "static_root": None})
    assert "expires 30d;" not in cfg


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


# ── Procesos extra (workers y tareas programadas) ────────────────────────────
def test_validate_processes():
    ps = am.validate_processes([
        {"name": "Cola", "type": "service", "command": "./app queue:work", "memory": 256},
        {"name": "tareas", "type": "timer", "every": "5m", "command": "./app schedule:run"},
    ])
    assert ps[0] == {"name": "cola", "type": "service", "command": "./app queue:work", "memory": 256}
    assert ps[1]["every"] == "5m" and ps[1]["memory"] == 256


@pytest.mark.parametrize("items", [
    [{"name": "a_b", "command": "./a"}],                     # «_» es el separador de las unidades
    [{"name": "1cola", "command": "./a"}],
    [{"name": "cola", "command": "./a"}, {"name": "cola", "command": "./b"}],
    [{"name": "cola", "command": "./a && ./b"}],
    [{"name": "cola", "type": "otro", "command": "./a"}],
    [{"name": "t", "type": "timer", "every": "2m", "command": "./a"}],
    [{"name": "cola", "command": "./a", "memory": 300}],
    [{"name": f"p{i}", "command": "./a"} for i in range(am.MAX_PROCESSES + 1)],
    "no es una lista",
])
def test_validate_processes_rechaza(items):
    with pytest.raises(AppError):
        am.validate_processes(items)


def test_render_proc_service():
    units = am.render_proc_units("ej.com", ME, "/home/u/x", 21003,
                                 {"name": "cola", "type": "service", "command": "./app queue:work", "memory": 256})
    assert list(units) == ["svqpanel-app-ej.com_cola.service"]
    u = units["svqpanel-app-ej.com_cola.service"]
    assert 'ExecStart="/home/u/x/app" "queue:work"' in u
    assert "Restart=always" in u and "MemoryMax=256M" in u and f"User={ME}" in u
    assert "WorkingDirectory=/home/u/x" in u
    assert "Environment=PORT" not in u          # un worker no debe intentar escuchar


def test_render_proc_timer():
    units = am.render_proc_units("ej.com", ME, "/home/u/x", 21003,
                                 {"name": "tareas", "type": "timer", "every": "1m",
                                  "command": "./app schedule:run", "memory": 256})
    assert set(units) == {"svqpanel-app-ej.com_tareas.service", "svqpanel-app-ej.com_tareas.timer"}
    svc, tmr = units["svqpanel-app-ej.com_tareas.service"], units["svqpanel-app-ej.com_tareas.timer"]
    assert "Type=oneshot" in svc and "Restart=" not in svc and "[Install]" not in svc
    assert "OnCalendar=*:0/1" in tmr and "Unit=svqpanel-app-ej.com_tareas.service" in tmr
    assert "WantedBy=timers.target" in tmr


def test_existing_proc_units_y_startable(tmp_path, monkeypatch):
    monkeypatch.setattr(am, "UNIT_DIR", str(tmp_path))
    for n in ("svqpanel-app-ej.com.service", "svqpanel-app-ej.com_cola.service",
              "svqpanel-app-ej.com_tareas.service", "svqpanel-app-ej.com_tareas.timer",
              "svqpanel-app-ej.com-queue.service",          # unidad manual del piloto: no es nuestra
              "svqpanel-app-otro.com_cola.service"):
        (tmp_path / n).write_text("x")
    units = am.existing_proc_units("ej.com")
    assert units == ["svqpanel-app-ej.com_cola.service", "svqpanel-app-ej.com_tareas.service",
                     "svqpanel-app-ej.com_tareas.timer"]
    # Se arranca/para el .timer, no el oneshot que dispara
    assert am._startable(units) == ["svqpanel-app-ej.com_cola.service", "svqpanel-app-ej.com_tareas.timer"]


def test_apply_escribe_y_limpia_procesos(tmp_path, monkeypatch):
    """apply() deja exactamente las unidades de la config y borra las que sobran."""
    root = tmp_path / "web" / "ej.com"
    (root / "public_html").mkdir(parents=True)
    units = tmp_path / "units"
    units.mkdir()
    monkeypatch.setattr(am, "UNIT_DIR", str(units))
    calls = []
    monkeypatch.setattr(am, "_systemctl", lambda *a, **k: (calls.append(a), (0, "", ""))[1])
    cfg = _cfg(processes=am.validate_processes([
        {"name": "cola", "command": "./app queue:work"},
        {"name": "tareas", "type": "timer", "every": "1m", "command": "./app schedule:run"}]))
    assert am.apply("ej.com", ME, str(root), cfg)["changed"] is True
    assert sorted(os.listdir(units)) == ["svqpanel-app-ej.com.service", "svqpanel-app-ej.com_cola.service",
                                         "svqpanel-app-ej.com_tareas.service", "svqpanel-app-ej.com_tareas.timer"]
    assert ("restart", "svqpanel-app-ej.com_tareas.timer") in calls
    assert ("restart", "svqpanel-app-ej.com_tareas.service") not in calls
    # Segunda vez sin cambios: no reinicia nada
    calls.clear()
    assert am.apply("ej.com", ME, str(root), cfg)["changed"] is False
    assert not [c for c in calls if c[0] == "restart"]
    # Quitar la cola: su unidad desaparece, el resto sigue
    cfg2 = dict(cfg, processes=[p for p in cfg["processes"] if p["name"] != "cola"])
    assert am.apply("ej.com", ME, str(root), cfg2)["changed"] is True
    assert "svqpanel-app-ej.com_cola.service" not in os.listdir(units)
    # Un comando inválido en un proceso no deja nada a medio escribir
    bad = dict(cfg2, command="./otro", processes=[{"name": "x", "type": "service", "command": "./a | b", "memory": 256}])
    before = {n: (units / n).read_text() for n in os.listdir(units)}
    with pytest.raises(AppError):
        am.apply("ej.com", ME, str(root), bad)
    assert {n: (units / n).read_text() for n in os.listdir(units)} == before
    # Desactivar: se borra todo
    am.apply("ej.com", ME, str(root), dict(cfg2, enabled=False))
    assert os.listdir(units) == []


# ── PHP 8.6 admitido en los validadores y listas ─────────────────────────────
def test_php_86_admitido():
    from api.schemas.domain_schemas import DomainCreate, DomainUpdate
    from scripts.php_manager import ALL_VERSIONS, DEPRECATED_VERSIONS
    from scripts.php_ini_manager import PHP_VERSIONS
    assert DomainCreate(user_id=1, domain_name="ejemplo.com", php_version="8.6").php_version == "8.6"
    assert DomainUpdate(php_version="8.6").php_version == "8.6"
    assert "8.6" in ALL_VERSIONS and "8.6" in PHP_VERSIONS and "8.6" not in DEPRECATED_VERSIONS
    with pytest.raises(Exception):
        DomainUpdate(php_version="8.7")


# ── Límites del plan ─────────────────────────────────────────────────────────
class _Q:
    def __init__(self, rows):
        self.rows = rows

    def filter(self, *a, **k):
        return self

    def all(self):
        return self.rows


class _DB:
    def __init__(self, domains):
        self.domains = domains

    def query(self, *a):
        return _Q(self.domains)


def _dom(id_, cfg):
    import json
    from types import SimpleNamespace
    return SimpleNamespace(id=id_, user_id=7, app_config=json.dumps(cfg) if cfg else None)


def _owner(apps_limit, app_memory_mb):
    from types import SimpleNamespace
    return SimpleNamespace(id=7, apps_limit=apps_limit, app_memory_mb=app_memory_mb)


def test_config_memory_suma_procesos():
    assert am.config_memory({"memory": 512, "processes": [{"memory": 256}, {"memory": 128}]}) == 896


def test_check_plan():
    otra = _dom(1, {"enabled": True, "port": 21000, "memory": 512, "processes": [{"memory": 256}]})
    apagada = _dom(2, {"enabled": False, "port": 21001, "memory": 2048})
    db = _DB([otra, apagada])
    nueva = {"enabled": True, "memory": 256, "processes": []}
    assert am.user_usage(db, 7) == {"apps": 1, "memory": 768}
    am.check_plan(db, _owner(2, 1024), 3, nueva)                      # cabe: 768 + 256
    with pytest.raises(AppError, match="no incluye"):
        am.check_plan(db, _owner(0, 1024), 3, nueva)                  # plan sin aplicaciones
    with pytest.raises(AppError, match="ya tienes 1"):
        am.check_plan(db, _owner(1, 4096), 3, nueva)                  # nº máximo
    with pytest.raises(AppError, match="Memoria insuficiente"):
        am.check_plan(db, _owner(5, 1000), 3, nueva)                  # 768 + 256 > 1000
    am.check_plan(db, _owner(5, 0), 3, dict(nueva, memory=2048))      # 0 = sin tope de memoria
    # Editar la que ya existe no cuenta doble
    am.check_plan(db, _owner(1, 768), 1, {"enabled": True, "memory": 512, "processes": [{"memory": 256}]})
    # Desactivar siempre se puede
    am.check_plan(db, _owner(0, 0), 1, {"enabled": False})


def test_reglas_cortafuegos():
    r = am._fw_ruleset([(1002, 21001), (1001, 21000), (1001, 21000)])
    assert "table inet svqpanel_apps {" in r
    assert "elements = { 1001 . 21000, 1002 . 21001 }" in r           # sin repetidos, ordenado
    assert f'tcp dport {am.PORT_MIN}-{am.PORT_MAX} meta skuid . tcp dport @owners accept' in r
    assert r.rstrip().splitlines()[-3].strip().endswith("reject with tcp reset")
    assert "flush ruleset" not in r                                   # nunca toca otras tablas
    assert "elements" not in am._fw_ruleset([])


def test_rutas_logicas_con_public_html_enlazado(tmp_path):
    """Con despliegue Git public_html es un enlace a la release: la app y sus
    estáticos deben seguir al enlace, no quedar fijados a la release."""
    root = tmp_path / "web" / "ej.com"
    rel = root / "git" / "releases" / "r1"
    (rel / "public").mkdir(parents=True)
    os.symlink(rel, root / "public_html")
    cfg = dict(am.DEFAULTS, dir="public_html", static_dir="public")
    assert am.app_dir(str(root), cfg) == f"{root}/public_html"
    assert am.static_root(str(root), cfg) == f"{root}/public_html/public"


# ── Despliegue Git: carpetas persistentes ────────────────────────────────────
def test_parse_shared_paths():
    from scripts.git_manager import parse_shared_paths, GitError
    assert parse_shared_paths("storage\n/public/img/\n\n  storage  \n") == ["storage", "public/img"]
    assert parse_shared_paths("") == [] and parse_shared_paths(None) == []
    for bad in ("../fuera", "a/../b", "/etc/passwd/../x", "con espacio", "a;rm -rf", ".env", ".git/hooks",
                "$(id)", "storage\nstorage/app"):
        with pytest.raises(GitError):
            parse_shared_paths(bad)
    with pytest.raises(GitError):
        parse_shared_paths("\n".join(f"d{i}" for i in range(11)))


def test_enlazado_de_carpetas_persistentes(tmp_path):
    """El guion real: la 1.ª vez siembra con lo del repo; después enlaza y conserva."""
    import subprocess
    from scripts.git_manager import _LINK_SHARED_SH
    shared, r1, r2 = tmp_path / "shared", tmp_path / "rel1", tmp_path / "rel2"
    for r in (r1, r2):
        (r / "storage" / "app").mkdir(parents=True)
        (r / "storage" / "app" / "semilla.txt").write_text("del repo")
        (r / "public").mkdir()
    shared.mkdir()

    def link(rel):
        subprocess.run(["bash", "-c", _LINK_SHARED_SH, "svq-shared", str(shared), str(rel),
                        "storage", "public/img"], check=True)
    link(r1)
    assert (r1 / "storage").is_symlink() and (r1 / "public" / "img").is_symlink()
    assert (shared / "storage" / "app" / "semilla.txt").read_text() == "del repo"     # sembrado
    (r1 / "storage" / "app" / "base.sqlite").write_text("datos de producción")        # la app escribe
    (r1 / "public" / "img" / "foto.jpg").write_text("subida")
    link(r2)                                                                          # siguiente despliegue
    assert (r2 / "storage" / "app" / "base.sqlite").read_text() == "datos de producción"
    assert (r2 / "public" / "img" / "foto.jpg").read_text() == "subida"
    assert not (r2 / "storage" / "app").is_symlink() and (r2 / "storage").resolve() == (shared / "storage").resolve()
    link(r2)                                                                          # repetir no rompe nada
    assert (r2 / "storage" / "app" / "base.sqlite").exists()
