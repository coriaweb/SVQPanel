"""
PostgreSQL para clientes: una instancia APARTE de la del panel.

El panel guarda sus datos en PostgreSQL (clúster `main`, puerto 5432). Crear las
bases de los clientes ahí mismo sería lo fácil, pero:
  - PostgreSQL tiene un máximo de conexiones POR INSTANCIA: una app de cliente
    que las agote (bucle, fallo, ataque) dejaría al panel sin poder conectar a
    su propia base → panel caído.
  - Todos los roles de una instancia ven los nombres de todas sus bases y
    roles: los clientes verían la base del panel y estarían a una contraseña.

Por eso los clientes van en un SEGUNDO clúster, `svqclients`, en otro puerto
(5433 por defecto), creado con las herramientas de Debian (pg_createcluster).
Conexiones, memoria, reinicios y roles son independientes; desde ahí la base
del panel ni se ve ni se alcanza.

Componente OPCIONAL y bajo demanda (como MariaDB): install() lo crea cuando el
admin lo activa (botón del panel o `python -m api.cli pg_clients_install`, que
es lo que llama install.sh). Idempotente.

Aislamiento entre clientes:
  - Cada base tiene su rol dueño; CONNECT revocado a PUBLIC en TODAS las bases
    (incluidas postgres y template1), así un rol solo entra en la suya.
  - Roles sin SUPERUSER/CREATEDB/CREATEROLE/REPLICATION y con CONNECTION LIMIT.
  - Solo escucha en localhost; contraseñas SCRAM-SHA-256.

Administración: el panel (root) entra por el socket como `postgres` (peer).
El SQL va SIEMPRE por stdin (nada de contraseñas en la línea de comandos) y los
identificadores se validan con una lista blanca antes de entrecomillarlos.
"""

import glob
import logging
import os
import re
import socket
import subprocess
import time
from typing import Dict, Iterator, List, Optional

logger = logging.getLogger(__name__)

CLUSTER = "svqclients"
DEFAULT_PORT = 5433
DEFAULT_CONN_LIMIT = 20
MAX_CONNECTIONS = 100
_ENV = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C.UTF-8"}

# Identificador PostgreSQL seguro: minúsculas, dígitos y _, hasta 63 bytes.
_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}\Z")
# Nombres que nunca puede tener una base o rol de cliente.
_RESERVED = {"postgres", "template0", "template1", "public", "pg_database_owner"}


class PgError(RuntimeError):
    """Error legible (el endpoint lo da como 4xx/5xx)."""


def ident(name: str, what: str = "nombre") -> str:
    """Valida un identificador y lo devuelve entre comillas dobles."""
    if not _IDENT_RE.match(name or "") or name in _RESERVED or name.startswith("pg_"):
        raise PgError(f"{what.capitalize()} no válido: «{name}»")
    return f'"{name}"'


def literal(value: str) -> str:
    """Literal SQL entre comillas simples (standard_conforming_strings=on)."""
    if "\x00" in value:
        raise PgError("Valor con byte nulo")
    return "'" + value.replace("'", "''") + "'"


# ─────────────────────────────────────────────────────────────────────────────
# Instancia
# ─────────────────────────────────────────────────────────────────────────────
def _run(cmd: List[str], input_text: Optional[str] = None, timeout: int = 120):
    try:
        r = subprocess.run(cmd, input=input_text, capture_output=True, text=True,
                           timeout=timeout, env={**os.environ, **_ENV}, cwd="/")
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except subprocess.TimeoutExpired:
        return -1, "", f"timeout tras {timeout}s"
    except Exception as e:  # noqa: BLE001
        return -1, "", str(e)


def cluster_conf_dir() -> Optional[str]:
    """/etc/postgresql/{ver}/svqclients si la instancia existe (la más nueva)."""
    dirs = sorted(glob.glob(f"/etc/postgresql/*/{CLUSTER}"),
                  key=lambda p: int(p.split("/")[3]) if p.split("/")[3].isdigit() else 0)
    return dirs[-1] if dirs else None


def enabled() -> bool:
    return cluster_conf_dir() is not None


def version() -> Optional[str]:
    d = cluster_conf_dir()
    return d.split("/")[3] if d else None


def port() -> int:
    d = cluster_conf_dir()
    if d:
        for f in (os.path.join(d, "conf.d", "00-svqpanel.conf"), os.path.join(d, "postgresql.conf")):
            try:
                for line in open(f, encoding="utf-8", errors="replace"):
                    m = re.match(r"^\s*port\s*=\s*(\d+)", line)
                    if m:
                        return int(m.group(1))
            except OSError:
                continue
    return DEFAULT_PORT


def _installed_major() -> str:
    """Versión mayor de PostgreSQL instalada (la del panel): la más nueva."""
    vers = [os.path.basename(p) for p in glob.glob("/usr/lib/postgresql/*")
            if os.path.basename(p).isdigit() and os.path.exists(os.path.join(p, "bin", "postgres"))]
    if not vers:
        raise PgError("PostgreSQL no está instalado en este servidor")
    return max(vers, key=int)


def _port_free(p: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", p))
        return True
    except OSError:
        return False
    finally:
        s.close()


HBA = """# Generado por SVQPanel (scripts/pg_clients.py) — instancia de CLIENTES.
# El panel administra por el socket como postgres (peer). Los clientes entran
# con contraseña (SCRAM) por TCP, solo desde el propio servidor. Que cada rol
# solo pueda entrar en SU base lo garantiza el REVOKE CONNECT ... FROM PUBLIC.
#
# 2.ª línea: por el socket, el usuario del SISTEMA postgres (y solo él: ver
# pg_ident.conf) puede abrir sesión como cualquier rol de cliente sin su
# contraseña. El panel lo usa para RESTAURAR e IMPORTAR volcados conectado
# como el dueño de la base y no como superusuario: un volcado manipulado con
# `RESET ROLE` o `COPY ... TO PROGRAM` no encuentra privilegios que recuperar.
# No da nada nuevo: ese usuario del sistema ya es el administrador de la instancia.
local   all   postgres                 peer
local   all   all                      peer map=svqpanel
host    all   all      127.0.0.1/32    scram-sha-256
host    all   all      ::1/128         scram-sha-256
"""

IDENT = """# Generado por SVQPanel (scripts/pg_clients.py) — ver pg_hba.conf.
# postgres: restaurar/importar volcados conectado como el dueño de la base.
# root: el propio panel (corre como root), para el explorador de tablas, que
#       abre la sesión como el rol del cliente y así solo ve y toca lo suyo.
# Ninguno de los dos gana nada: ambos ya administran la instancia.
# MAPA        USUARIO DEL SISTEMA   ROL DE POSTGRESQL
svqpanel      postgres              all
svqpanel      root                  all
"""


def _conf(p: int, public: bool = False) -> str:
    # Solo se escucha fuera de localhost si algún cliente tiene una IP remota
    # autorizada; quién entra lo deciden pg_hba (por base, rol e IP) y el cortafuegos.
    listen = "*" if public else "localhost"
    return f"""# Generado por SVQPanel (scripts/pg_clients.py) — instancia de CLIENTES.
listen_addresses = '{listen}'
port = {p}
max_connections = {MAX_CONNECTIONS}
password_encryption = 'scram-sha-256'
shared_buffers = '128MB'
# Una transacción abierta y olvidada bloquea tablas y el autovacuum.
idle_in_transaction_session_timeout = '15min'
# Sin esto, un fallo en CREATE/ALTER ROLE dejaría la contraseña en el log.
log_min_error_statement = 'panic'
"""


def psql(sql: str, dbname: str = "postgres", timeout: int = 120) -> str:
    """Ejecuta SQL como postgres en la instancia de clientes (SQL por stdin)."""
    if not enabled():
        raise PgError("PostgreSQL para clientes no está activado en este servidor")
    rc, out, err = _run(["runuser", "-u", "postgres", "--", "psql", "-p", str(port()), "-d", dbname,
                         "-v", "ON_ERROR_STOP=1", "-qAtX", "-f", "-"], input_text=sql, timeout=timeout)
    if rc != 0:
        raise PgError((err or out or f"psql falló ({rc})").splitlines()[-1][:300])
    return out


def remote_entries() -> Optional[List[tuple]]:
    """[(base, rol, ip)] autorizados a conectar desde fuera, leídos de la BD del
    panel. None si no se pudo leer (entonces NO se toca la configuración: mejor
    dejarla como está que cerrar o abrir accesos por un fallo de lectura)."""
    import ipaddress
    try:
        from api.models.database import SessionLocal
        from api.models.models_client_pg import ClientPgDatabase, ClientPgRemoteHost
        db = SessionLocal()
        try:
            rows = (db.query(ClientPgDatabase.db_name, ClientPgDatabase.db_user, ClientPgRemoteHost.ip)
                      .join(ClientPgRemoteHost, ClientPgRemoteHost.database_id == ClientPgDatabase.id).all())
        finally:
            db.close()
    except Exception:  # noqa: BLE001
        logger.exception("No se pudieron leer las IPs remotas de PostgreSQL")
        return None
    out = []
    for name, user, ip in rows:
        try:
            addr = ipaddress.ip_address(ip)
            ident(name)
            ident(user)
        except (ValueError, PgError):
            continue
        if addr.version == 4 and not (addr.is_unspecified or addr.is_loopback):
            out.append((name, user, str(addr)))
    return sorted(set(out))


def hba_content(entries: List[tuple]) -> str:
    """pg_hba completo: la base fija + una línea por (base, rol, IP) remota.
    hostssl: desde fuera SIEMPRE cifrado; cada IP solo entra en SU base con SU rol."""
    if not entries:
        return HBA
    lines = ["", "# Acceso remoto autorizado desde el panel (una línea por base, usuario e IP)."]
    lines += [f"hostssl {name}   {user}   {ip}/32   scram-sha-256" for name, user, ip in entries]
    return HBA + "\n".join(lines) + "\n"


def ensure_config() -> Dict[str, bool]:
    """Deja conf.d, pg_hba.conf y pg_ident.conf como los quiere el panel.
    Devuelve qué cambió: {"conf": bool, "auth": bool}. No reinicia nada."""
    d = cluster_conf_dir()
    if not d:
        raise PgError("PostgreSQL para clientes no está activado en este servidor")
    os.makedirs(os.path.join(d, "conf.d"), exist_ok=True)
    changed = {"conf": False, "auth": False}
    entries = remote_entries()
    files = [("auth", os.path.join(d, "pg_ident.conf"), IDENT)]
    if entries is not None:
        files += [("conf", os.path.join(d, "conf.d", "00-svqpanel.conf"), _conf(port(), public=bool(entries))),
                  ("auth", os.path.join(d, "pg_hba.conf"), hba_content(entries))]
    for kind, path, content in files:
        try:
            same = open(path, encoding="utf-8").read() == content
        except OSError:
            same = False
        if not same:
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            _run(["chown", "postgres:postgres", path])
            os.chmod(path, 0o640)
            changed[kind] = True
    return changed


def ensure_auth() -> None:
    """Antes de restaurar/importar: si pg_hba/pg_ident no estaban al día (una
    instancia creada con una versión anterior del panel), se corrigen y se
    recargan en caliente (sin cortar conexiones)."""
    ch = ensure_config()
    if ch["conf"] or ch["auth"]:
        rc, _, err = _run(["systemctl", "restart" if ch["conf"] else "reload",
                           f"postgresql@{version()}-{CLUSTER}"], timeout=180)
        if rc != 0:
            raise PgError(f"No se pudo recargar la instancia: {err[-200:]}")
        time.sleep(1)


# ── Cortafuegos del acceso remoto ───────────────────────────────────────────
# La regla que abre el puerto a cada IP autorizada la mantiene el panel EN VIVO
# en la tabla del cortafuegos (inet svqpanel), marcada con un comentario. No se
# escribe en ningún fichero del cortafuegos: una recarga o un reinicio la borra
# y el panel la repone (al arrancar, tras cada recarga y en la vigilancia
# periódica). Si falta, el acceso remoto queda CERRADO, nunca abierto; y aunque
# el puerto estuviera abierto, pg_hba sigue sin dejar entrar a otra IP.
FW_COMMENT = "svq-pgsql-remote"
_NFT = "/usr/sbin/nft"


def sync_firewall(entries: Optional[List[tuple]] = None) -> bool:
    """Deja en el cortafuegos exactamente una regla por IP autorizada. True si
    cambió algo. Sin la tabla del panel (servidor sin cortafuegos), no hace nada."""
    if not enabled() or not os.path.exists(_NFT):
        return False
    if entries is None:
        entries = remote_entries()
    if entries is None:
        return False
    rc, out, _ = _run([_NFT, "-a", "list", "chain", "inet", "svqpanel", "input"], timeout=20)
    if rc != 0:
        return False
    p = port()
    want = {ip for _, _, ip in entries}
    have: Dict[str, List[str]] = {}
    stale: List[str] = []
    for line in out.splitlines():
        if FW_COMMENT not in line:
            continue
        m_ip = re.search(r"ip saddr (\d+\.\d+\.\d+\.\d+)\b", line)
        m_h = re.search(r"# handle (\d+)", line)
        if not m_h:
            continue
        ok = bool(m_ip) and m_ip.group(1) in want and f"tcp dport {p} " in line + " "
        if ok and m_ip.group(1) not in have:
            have[m_ip.group(1)] = [m_h.group(1)]
        else:
            stale.append(m_h.group(1))       # IP revocada, puerto viejo o regla repetida
    changed = False
    for h in stale:
        _run([_NFT, "delete", "rule", "inet", "svqpanel", "input", "handle", h], timeout=20)
        changed = True
    for ip in sorted(want - set(have)):
        rc, _, err = _run([_NFT, "insert", "rule", "inet", "svqpanel", "input", "ip", "saddr", ip,
                           "tcp", "dport", str(p), "accept", "comment", f'"{FW_COMMENT}"'], timeout=20)
        if rc != 0:
            raise PgError(f"No se pudo abrir el cortafuegos a {ip}: {err[-200:]}")
        changed = True
    return changed


def sync_remote() -> None:
    """Aplica el acceso remoto tal como está en la BD del panel: pg_hba +
    escucha (con recarga o reinicio si hace falta) y cortafuegos."""
    ensure_auth()
    sync_firewall()


def install() -> Dict:
    """Crea (o repara) la instancia de clientes. Idempotente."""
    ver = version() or _installed_major()
    created = False
    if not enabled():
        p = next((c for c in range(DEFAULT_PORT, DEFAULT_PORT + 20) if _port_free(c)), None)
        if p is None:
            raise PgError("No hay un puerto libre para la instancia de clientes")
        rc, out, err = _run(["pg_createcluster", ver, CLUSTER, "--port", str(p), "--start-conf", "auto",
                             "--", "--auth-local=peer", "--auth-host=scram-sha-256",
                             "--encoding=UTF8", "--locale=C.UTF-8"], timeout=300)
        if rc != 0:
            raise PgError(f"pg_createcluster falló: {(err or out)[-300:]}")
        created = True
    p = port()
    ch = ensure_config()
    changed = created or ch["conf"] or ch["auth"]
    unit = f"postgresql@{ver}-{CLUSTER}"
    if created:
        _run(["systemctl", "daemon-reload"])   # la unidad la genera postgresql-common
    _run(["systemctl", "enable", unit])
    rc, _, err = _run(["systemctl", "restart" if changed else "start", unit], timeout=180)
    if rc != 0:
        raise PgError(f"No se pudo arrancar la instancia: {err[-300:]}")
    # Nadie entra en las bases del sistema salvo postgres.
    psql("REVOKE CONNECT ON DATABASE postgres FROM PUBLIC;\n"
         "REVOKE CONNECT ON DATABASE template1 FROM PUBLIC;\n")
    return {"created": created, "version": ver, "port": p}


def status() -> Dict:
    if not enabled():
        return {"enabled": False}
    ver, p = version(), port()
    rc, out, _ = _run(["systemctl", "is-active", f"postgresql@{ver}-{CLUSTER}"])
    info = {"enabled": True, "version": ver, "port": p, "host": "127.0.0.1", "running": out == "active",
            "max_connections": MAX_CONNECTIONS}
    if info["running"]:
        try:
            row = psql("SELECT version(), (SELECT count(*) FROM pg_stat_activity WHERE datname IS NOT NULL);")
            full, used = row.rsplit("|", 1)
            m = re.search(r"PostgreSQL\s+([\d.]+)", full)
            info["full_version"] = m.group(1) if m else ver
            info["connections"] = int(used)
        except (PgError, ValueError):
            pass
    return info


# ─────────────────────────────────────────────────────────────────────────────
# Bases y roles de clientes
# ─────────────────────────────────────────────────────────────────────────────
# Verificador SCRAM tal como lo guarda PostgreSQL (pg_authid.rolpassword). Pasado
# como PASSWORD, PostgreSQL lo almacena tal cual: sirve para migrar un rol a
# otro servidor conservando su contraseña SIN conocerla.
_SCRAM_RE = re.compile(r"^SCRAM-SHA-256\$\d{1,7}:[A-Za-z0-9+/=]{1,200}\$[A-Za-z0-9+/=]{1,200}:[A-Za-z0-9+/=]{1,200}\Z")


def is_scram_verifier(value: str) -> bool:
    return bool(_SCRAM_RE.match(value or ""))


def roles_info(names: List[str]) -> List[Dict]:
    """[{name, password (verificador SCRAM o None), conn_limit, can_login}] de
    los roles pedidos. Para el migrador entre servidores."""
    out = []
    for n in names:
        ident(n, "usuario")
        row = psql("SELECT coalesce(rolpassword, ''), rolconnlimit, rolcanlogin FROM pg_authid "
                   f"WHERE rolname = {literal(n)};")
        if not row:
            continue
        pw, limit, login = row.split("|")
        out.append({"name": n, "password": pw if is_scram_verifier(pw) else None,
                    "conn_limit": int(limit), "can_login": login == "t"})
    return out


def exists(kind: str, name: str) -> bool:
    """¿Existe ya esa base («db») o ese rol («role») en la instancia?"""
    q = ("SELECT 1 FROM pg_database WHERE datname = " if kind == "db"
         else "SELECT 1 FROM pg_roles WHERE rolname = ") + literal(name) + ";"
    return bool(psql(q))


def create_database(db_name: str, db_user: str, password: str,
                    conn_limit: int = DEFAULT_CONN_LIMIT) -> None:
    """Rol + base (dueño = el rol). Si algo falla, no deja restos.
    `password` puede ser la contraseña o un verificador SCRAM (migración)."""
    d, u = ident(db_name, "nombre de base"), ident(db_user, "usuario")
    limit = max(1, min(int(conn_limit), MAX_CONNECTIONS - 10))
    if psql(f"SELECT 1 FROM pg_database WHERE datname = {literal(db_name)};"):
        raise PgError(f"La base de datos «{db_name}» ya existe")
    if psql(f"SELECT 1 FROM pg_roles WHERE rolname = {literal(db_user)};"):
        raise PgError(f"El usuario «{db_user}» ya existe")
    psql(f"CREATE ROLE {u} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
         f"CONNECTION LIMIT {limit} PASSWORD {literal(password)};")
    try:
        # template0: base limpia, sin lo que alguien hubiera metido en template1.
        psql(f"CREATE DATABASE {d} OWNER {u} ENCODING 'UTF8' TEMPLATE template0;\n"
             f"REVOKE ALL ON DATABASE {d} FROM PUBLIC;\n")
    except PgError:
        try:
            psql(f"DROP DATABASE IF EXISTS {d};\nDROP ROLE IF EXISTS {u};")
        except PgError:
            pass
        raise


def drop_database(db_name: str, db_user: str) -> None:
    """Borra la base (echando a quien esté conectado) y su rol. Idempotente."""
    d, u = ident(db_name, "nombre de base"), ident(db_user, "usuario")
    psql(f"DROP DATABASE IF EXISTS {d} WITH (FORCE);", timeout=300)
    psql(f"DROP ROLE IF EXISTS {u};")


def set_password(db_user: str, password: str) -> None:
    psql(f"ALTER ROLE {ident(db_user, 'usuario')} PASSWORD {literal(password)};")


def set_login(db_user: str, allowed: bool) -> None:
    """Suspender/reactivar: sin LOGIN no entra nadie; al suspender se cortan
    además las conexiones abiertas."""
    u = ident(db_user, "usuario")
    psql(f"ALTER ROLE {u} {'LOGIN' if allowed else 'NOLOGIN'};")
    if not allowed:
        psql(f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = {literal(db_user)};")


def sizes() -> Dict[str, int]:
    """{base: tamaño en MB} de todas las bases de clientes."""
    out = psql("SELECT datname, pg_database_size(datname) FROM pg_database "
               "WHERE NOT datistemplate AND datname <> 'postgres';")
    res = {}
    for line in out.splitlines():
        name, _, size = line.partition("|")
        if size.isdigit():
            res[name] = int(size) // (1024 * 1024)
    return res


def dump_argv(db_name: str) -> List[str]:
    """Comando que vuelca una base a SQL por la salida estándar. --no-owner y
    --no-acl: el volcado se puede restaurar en otra base o servidor, con otro rol."""
    ident(db_name, "nombre de base")
    return ["runuser", "-u", "postgres", "--", "pg_dump", "-p", str(port()),
            "--no-owner", "--no-acl", db_name]


def owner_of(db_name: str) -> Optional[str]:
    """Rol dueño de la base en PostgreSQL, o None si la base no existe."""
    out = psql(f"SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = {literal(db_name)};")
    return out.strip() or None


def _panel_owner(db_name: str) -> Optional[str]:
    """Rol que el PANEL tiene registrado para esa base (por si se borró en PostgreSQL)."""
    try:
        from api.models.database import SessionLocal
        from api.models.models_client_pg import ClientPgDatabase
        db = SessionLocal()
        try:
            r = db.query(ClientPgDatabase).filter(ClientPgDatabase.db_name == db_name).first()
            return r.db_user if r else None
        finally:
            db.close()
    except Exception:  # noqa: BLE001
        return None


def restore_from_argv(db_name: str, source_argv: List[str], timeout: int = 7200,
                      source_env: Optional[Dict[str, str]] = None) -> None:
    """Sustituye el contenido de una base por el SQL que escribe `source_argv`
    (zstd -dc fichero, gzip -dc, cat…).

    Fiable por construcción:
      1. Se carga en una base TEMPORAL. Si la carga falla, la base actual queda
         intacta y la temporal se borra.
      2. La carga se hace conectado COMO EL ROL DUEÑO (no como postgres): un
         volcado manipulado no puede recuperar privilegios de superusuario.
      3. Solo si todo fue bien se sustituye la base por la temporal.
    La base debe existir en el panel: no se crean bases ni roles desde un volcado.
    """
    d = ident(db_name, "nombre de base")
    owner = owner_of(db_name) or _panel_owner(db_name)
    if not owner:
        raise PgError(f"La base «{db_name}» no existe en el panel: créala primero y vuelve a restaurar.")
    u = ident(owner, "usuario")
    row = psql(f"SELECT rolcanlogin FROM pg_roles WHERE rolname = {literal(owner)};")
    if not row:
        raise PgError(f"El usuario «{owner}» de la base «{db_name}» ya no existe.")
    if row.strip() != "t":
        raise PgError(f"La base «{db_name}» está suspendida: reactívala antes de restaurar.")
    ensure_auth()
    tmp_name = f"svqrestore_{os.getpid()}_{int(time.time())}"
    tmp = ident(tmp_name)
    psql(f"DROP DATABASE IF EXISTS {tmp} WITH (FORCE);\n"
         f"CREATE DATABASE {tmp} OWNER {u} ENCODING 'UTF8' TEMPLATE template0;\n"
         f"REVOKE ALL ON DATABASE {tmp} FROM PUBLIC;\n")
    env = {**os.environ, **_ENV}
    error = None
    try:
        # source_env: variables extra SOLO para el origen (p. ej. SSHPASS del migrador).
        src = subprocess.Popen(source_argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               env={**env, **(source_env or {})}, cwd="/")
        load = subprocess.Popen(
            ["runuser", "-u", "postgres", "--", "psql", "-p", str(port()), "-U", owner, "-d", tmp_name,
             "-v", "ON_ERROR_STOP=1", "-qX", "-f", "-"],
            stdin=src.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env, cwd="/")
        src.stdout.close()
        try:
            _, err = load.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            load.kill()
            src.kill()
            _, err = load.communicate()
            error = f"la carga superó {timeout // 60} minutos"
        rc_src = src.wait()
        if not error and load.returncode != 0:
            lines = [l for l in (err or b"").decode(errors="replace").splitlines() if l.strip()]
            error = (lines[-1] if lines else f"psql terminó con código {load.returncode}")[:300]
        if not error and rc_src != 0:
            error = "no se pudo leer o descomprimir el volcado"
    except Exception as e:  # noqa: BLE001
        error = str(e)
    if error:
        try:
            psql(f"DROP DATABASE IF EXISTS {tmp} WITH (FORCE);")
        except PgError:
            pass
        raise PgError(f"No se restauró «{db_name}» (sus datos actuales no se han tocado): {error}")
    # Sustitución: la base temporal, ya completa, pasa a ser la base.
    psql(f"DROP DATABASE IF EXISTS {d} WITH (FORCE);", timeout=300)
    psql(f"ALTER DATABASE {tmp} RENAME TO {d};")


def dump_stream(db_name: str, chunk: int = 65536) -> Iterator[bytes]:
    """Volcado SQL comprimido (gzip) en streaming, sin tocar disco. --no-owner y
    --no-acl para que se pueda restaurar en otra base/servidor con otro rol."""
    ident(db_name, "nombre de base")
    dump = subprocess.Popen(
        ["runuser", "-u", "postgres", "--", "pg_dump", "-p", str(port()), "--no-owner", "--no-acl", db_name],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={**os.environ, **_ENV}, cwd="/")
    gz = subprocess.Popen(["gzip", "-c"], stdin=dump.stdout, stdout=subprocess.PIPE,
                          env={**os.environ, **_ENV}, cwd="/")
    dump.stdout.close()
    try:
        while True:
            data = gz.stdout.read(chunk)
            if not data:
                break
            yield data
    finally:
        gz.stdout.close()
        gz.wait()
        dump.wait()


# ─────────────────────────────────────────────────────────────────────────────
# Explorador (ver tablas y ejecutar consultas desde el panel)
# ─────────────────────────────────────────────────────────────────────────────
# En vez de instalar una herramienta web aparte (otra aplicación PHP expuesta a
# internet y otro bloque en el vhost del panel), las consultas se ejecutan desde
# el propio panel, tras su autenticación. La sesión se abre COMO EL ROL DUEÑO
# (socket + mapa svqpanel de pg_ident), nunca como superusuario: la consulta
# tiene exactamente los permisos del cliente. Límites para que una consulta
# pesada no ate un hilo del panel ni devuelva un resultado inmanejable.
QUERY_MAX_ROWS = 500
QUERY_MAX_CELL = 2000
QUERY_TIMEOUT = 20          # segundos por consulta
QUERY_MAX_SQL = 100_000     # caracteres
SOCKET_DIR = "/var/run/postgresql"


def _cell(v):
    """Valor de una celda listo para JSON (y recortado si es enorme)."""
    if v is None or isinstance(v, (bool, int)):
        return v
    if isinstance(v, float):
        return v if v == v and v not in (float("inf"), float("-inf")) else str(v)
    if isinstance(v, (bytes, bytearray, memoryview)):
        b = bytes(v)
        text = "\\x" + b[:QUERY_MAX_CELL // 2].hex()
        return text + ("…" if len(b) > QUERY_MAX_CELL // 2 else "")
    text = v if isinstance(v, str) else str(v)
    return text if len(text) <= QUERY_MAX_CELL else text[:QUERY_MAX_CELL] + "…"


def _connect(db_name: str, role: str):
    import psycopg2
    return psycopg2.connect(
        host=SOCKET_DIR, port=port(), dbname=db_name, user=role, connect_timeout=5,
        application_name="svqpanel-explorador",
        options=f"-c statement_timeout={QUERY_TIMEOUT * 1000} -c lock_timeout=5000 "
                "-c idle_in_transaction_session_timeout=30000")


def run_query(db_name: str, role: str, sql, params=None, max_rows: int = QUERY_MAX_ROWS) -> Dict:
    """Ejecuta SQL en `db_name` como `role` y devuelve
    {columns, rows, row_count, truncated, status, elapsed_ms} o {error}.
    `sql` puede ser texto o un objeto psycopg2.sql (para identificadores)."""
    import threading
    import psycopg2
    ident(db_name, "nombre de base")
    ident(role, "usuario")
    if isinstance(sql, str):
        if not sql.strip():
            raise PgError("Escribe una consulta.")
        if len(sql) > QUERY_MAX_SQL:
            raise PgError("La consulta es demasiado larga.")
        if "\x00" in sql:
            raise PgError("La consulta contiene un byte nulo.")
    if not enabled():
        raise PgError("PostgreSQL para clientes no está activado en este servidor")
    try:
        conn = _connect(db_name, role)
    except psycopg2.OperationalError as e:
        msg = str(e)
        if "Peer authentication failed" in msg or "no pg_hba.conf entry" in msg:
            ensure_auth()               # instancia creada con una versión anterior del panel
            try:
                conn = _connect(db_name, role)
            except psycopg2.OperationalError as e2:
                raise PgError(_short(e2))
        elif "is not permitted to log in" in msg:
            raise PgError("La base de datos está suspendida.")
        else:
            raise PgError(_short(e))
    # Tope duro: la consulta podría subirse su propio statement_timeout. Pasado
    # el margen se cancela desde fuera.
    timer = threading.Timer(QUERY_TIMEOUT + 3, lambda: _safe_cancel(conn))
    timer.daemon = True
    start = time.time()
    try:
        conn.autocommit = True
        timer.start()
        with conn.cursor() as cur:
            try:
                cur.execute(sql, params)
            except psycopg2.Error as e:
                return {"error": _short(e), "elapsed_ms": int((time.time() - start) * 1000)}
            out = {"columns": [], "rows": [], "truncated": False,
                   "row_count": cur.rowcount if cur.rowcount is not None else -1,
                   "status": cur.statusmessage or ""}
            if cur.description:
                out["columns"] = [d[0] for d in cur.description]
                rows = cur.fetchmany(max_rows + 1)
                out["truncated"] = len(rows) > max_rows
                out["rows"] = [[_cell(v) for v in r] for r in rows[:max_rows]]
            out["elapsed_ms"] = int((time.time() - start) * 1000)
            return out
    finally:
        timer.cancel()
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def _safe_cancel(conn) -> None:
    try:
        conn.cancel()
    except Exception:  # noqa: BLE001
        pass


def _short(e) -> str:
    text = (getattr(e, "pgerror", None) or str(e) or "error").strip()
    return text[:600]


_TABLES_SQL = """
SELECT n.nspname AS esquema, c.relname AS nombre,
       CASE c.relkind WHEN 'r' THEN 'tabla' WHEN 'p' THEN 'tabla' WHEN 'v' THEN 'vista'
                      WHEN 'm' THEN 'vista materializada' END AS tipo,
       GREATEST(c.reltuples, 0)::bigint AS filas_aprox,
       pg_total_relation_size(c.oid) AS bytes
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'v', 'm')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname !~ '^pg_toast'
ORDER BY 1, 2
"""


def list_tables(db_name: str, role: str) -> List[Dict]:
    res = run_query(db_name, role, _TABLES_SQL, max_rows=2000)
    if res.get("error"):
        raise PgError(res["error"])
    return [dict(zip(("schema", "name", "kind", "rows_estimate", "bytes"), r)) for r in res["rows"]]


def table_rows(db_name: str, role: str, schema: str, table: str, offset: int = 0, limit: int = 100) -> Dict:
    """Filas de una tabla. El nombre se entrecomilla con psycopg2.sql (admite
    cualquier nombre que el cliente haya creado, sin posibilidad de inyección)."""
    from psycopg2 import sql as pgsql
    for part in (schema, table):
        if not part or len(part) > 200 or "\x00" in part:
            raise PgError("Nombre de tabla no válido")
    limit = max(1, min(int(limit), QUERY_MAX_ROWS))
    offset = max(0, int(offset))
    q = pgsql.SQL("SELECT * FROM {}.{} LIMIT %s OFFSET %s").format(pgsql.Identifier(schema),
                                                                  pgsql.Identifier(table))
    return run_query(db_name, role, q, params=(limit, offset), max_rows=limit)
