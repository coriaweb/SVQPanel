"""
Dominios de tipo «Aplicación»: un proceso propio del cliente (Rust, Go, Node…)
que el panel mantiene en marcha, con nginx delante.

Un dominio PHP sirve ficheros que interpreta PHP-FPM. Un dominio «aplicación»
ejecuta un binario o comando que escucha en un puerto local; nginx (el mismo
vhost de siempre: SSL, bots, acceso por país…) sirve la carpeta de estáticos y
le pasa el resto. Piloto: kellerrust.svqhost.com (Laravel Rust), dic 2026.

Piezas, todas generadas por el panel bajo demanda (nada que instalar):

  - Config en Domain.app_config (JSON), FUENTE DE VERDAD:
      {"enabled", "dir", "command", "static_dir", "port", "memory"}
  - Servicio systemd  /etc/systemd/system/svqpanel-app-{dominio}.service
      User=usuario del dominio, WorkingDirectory=carpeta de la app,
      PORT/HOST en el entorno, MemoryMax, CPUQuota, Restart=always.
  - Vhost nginx en modo proxy: lo genera DomainManager.regenerate_vhost (que
    lee app_config de la BD), así ninguna regeneración lo pisa.

Seguridad:
  - El comando lo escribe el cliente pero corre SIEMPRE como su usuario (mismo
    privilegio que su PHP o su cron). No hay shell: se trocea con shlex y cada
    argumento se entrecomilla para systemd (%, $ y comillas escapados), así que
    no se puede colar una segunda directiva en la unidad.
  - nginx nunca tiene como root la carpeta de la app (binario, .env, base de
    datos), solo su carpeta de estáticos.
  - El puerto escucha en 127.0.0.1; el firewall ya lo cierra al exterior.

reconcile() rehace las unidades desde la BD al arrancar el panel.
"""

import json
import logging
import os
import pwd
import re
import shlex
import shutil
import socket
import subprocess
import time
from typing import Dict, List, Optional

from scripts.laravel_workers import _systemctl

logger = logging.getLogger(__name__)

UNIT_DIR = "/etc/systemd/system"
UNIT_PREFIX = "svqpanel-app-"

# Rango de puertos locales reservado a aplicaciones (uno por dominio).
PORT_MIN, PORT_MAX = 21000, 21999

MEMORY_OPTIONS = (128, 256, 512, 1024, 2048)
DEFAULTS = {"enabled": False, "dir": "public_html", "command": "", "static_dir": "",
            "port": None, "memory": 512}

# Preajustes de la UI (solo rellenan el formulario).
PRESETS = [
    {"key": "laravel-rust", "label": "Laravel Rust", "dir": "public_html",
     "command": "./NOMBRE_DEL_BINARIO serve --host 127.0.0.1 --port {port}", "static_dir": "public"},
    {"key": "node", "label": "Node.js", "dir": "public_html",
     "command": "node server.js", "static_dir": "public"},
    {"key": "binary", "label": "Binario (Rust, Go…)", "dir": "public_html",
     "command": "./app", "static_dir": ""},
]

_DOMAIN_RE = re.compile(r"^[a-z0-9.-]{1,200}\Z")
_PATH_RE = re.compile(r"^/[A-Za-z0-9_./-]+\Z")
_REL_RE = re.compile(r"^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*\Z")
_SYS_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


class AppError(RuntimeError):
    """Error legible (el endpoint lo da como 4xx)."""


# ─────────────────────────────────────────────────────────────────────────────
# Configuración
# ─────────────────────────────────────────────────────────────────────────────
def get_config(domain) -> Dict:
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads(getattr(domain, "app_config", None) or "{}"))
    except (ValueError, TypeError):
        pass
    return cfg


def is_app(domain) -> bool:
    cfg = get_config(domain)
    return bool(cfg.get("enabled") and cfg.get("port"))


def _rel(value: str, what: str, allow_empty: bool = False) -> str:
    v = (value or "").strip().strip("/")
    if not v:
        if allow_empty:
            return ""
        raise AppError(f"Indica {what}")
    if len(v) > 200 or not _REL_RE.match(v) or any(p in (".", "..") for p in v.split("/")):
        raise AppError(f"{what.capitalize()} no válida: solo letras, números, . _ - y /")
    return v


def validate_command(command: str) -> List[str]:
    """Trocea el comando (sin shell). Lanza AppError si no es admisible."""
    raw = (command or "").strip()
    if not raw:
        raise AppError("Indica el comando que arranca la aplicación")
    if len(raw) > 500:
        raise AppError("Comando demasiado largo (máx. 500 caracteres)")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise AppError("El comando debe ser una sola línea, sin caracteres de control")
    try:
        args = shlex.split(raw)
    except ValueError as e:
        raise AppError(f"Sintaxis inválida (¿comillas sin cerrar?): {e}")
    if not args:
        raise AppError("Indica el comando que arranca la aplicación")
    for op in ("&&", "||", "|", ";", ">", ">>", "<", "&"):
        if op in args:
            raise AppError(f"El comando no pasa por una shell: «{op}» no funciona. "
                           "Si necesitas encadenar órdenes, ponlas en un script y arranca el script.")
    if "=" in args[0] and not args[0].startswith(("/", "./")):
        raise AppError("No se admiten variables delante del comando (VAR=valor …); "
                       "ponlas en el .env de la aplicación o en un script.")
    return args


def validate_config(data: Dict, is_admin: bool) -> Dict:
    cfg = dict(DEFAULTS)
    cfg["enabled"] = bool(data.get("enabled"))
    cfg["dir"] = _rel(data.get("dir") or "public_html", "la carpeta de la aplicación")
    cfg["static_dir"] = _rel(data.get("static_dir") or "", "la carpeta de estáticos", allow_empty=True)
    cfg["command"] = (data.get("command") or "").strip()
    if cfg["enabled"] or cfg["command"]:
        validate_command(cfg["command"])
    try:
        cfg["memory"] = int(data.get("memory") or 512)
    except (TypeError, ValueError):
        raise AppError("Memoria no válida")
    if cfg["memory"] not in MEMORY_OPTIONS:
        raise AppError("Memoria no permitida")
    return cfg


def app_dir(domain_root: str, cfg: Dict) -> str:
    """Ruta real de la carpeta de la app; debe caer en public_html/ o private/."""
    from scripts.composer_manager import resolve_workdir, ComposerError
    try:
        return resolve_workdir(domain_root, os.path.join(domain_root, "public_html"), cfg["dir"])
    except ComposerError as e:
        raise AppError(str(e))


def static_root(domain_root: str, cfg: Dict) -> Optional[str]:
    """Ruta absoluta de la carpeta de estáticos (dentro de la app), o None."""
    if not cfg.get("static_dir"):
        return None
    base = app_dir(domain_root, cfg)
    real = os.path.realpath(os.path.join(base, cfg["static_dir"]))
    if not (real == base or real.startswith(base + "/")):
        raise AppError("La carpeta de estáticos debe estar dentro de la carpeta de la aplicación")
    if real == base:
        raise AppError("La carpeta de estáticos no puede ser la propia carpeta de la aplicación: "
                       "se podrían descargar el binario, el .env o la base de datos.")
    if not _PATH_RE.match(real):
        raise AppError("La ruta de estáticos tiene caracteres no admitidos (espacios…)")
    return real


# ─────────────────────────────────────────────────────────────────────────────
# Puertos
# ─────────────────────────────────────────────────────────────────────────────
def _port_free(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def used_ports(db, exclude_domain_id: Optional[int] = None) -> set:
    from api.models.models_domain import Domain
    ports = set()
    for d in db.query(Domain).filter(Domain.app_config.isnot(None)).all():
        if exclude_domain_id is not None and d.id == exclude_domain_id:
            continue
        p = get_config(d).get("port")
        if p:
            ports.add(int(p))
    return ports


def allocate_port(db, exclude_domain_id: Optional[int] = None) -> int:
    """Primer puerto del rango que no tenga otro dominio ni esté ya en uso."""
    taken = used_ports(db, exclude_domain_id)
    for port in range(PORT_MIN, PORT_MAX + 1):
        if port not in taken and _port_free(port):
            return port
    raise AppError("No quedan puertos libres para aplicaciones en este servidor")


# ─────────────────────────────────────────────────────────────────────────────
# Unidad systemd
# ─────────────────────────────────────────────────────────────────────────────
def unit_name(domain_name: str) -> str:
    return f"{UNIT_PREFIX}{domain_name}.service"


def unit_path(domain_name: str) -> str:
    return os.path.join(UNIT_DIR, unit_name(domain_name))


def _sd_quote(arg: str) -> str:
    """Un argumento de ExecStart entrecomillado para systemd: % y $ duplicados
    (especificadores y variables), \\ y " escapados. Sin saltos de línea."""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in arg):
        raise AppError("Argumento con caracteres de control")
    out = arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{out}"'


def resolve_exec(args: List[str], workdir: str, port: int) -> List[str]:
    """Sustituye {port} y convierte el ejecutable en ruta absoluta (systemd lo
    exige): ./x o rutas relativas → dentro de la carpeta de la app; un nombre
    suelto (node, python3…) → se busca en el PATH del sistema."""
    args = [a.replace("{port}", str(port)) for a in args]
    exe = args[0]
    if exe.startswith("/"):
        path = exe
    elif "/" in exe:
        path = os.path.normpath(os.path.join(workdir, exe))
        if not (path.startswith(workdir + "/")):
            raise AppError("El ejecutable debe estar dentro de la carpeta de la aplicación")
    else:
        path = shutil.which(exe, path=_SYS_PATH)
        if not path:
            raise AppError(f"«{exe}» no está instalado en el servidor. Si es un fichero de tu "
                           f"aplicación, escríbelo como ./{exe}")
    return [path] + args[1:]


def render_unit(domain_name: str, owner: str, workdir: str, cfg: Dict) -> str:
    if not _DOMAIN_RE.match(domain_name):
        raise AppError("Nombre de dominio no válido para una unidad")
    if not _PATH_RE.match(workdir) or ".." in workdir:
        raise AppError("La carpeta de la aplicación tiene caracteres no admitidos (espacios…)")
    port = int(cfg["port"])
    try:
        pw = pwd.getpwnam(owner)
    except KeyError:
        raise AppError(f"El usuario {owner} no existe en el sistema")
    argv = resolve_exec(validate_command(cfg["command"]), workdir, port)
    exec_start = " ".join(_sd_quote(a) for a in argv)
    return f"""# Generado por SVQPanel — no editar (se regenera). Ver scripts/app_manager.py
[Unit]
Description=SVQPanel: aplicación de {domain_name}
After=network-online.target mariadb.service postgresql.service redis-server.service
StartLimitIntervalSec=300
StartLimitBurst=10

[Service]
Type=simple
User={owner}
Group={pw.pw_gid}
WorkingDirectory={workdir}
Environment=HOME={pw.pw_dir}
Environment=PORT={port}
Environment=HOST=127.0.0.1
ExecStart={exec_start}
Restart=always
RestartSec=3
MemoryMax={int(cfg['memory'])}M
CPUQuota=100%
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
SyslogIdentifier=app-{domain_name}

[Install]
WantedBy=multi-user.target
"""


def remove_unit(domain_name: str) -> bool:
    """Para y borra la unidad de la app. True si existía."""
    if not _DOMAIN_RE.match(domain_name):
        return False
    path = unit_path(domain_name)
    if not os.path.lexists(path):
        return False
    u = unit_name(domain_name)
    _systemctl("disable", "--now", u, timeout=120)
    try:
        os.remove(path)
    except OSError:
        pass
    _systemctl("reset-failed", u)
    _systemctl("daemon-reload")
    return True


def apply(domain_name: str, owner: str, domain_root: str, cfg: Dict, start: bool = True) -> Dict:
    """Deja el servicio como dice la config. Reinicia solo si la unidad cambió
    (o si no estaba en marcha)."""
    if not (cfg.get("enabled") and cfg.get("port")):
        return {"changed": remove_unit(domain_name)}
    workdir = app_dir(domain_root, cfg)
    content = render_unit(domain_name, owner, workdir, cfg)
    path = unit_path(domain_name)
    try:
        with open(path, encoding="utf-8") as f:
            same = f.read() == content
    except OSError:
        same = False
    u = unit_name(domain_name)
    if not same:
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        _systemctl("daemon-reload")
    if start:
        _systemctl("enable", u)
        if not same:
            _systemctl("reset-failed", u)
            _systemctl("restart", u, timeout=120)
        else:
            _systemctl("start", u, timeout=120)
    return {"changed": not same}


def control(domain_name: str, op: str) -> Dict:
    if op not in ("start", "stop", "restart"):
        raise AppError("Operación no soportada")
    if not os.path.lexists(unit_path(domain_name)):
        raise AppError("Este dominio no tiene una aplicación configurada")
    u = unit_name(domain_name)
    if op != "stop":
        _systemctl("reset-failed", u)
    rc, _, err = _systemctl(op, u, timeout=120)
    if rc != 0:
        raise AppError(err or f"systemctl {op} falló")
    return {"ok": True, "output": {"start": "Aplicación arrancada.", "stop": "Aplicación parada.",
                                   "restart": "Aplicación reiniciada."}[op]}


def wait_listening(port: int, seconds: float = 8.0) -> bool:
    """¿Acepta conexiones la app en su puerto? (comprobación tras arrancar)."""
    end = time.time() + seconds
    while time.time() < end:
        try:
            with socket.create_connection(("127.0.0.1", int(port)), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.25)
    return False


def status(domain_name: str) -> Optional[Dict]:
    if not os.path.lexists(unit_path(domain_name)):
        return None
    rc, txt, _ = _systemctl("show", unit_name(domain_name), "-p", "ActiveState", "-p", "SubState",
                            "-p", "NRestarts", "-p", "MemoryCurrent", "-p", "MemoryPeak",
                            "-p", "ActiveEnterTimestamp", "-p", "Result", "-p", "MainPID")
    props = dict(line.split("=", 1) for line in txt.splitlines() if "=" in line)

    def num(k):
        v = props.get(k, "")
        return int(v) if v.isdigit() else None

    mem, peak = num("MemoryCurrent"), num("MemoryPeak")
    return {
        "active": props.get("ActiveState", "unknown"),
        "sub": props.get("SubState", ""),
        "result": props.get("Result", ""),
        "restarts": num("NRestarts") or 0,
        "memory_mb": round(mem / 1048576, 1) if mem is not None else None,
        "memory_peak_mb": round(peak / 1048576, 1) if peak is not None else None,
        "since": props.get("ActiveEnterTimestamp", ""),
        "pid": num("MainPID") or 0,
    }


def logs(domain_name: str, lines: int = 200) -> str:
    if not os.path.lexists(unit_path(domain_name)):
        return ""
    lines = max(20, min(int(lines or 200), 2000))
    try:
        r = subprocess.run(["journalctl", "--no-pager", "-o", "short-iso", "-n", str(lines),
                            "-u", unit_name(domain_name)], capture_output=True, text=True, timeout=30)
        return (r.stdout or "")[-200_000:]
    except Exception as e:  # noqa: BLE001
        return f"No se pudo leer el journal: {e}"


# ─────────────────────────────────────────────────────────────────────────────
# Ciclo de vida (suspender / borrar / arranque del panel)
# ─────────────────────────────────────────────────────────────────────────────
def stop_domain(domain_name: str) -> None:
    """Suspensión: para la app y evita que un reinicio del servidor la levante."""
    if _DOMAIN_RE.match(domain_name) and os.path.lexists(unit_path(domain_name)):
        _systemctl("disable", "--now", unit_name(domain_name), timeout=120)


def start_domain(domain_name: str) -> None:
    if _DOMAIN_RE.match(domain_name) and os.path.lexists(unit_path(domain_name)):
        u = unit_name(domain_name)
        _systemctl("reset-failed", u)
        _systemctl("enable", "--now", u, timeout=120)


def vhost_proxy_for(domain, owner: str) -> Optional[Dict]:
    """El dict app_proxy para generate_nginx_config, o None si no es aplicación."""
    cfg = get_config(domain)
    if not (cfg.get("enabled") and cfg.get("port")):
        return None
    from scripts.utils import get_domain_root
    root = get_domain_root(owner, domain.domain_name)
    try:
        static = static_root(root, cfg)
    except AppError:
        static = None
    return {"port": int(cfg["port"]), "static_root": static}


def sync_domain(domain, db, owner: Optional[str] = None) -> bool:
    """Rehace la unidad del dominio desde su config. No lanza."""
    try:
        cfg = get_config(domain)
        if not cfg.get("enabled") and not os.path.lexists(unit_path(domain.domain_name)):
            return False
        if not owner:
            from api.models.models_user import User
            u = db.query(User).filter(User.id == domain.user_id).first()
            owner = u.username if u else None
        if not owner:
            return False
        from scripts.utils import get_domain_root
        suspended = bool(getattr(domain, "is_suspended", False))
        res = apply(domain.domain_name, owner, get_domain_root(owner, domain.domain_name),
                    cfg, start=not suspended)
        if suspended:
            stop_domain(domain.domain_name)
        return res["changed"]
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Aplicación de {getattr(domain, 'domain_name', '?')}: {e}")
        return False


def reconcile(db) -> Dict:
    """Al arrancar el panel: crea las unidades que falten según la BD y borra
    las de dominios que ya no existen o ya no son aplicación.

    OJO: las unidades de workers extra del piloto (…-queue.service) no son de
    este módulo y no se tocan: solo se consideran las `svqpanel-app-{dominio}.service`
    cuyo nombre sea exactamente un dominio."""
    import glob
    from api.models.models_domain import Domain
    report = {"synced": 0, "orphans": 0}
    wanted, known = set(), set()
    for d in db.query(Domain).all():
        known.add(d.domain_name)
        if d.app_config and get_config(d).get("enabled"):
            wanted.add(d.domain_name)
            if sync_domain(d, db):
                report["synced"] += 1
    for p in glob.glob(os.path.join(UNIT_DIR, f"{UNIT_PREFIX}*.service")):
        name = os.path.basename(p)[len(UNIT_PREFIX):-len(".service")]
        if name in known and name not in wanted:
            remove_unit(name)
            report["orphans"] += 1
    return report
