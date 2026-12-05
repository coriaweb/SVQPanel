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
  - Procesos extra (config["processes"]), con la misma carpeta y usuario:
      · "service": otro proceso permanente (un worker de cola…)
            svqpanel-app-{dominio}_{nombre}.service
      · "timer": una orden que se lanza cada cierto tiempo (el planificador)
            svqpanel-app-{dominio}_{nombre}.timer + .service (oneshot)
    Temporizadores de systemd y no cron: llevan la carpeta de trabajo, no se
    solapan si una ejecución se alarga y se paran/arrancan con la app. El
    separador es «_» porque no puede aparecer en un nombre de dominio.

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
            "port": None, "memory": 512, "processes": []}

MAX_PROCESSES = 4
# Cada cuánto se lanza un proceso de tipo "timer" → OnCalendar de systemd.
EVERY = {"1m": "*:0/1", "5m": "*:0/5", "15m": "*:0/15", "1h": "hourly", "1d": "daily"}
_PROC_NAME_RE = re.compile(r"^[a-z][a-z0-9]{0,19}\Z")

# Preajustes de la UI (solo rellenan el formulario).
PRESETS = [
    {"key": "laravel-rust", "label": "Laravel Rust", "dir": "public_html",
     "command": "./NOMBRE_DEL_BINARIO serve --host 127.0.0.1 --port {port}", "static_dir": "public",
     "processes": [
         {"name": "cola", "type": "service", "command": "./NOMBRE_DEL_BINARIO queue:work --max-time 3600", "memory": 256},
         {"name": "tareas", "type": "timer", "every": "1m", "command": "./NOMBRE_DEL_BINARIO schedule:run", "memory": 256},
     ]},
    {"key": "node", "label": "Node.js", "dir": "public_html",
     "command": "node server.js", "static_dir": "public", "processes": []},
    {"key": "binary", "label": "Binario (Rust, Go…)", "dir": "public_html",
     "command": "./app", "static_dir": "", "processes": []},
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
    cfg["processes"] = validate_processes(data.get("processes") or [])
    return cfg


def validate_processes(items) -> List[Dict]:
    if not isinstance(items, list):
        raise AppError("Lista de procesos no válida")
    if len(items) > MAX_PROCESSES:
        raise AppError(f"Como mucho {MAX_PROCESSES} procesos extra por aplicación")
    out, seen = [], set()
    for it in items:
        if not isinstance(it, dict):
            raise AppError("Proceso no válido")
        name = str(it.get("name") or "").strip().lower()
        if not _PROC_NAME_RE.match(name):
            raise AppError(f"Nombre de proceso no válido: «{name}» (minúsculas y números, "
                           "empieza por letra, máx. 20; p. ej. cola)")
        if name in seen:
            raise AppError(f"Hay dos procesos llamados «{name}»")
        seen.add(name)
        kind = it.get("type") or "service"
        if kind not in ("service", "timer"):
            raise AppError("Tipo de proceso no válido")
        every = it.get("every") or "1m"
        if kind == "timer" and every not in EVERY:
            raise AppError("Frecuencia no válida")
        command = str(it.get("command") or "").strip()
        validate_command(command)
        try:
            memory = int(it.get("memory") or 256)
        except (TypeError, ValueError):
            raise AppError("Memoria no válida")
        if memory not in MEMORY_OPTIONS:
            raise AppError("Memoria no permitida")
        proc = {"name": name, "type": kind, "command": command, "memory": memory}
        if kind == "timer":
            proc["every"] = every
        out.append(proc)
    return out


def app_dir(domain_root: str, cfg: Dict) -> str:
    """Carpeta de la app. Se VALIDA por su ruta real (debe caer en public_html/
    o private/ del dominio), pero se devuelve la ruta LÓGICA: con despliegue Git
    public_html es un enlace a la release activa, y la unidad y el vhost deben
    seguir a la release nueva tras cada despliegue, no quedarse en la antigua."""
    from scripts.composer_manager import resolve_workdir, ComposerError
    try:
        resolve_workdir(domain_root, os.path.join(domain_root, "public_html"), cfg["dir"])
    except ComposerError as e:
        raise AppError(str(e))
    return os.path.join(domain_root.rstrip("/"), cfg["dir"])


def static_root(domain_root: str, cfg: Dict) -> Optional[str]:
    """Ruta absoluta de la carpeta de estáticos (dentro de la app), o None."""
    if not cfg.get("static_dir"):
        return None
    base = app_dir(domain_root, cfg)
    logical = os.path.join(base, cfg["static_dir"])
    real_base = os.path.realpath(base)
    real = os.path.realpath(logical)
    if not (real == real_base or real.startswith(real_base + "/")):
        raise AppError("La carpeta de estáticos debe estar dentro de la carpeta de la aplicación")
    if real == real_base:
        raise AppError("La carpeta de estáticos no puede ser la propia carpeta de la aplicación: "
                       "se podrían descargar el binario, el .env o la base de datos.")
    if not _PATH_RE.match(logical):
        raise AppError("La ruta de estáticos tiene caracteres no admitidos (espacios…)")
    return logical


# ─────────────────────────────────────────────────────────────────────────────
# Consumo frente al plan (nº de aplicaciones y memoria reservada)
# ─────────────────────────────────────────────────────────────────────────────
def config_memory(cfg: Dict) -> int:
    """MB que reserva una aplicación: el programa + sus procesos extra."""
    return int(cfg.get("memory") or 0) + sum(int(p.get("memory") or 0)
                                             for p in cfg.get("processes") or [])


def user_usage(db, user_id: int, exclude_domain_id: Optional[int] = None) -> Dict:
    """Aplicaciones activas del usuario y memoria que tienen reservada."""
    from api.models.models_domain import Domain
    apps, memory = 0, 0
    for d in db.query(Domain).filter(Domain.user_id == user_id,
                                     Domain.app_config.isnot(None)).all():
        if exclude_domain_id is not None and d.id == exclude_domain_id:
            continue
        cfg = get_config(d)
        if cfg.get("enabled"):
            apps += 1
            memory += config_memory(cfg)
    return {"apps": apps, "memory": memory}


def check_plan(db, owner_user, domain_id: int, cfg: Dict) -> None:
    """Lanza AppError si activar/guardar `cfg` se sale del plan del dueño.
    apps_limit: 0 = el plan no incluye aplicaciones. app_memory_mb: MB que puede
    reservar entre todas (0 = sin tope)."""
    if not cfg.get("enabled"):
        return
    limit = int(getattr(owner_user, "apps_limit", 0) or 0)
    budget = int(getattr(owner_user, "app_memory_mb", 0) or 0)
    if limit <= 0:
        raise AppError("Tu plan no incluye aplicaciones.")
    used = user_usage(db, owner_user.id, exclude_domain_id=domain_id)
    if used["apps"] + 1 > limit:
        raise AppError(f"Tu plan permite {limit} aplicación(es) y ya tienes {used['apps']}.")
    need = config_memory(cfg)
    if budget > 0 and used["memory"] + need > budget:
        raise AppError(f"Memoria insuficiente en tu plan: esta aplicación reserva {need} MB, "
                       f"ya usas {used['memory']} MB y el máximo es {budget} MB.")


# ─────────────────────────────────────────────────────────────────────────────
# Cortafuegos entre clientes (nftables)
# ─────────────────────────────────────────────────────────────────────────────
# Las apps escuchan en 127.0.0.1, cerrado al exterior, pero CUALQUIER usuario del
# servidor podría conectar a ese puerto saltándose nginx (y con él el SSL, la
# contraseña del sitio, el bloqueo por país…). Una tabla propia deja llegar a
# cada puerto solo a root, a nginx y al DUEÑO de esa app (su worker puede llamar
# a su web). Tabla aparte (inet svqpanel_apps): no toca las reglas del
# cortafuegos del panel ni depende de sus includes. La regenera el panel en cada
# cambio, al arrancar y en la vigilancia periódica (un `flush ruleset` ajeno la
# borraría), así que no necesita nada en install.sh.
FW_TABLE = "svqpanel_apps"


def _fw_ruleset(pairs: List[tuple]) -> str:
    """Texto nft de la tabla. pairs = [(uid, puerto), …] de las apps activas."""
    try:
        web_uid = pwd.getpwnam("www-data").pw_uid
    except KeyError:
        web_uid = 33
    rng = f"{PORT_MIN}-{PORT_MAX}"
    elements = ""
    if pairs:
        elements = "        elements = { " + ", ".join(f"{int(u)} . {int(p)}" for u, p in sorted(set(pairs))) + " }\n"
    return (
        f"table inet {FW_TABLE}\n"
        f"delete table inet {FW_TABLE}\n"
        f"table inet {FW_TABLE} {{\n"
        f"    set owners {{\n        typeof meta skuid . tcp dport\n{elements}    }}\n"
        f"    chain output {{\n"
        f"        type filter hook output priority 0; policy accept;\n"
        f'        oifname "lo" tcp dport {rng} meta skuid {{ 0, {web_uid} }} accept\n'
        f'        oifname "lo" tcp dport {rng} meta skuid . tcp dport @owners accept\n'
        f'        oifname "lo" tcp dport {rng} reject with tcp reset\n'
        f"    }}\n}}\n"
    )


def apply_firewall(db) -> bool:
    """(Re)crea la tabla con las apps activas de la BD. Sin apps, la quita.
    Best-effort: sin nft instalado o si falla, avisa en el log y sigue."""
    nft = shutil.which("nft", path=_SYS_PATH)
    if not nft:
        return False
    from api.models.models_domain import Domain
    from api.models.models_user import User
    pairs = []
    for d in db.query(Domain).filter(Domain.app_config.isnot(None)).all():
        cfg = get_config(d)
        if not (cfg.get("enabled") and cfg.get("port")):
            continue
        u = db.query(User).filter(User.id == d.user_id).first()
        try:
            pairs.append((pwd.getpwnam(u.username).pw_uid, int(cfg["port"])))
        except (KeyError, AttributeError):
            continue
    try:
        if not pairs:
            subprocess.run([nft, "delete", "table", "inet", FW_TABLE], capture_output=True, timeout=20)
            return True
        r = subprocess.run([nft, "-f", "-"], input=_fw_ruleset(pairs), capture_output=True,
                           text=True, timeout=20)
        if r.returncode != 0:
            logger.warning(f"Cortafuegos de aplicaciones: {r.stderr.strip()[:300]}")
            return False
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Cortafuegos de aplicaciones: {e}")
        return False


def firewall_health(db) -> bool:
    """Vigilancia periódica: si hay apps y la tabla ha desaparecido (reinicio de
    nftables, `flush ruleset`…), se vuelve a poner. True si la repuso."""
    import glob
    if not glob.glob(os.path.join(UNIT_DIR, f"{UNIT_PREFIX}*.service")):
        return False
    nft = shutil.which("nft", path=_SYS_PATH)
    if not nft:
        return False
    r = subprocess.run([nft, "list", "table", "inet", FW_TABLE], capture_output=True, timeout=20)
    if r.returncode == 0:
        return False
    return apply_firewall(db)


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


def proc_unit(domain_name: str, name: str, ext: str = "service") -> str:
    return f"{UNIT_PREFIX}{domain_name}_{name}.{ext}"


def render_proc_units(domain_name: str, owner: str, workdir: str, port: int, proc: Dict) -> Dict[str, str]:
    """{nombre_de_unidad: contenido} de un proceso extra: un .service, y además
    un .timer si es de tipo "timer"."""
    if not _DOMAIN_RE.match(domain_name) or not _PROC_NAME_RE.match(proc["name"]):
        raise AppError("Nombre no válido para una unidad")
    if not _PATH_RE.match(workdir) or ".." in workdir:
        raise AppError("La carpeta de la aplicación tiene caracteres no admitidos (espacios…)")
    try:
        pw = pwd.getpwnam(owner)
    except KeyError:
        raise AppError(f"El usuario {owner} no existe en el sistema")
    argv = resolve_exec(validate_command(proc["command"]), workdir, port)
    exec_start = " ".join(_sd_quote(a) for a in argv)
    timer = proc["type"] == "timer"
    common = f"""User={owner}
Group={pw.pw_gid}
WorkingDirectory={workdir}
Environment=HOME={pw.pw_dir}
ExecStart={exec_start}
MemoryMax={int(proc['memory'])}M
CPUQuota=100%
Nice=10
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
SyslogIdentifier=app-{domain_name}-{proc['name']}"""
    head = "# Generado por SVQPanel — no editar (se regenera). Ver scripts/app_manager.py\n"
    if not timer:
        return {proc_unit(domain_name, proc["name"]): head + f"""[Unit]
Description=SVQPanel: proceso «{proc['name']}» de la aplicación de {domain_name}
After=network-online.target {unit_name(domain_name)}
StartLimitIntervalSec=300
StartLimitBurst=10

[Service]
Type=simple
{common}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""}
    return {
        proc_unit(domain_name, proc["name"]): head + f"""[Unit]
Description=SVQPanel: tarea «{proc['name']}» de la aplicación de {domain_name}

[Service]
Type=oneshot
TimeoutStartSec=3600
{common}
""",
        proc_unit(domain_name, proc["name"], "timer"): head + f"""[Unit]
Description=SVQPanel: temporizador de la tarea «{proc['name']}» de {domain_name}

[Timer]
OnCalendar={EVERY[proc['every']]}
AccuracySec=1s
Unit={proc_unit(domain_name, proc['name'])}

[Install]
WantedBy=timers.target
""",
    }


def existing_proc_units(domain_name: str) -> List[str]:
    """Ficheros de unidad de procesos extra del dominio (.service y .timer)."""
    import glob
    out = []
    rx = re.compile(rf"^{re.escape(UNIT_PREFIX + domain_name)}_[a-z][a-z0-9]{{0,19}}\.(service|timer)\Z")
    for p in glob.glob(os.path.join(UNIT_DIR, f"{UNIT_PREFIX}{glob.escape(domain_name)}_*")):
        if rx.match(os.path.basename(p)):
            out.append(os.path.basename(p))
    return sorted(out)


def _startable(units: List[str]) -> List[str]:
    """De una lista de unidades de procesos, las que se arrancan/paran: los
    .timer y los .service que NO son el oneshot de un temporizador."""
    timers = {u[:-len(".timer")] for u in units if u.endswith(".timer")}
    return [u for u in units if u.endswith(".timer") or u[:-len(".service")] not in timers]


def _remove_files(units: List[str]) -> None:
    for u in units:
        _systemctl("disable", "--now", u, timeout=120)
    for u in units:
        try:
            os.remove(os.path.join(UNIT_DIR, u))
        except OSError:
            pass
        _systemctl("reset-failed", u)


def remove_unit(domain_name: str) -> bool:
    """Para y borra la unidad de la app y las de sus procesos extra. True si
    había algo."""
    if not _DOMAIN_RE.match(domain_name):
        return False
    units = existing_proc_units(domain_name)
    if os.path.lexists(unit_path(domain_name)):
        units.append(unit_name(domain_name))
    if not units:
        return False
    _remove_files(units)
    _systemctl("daemon-reload")
    return True


def apply(domain_name: str, owner: str, domain_root: str, cfg: Dict, start: bool = True) -> Dict:
    """Deja el servicio como dice la config. Reinicia solo si la unidad cambió
    (o si no estaba en marcha)."""
    if not (cfg.get("enabled") and cfg.get("port")):
        return {"changed": remove_unit(domain_name)}
    workdir = app_dir(domain_root, cfg)
    # Se renderiza TODO antes de escribir nada: un comando inválido en un
    # proceso extra no debe dejar la app a medio aplicar.
    wanted = {unit_name(domain_name): render_unit(domain_name, owner, workdir, cfg)}
    for proc in cfg.get("processes") or []:
        wanted.update(render_proc_units(domain_name, owner, workdir, int(cfg["port"]), proc))

    changed = []
    for name, content in wanted.items():
        path = os.path.join(UNIT_DIR, name)
        try:
            with open(path, encoding="utf-8") as f:
                same = f.read() == content
        except OSError:
            same = False
        if not same:
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            changed.append(name)
    stale = [u for u in existing_proc_units(domain_name) if u not in wanted]
    if stale:
        _remove_files(stale)
    if changed or stale:
        _systemctl("daemon-reload")
    if start:
        procs = [n for n in wanted if n != unit_name(domain_name)]
        for u in [unit_name(domain_name)] + _startable(procs):
            _systemctl("enable", u)
            # Un .timer cuyo .service cambió también se reinicia.
            touched = u in changed or (u.endswith(".timer") and u[:-len(".timer")] + ".service" in changed)
            if touched:
                _systemctl("reset-failed", u)
                _systemctl("restart", u, timeout=120)
            else:
                _systemctl("start", u, timeout=120)
    return {"changed": bool(changed or stale)}


def control(domain_name: str, op: str) -> Dict:
    if op not in ("start", "stop", "restart"):
        raise AppError("Operación no soportada")
    if not os.path.lexists(unit_path(domain_name)):
        raise AppError("Este dominio no tiene una aplicación configurada")
    # La app y sus procesos extra van juntos: al subir un binario nuevo hay que
    # reiniciar también el worker, y parar la app sin parar el planificador no
    # tendría sentido.
    errors = []
    for u in [unit_name(domain_name)] + _startable(existing_proc_units(domain_name)):
        if op != "stop":
            _systemctl("reset-failed", u)
        rc, _, err = _systemctl(op, u, timeout=120)
        if rc != 0:
            errors.append(f"{u}: {err or 'falló'}")
    if errors:
        raise AppError("\n".join(errors))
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
        "processes": processes_status(domain_name),
        "active": props.get("ActiveState", "unknown"),
        "sub": props.get("SubState", ""),
        "result": props.get("Result", ""),
        "restarts": num("NRestarts") or 0,
        "memory_mb": round(mem / 1048576, 1) if mem is not None else None,
        "memory_peak_mb": round(peak / 1048576, 1) if peak is not None else None,
        "since": props.get("ActiveEnterTimestamp", ""),
        "pid": num("MainPID") or 0,
    }


def processes_status(domain_name: str) -> List[Dict]:
    units = existing_proc_units(domain_name)
    timers = {u[:-len(".timer")] for u in units if u.endswith(".timer")}
    out = []
    for u in units:
        if not u.endswith(".service"):
            continue
        base = u[:-len(".service")]
        name = base.rsplit("_", 1)[1]
        rc, txt, _ = _systemctl("show", u, "-p", "ActiveState", "-p", "NRestarts", "-p", "MemoryCurrent",
                                "-p", "Result", "-p", "ExecMainStatus", "-p", "ExecMainExitTimestamp",
                                "-p", "ActiveEnterTimestamp")
        p = dict(line.split("=", 1) for line in txt.splitlines() if "=" in line)
        mem = p.get("MemoryCurrent", "")
        item = {"name": name, "type": "timer" if base in timers else "service",
                "active": p.get("ActiveState", "unknown"), "result": p.get("Result", ""),
                "restarts": int(p["NRestarts"]) if p.get("NRestarts", "").isdigit() else 0,
                "memory_mb": round(int(mem) / 1048576, 1) if mem.isdigit() else None,
                "since": p.get("ActiveEnterTimestamp", "")}
        if base in timers:
            rc, ttxt, _ = _systemctl("show", base + ".timer", "-p", "ActiveState",
                                     "-p", "NextElapseUSecRealtime", "-p", "LastTriggerUSec")
            t = dict(line.split("=", 1) for line in ttxt.splitlines() if "=" in line)
            code = p.get("ExecMainStatus", "")
            item.update({"timer_active": t.get("ActiveState", "unknown"),
                         "last_run": t.get("LastTriggerUSec", ""),
                         "next_run": t.get("NextElapseUSecRealtime", ""),
                         "last_exit": int(code) if code.isdigit() else None})
        out.append(item)
    return out


def logs(domain_name: str, lines: int = 200, process: Optional[str] = None) -> str:
    if process:
        if not _PROC_NAME_RE.match(process):
            raise AppError("Proceso no válido")
        unit = proc_unit(domain_name, process)
    else:
        unit = unit_name(domain_name)
    if not os.path.lexists(os.path.join(UNIT_DIR, unit)):
        return ""
    lines = max(20, min(int(lines or 200), 2000))
    try:
        r = subprocess.run(["journalctl", "--no-pager", "-o", "short-iso", "-n", str(lines),
                            "-u", unit], capture_output=True, text=True, timeout=30)
        return (r.stdout or "")[-200_000:]
    except Exception as e:  # noqa: BLE001
        return f"No se pudo leer el journal: {e}"


# ─────────────────────────────────────────────────────────────────────────────
# Ciclo de vida (suspender / borrar / arranque del panel)
# ─────────────────────────────────────────────────────────────────────────────
def stop_domain(domain_name: str) -> None:
    """Suspensión: para la app y evita que un reinicio del servidor la levante."""
    if _DOMAIN_RE.match(domain_name) and os.path.lexists(unit_path(domain_name)):
        for u in [unit_name(domain_name)] + _startable(existing_proc_units(domain_name)):
            _systemctl("disable", "--now", u, timeout=120)


def start_domain(domain_name: str) -> None:
    if _DOMAIN_RE.match(domain_name) and os.path.lexists(unit_path(domain_name)):
        for u in [unit_name(domain_name)] + _startable(existing_proc_units(domain_name)):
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
        name = os.path.basename(p)[len(UNIT_PREFIX):-len(".service")].split("_", 1)[0]
        if name in known and name not in wanted:
            remove_unit(name)
            report["orphans"] += 1
    apply_firewall(db)
    return report
