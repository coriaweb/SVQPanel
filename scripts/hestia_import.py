"""
Importador de backups de HestiaCP (y Vesta) para SVQPanel.

Un backup de Hestia es un .tar por usuario (lo genera `v-backup-user`) con esta
estructura (los .conf son líneas KEY='value', NO se hacen source de shell):

    ./hestia            (o ./vesta)  → identificador del sistema de origen
    ./web/{domain}/hestia/web.conf            DOMAIN, IP, ALIAS, CUSTOM_DOCROOT,
                                              REDIRECT, SSL, LETSENCRYPT, BACKEND…
    ./web/{domain}/domain_data.tar.{gz,zst}   contenido del dominio (public_html…)
    ./web/{domain}/conf/  + *.crt/*.key/*.pem certificados SSL
    ./db/{database}/hestia/db.conf            DB, DBUSER, MD5(hash), HOST, TYPE,
                                              CHARSET
    ./db/{database}/{db}.{type}.sql.{gz,zst}  dump SQL
    ./mail/{domain}/hestia/mail.conf          líneas ACCOUNT='' MD5='' QUOTA=''…
    ./mail/{domain}/accounts.tar.{gz,zst}     maildirs de las cuentas
    ./dns/{domain}/hestia/dns.conf            DOMAIN, IP, TPL, TTL, SOA…
    ./dns/{domain}/hestia/{domain}.conf       registros DNS (RECORD='' TYPE=''…)

Esta primera fase implementa SOLO el análisis (parse + manifiesto + detección de
conflictos). NO toca el sistema. La importación real se añade en fases siguientes.

Seguridad: el .tar viene de una fuente no confiable. La extracción valida que
ningún miembro escape del directorio destino (path traversal).
"""

import os
import re
import inspect
import shutil
import tarfile
import tempfile
import logging
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

# Dir en disco real para extraer el backup (NO /tmp: suele ser un tmpfs pequeño
# que un backup de varios GB llena → "No space left on device", además de comer
# RAM). Misma ubicación que usa la capa de rutas (MIGRATION_TMP_DIR). Si no se
# puede crear, devolvemos None y tempfile usa su default.
_MIGRATION_TMP_DIR = "/var/lib/svqpanel/migration-tmp"


def _tmp_dir():
    try:
        os.makedirs(_MIGRATION_TMP_DIR, mode=0o700, exist_ok=True)
        return _MIGRATION_TMP_DIR
    except OSError:
        return None


class HestiaImportError(RuntimeError):
    """Error legible del importador (el endpoint lo traduce a 4xx)."""


# ─────────────────────────────────────────────────────────────────────────────
# Parser de ficheros .conf de Hestia (KEY='value' KEY2='value2' …)
# ─────────────────────────────────────────────────────────────────────────────
# Una línea puede contener varios pares KEY='value' (p. ej. mail.conf por cuenta)
# o un único par por línea. Capturamos todos los pares de la línea.
_KV_RE = re.compile(r"([A-Z0-9_]+)='((?:[^'\\]|\\.)*)'")


def parse_conf_line(line: str) -> Dict[str, str]:
    """Devuelve {KEY: value} de todos los pares KEY='value' de una línea."""
    out: Dict[str, str] = {}
    for m in _KV_RE.finditer(line):
        out[m.group(1)] = m.group(2).replace("\\'", "'")
    return out


def parse_conf_single(text: str) -> Dict[str, str]:
    """Parsea un .conf de un solo objeto (web.conf, db.conf, dns.conf).

    Junta los pares de TODAS las líneas en un único dict (estos ficheros suelen
    tener una sola línea, pero por robustez recorremos todas).
    """
    out: Dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        out.update(parse_conf_line(line))
    return out


def parse_conf_multi(text: str, key_field: str) -> List[Dict[str, str]]:
    """Parsea un .conf con varios objetos (uno por línea), p. ej. mail accounts.

    Devuelve una lista de dicts; solo las líneas que contienen `key_field`.
    """
    items: List[Dict[str, str]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        kv = parse_conf_line(line)
        if key_field in kv:
            items.append(kv)
    return items


# ─────────────────────────────────────────────────────────────────────────────
# Parser de ficheros de zona BIND (cPanel guarda dnszones/{dominio}.db así)
# ─────────────────────────────────────────────────────────────────────────────
_BIND_TYPES = ("A", "AAAA", "CNAME", "MX", "TXT", "NS", "SRV", "CAA", "PTR", "SPF")


def parse_bind_zone(text: str, domain: str):
    """Parsea un fichero de zona BIND a (records, old_ip).

    `records`: lista de dicts {RECORD, TYPE, VALUE, PRIORITY, TTL} (mismo formato
    que produce el parser de Hestia, para reutilizar todo el pipeline DNS).
    `old_ip`: la IP del registro A del dominio raíz (@), para sugerir reescritura.

    Es tolerante: maneja $TTL, $ORIGIN, nombres relativos/FQDN/@, TTL por línea,
    el "nombre heredado" (líneas que empiezan con espacios reusan el último
    nombre), y SOA multilínea (que se ignora — el SOA lo genera SVQPanel).
    """
    records = []
    old_ip = None
    default_ttl = 14400
    origin = domain.rstrip(".") + "."
    last_name = "@"
    in_soa = False
    soa_paren_depth = 0

    fqdn = domain.rstrip(".") + "."

    def _rel_name(name: str) -> str:
        """Convierte un nombre a relativo al dominio (@ para la raíz)."""
        if name in ("@", origin):
            return "@"
        n = name.rstrip(".")
        d = domain.rstrip(".")
        if n == d:
            return "@"
        if n.endswith("." + d):
            return n[: -(len(d) + 1)]
        return name  # ya relativo o de otra zona

    for raw in text.splitlines():
        line = raw.rstrip()
        # Quitar comentarios (; …) respetando que no estén dentro de comillas.
        if ";" in line and '"' not in line.split(";", 1)[0]:
            line = line.split(";", 1)[0].rstrip()
        if not line.strip():
            continue

        # Directivas
        up = line.strip()
        if up.startswith("$TTL"):
            m = re.search(r"\$TTL\s+(\d+)", up)
            if m:
                default_ttl = int(m.group(1))
            continue
        if up.startswith("$ORIGIN"):
            m = re.search(r"\$ORIGIN\s+(\S+)", up)
            if m:
                origin = m.group(1)
            continue

        # Gestionar SOA multilínea entre paréntesis (lo ignoramos por completo).
        if in_soa:
            soa_paren_depth += line.count("(") - line.count(")")
            if soa_paren_depth <= 0:
                in_soa = False
            continue
        if re.search(r"\bSOA\b", line):
            soa_paren_depth = line.count("(") - line.count(")")
            if soa_paren_depth > 0:
                in_soa = True
            continue

        # Tokenizar respetando comillas (para TXT con espacios).
        tokens = _tokenize_zone_line(line)
        if not tokens:
            continue

        # Determinar si la línea empieza con un nombre o hereda el anterior.
        starts_with_ws = raw[:1] in (" ", "\t")
        idx = 0
        if starts_with_ws:
            name = last_name
        else:
            name = tokens[0]
            last_name = name
            idx = 1

        # Saltar TTL y clase (IN) hasta encontrar el tipo.
        ttl = default_ttl
        rtype = None
        while idx < len(tokens):
            tok = tokens[idx].upper()
            if tok.isdigit():
                ttl = int(tokens[idx]); idx += 1; continue
            if tok in ("IN", "CH", "HS"):
                idx += 1; continue
            if tok in _BIND_TYPES:
                rtype = tok; idx += 1; break
            # token desconocido en posición de tipo → abortar esta línea
            break

        if not rtype or idx > len(tokens):
            continue
        value_tokens = tokens[idx:]
        if not value_tokens:
            continue

        priority = 0
        if rtype in ("MX", "SRV") and value_tokens and value_tokens[0].isdigit():
            priority = int(value_tokens[0])
            value_tokens = value_tokens[1:]
        value = " ".join(value_tokens).strip()
        if rtype == "TXT":
            value = value.strip('"')
        else:
            value = value.rstrip(".") if value.endswith(".") and rtype in ("CNAME", "NS", "MX", "SRV", "PTR") else value

        rel = _rel_name(name)
        if rtype == "A" and rel == "@" and old_ip is None:
            old_ip = value

        records.append({
            "RECORD": rel, "TYPE": rtype, "VALUE": value,
            "PRIORITY": str(priority), "TTL": str(ttl),
        })

    return records, old_ip


def _tokenize_zone_line(line: str) -> List[str]:
    """Tokeniza una línea de zona BIND respetando comillas dobles (TXT)."""
    tokens = []
    for m in re.finditer(r'"[^"]*"|\S+', line.strip()):
        tokens.append(m.group(0))
    return tokens


# ─────────────────────────────────────────────────────────────────────────────
# Extracción segura de tar (anti path-traversal)
# ─────────────────────────────────────────────────────────────────────────────
def _is_within(base: str, target: str) -> bool:
    base = os.path.realpath(base)
    target = os.path.realpath(target)
    return target == base or target.startswith(base + os.sep)


# Sufijos de los archivos de DATOS pesados de un backup Hestia: los datos web,
# los buzones y los dumps de BD. Para el ANÁLISIS (leer el manifiesto) no hacen
# falta — solo los .conf pequeños —, así que se omiten al extraer en modo
# config_only. Extraerlos de un backup de varios GB es lo que provocaba el 504.
_DATA_ARCHIVE_HINTS = ("domain_data.tar", "accounts.tar")


def _is_heavy_data_member(name: str) -> bool:
    base = os.path.basename(name)
    if any(h in base for h in _DATA_ARCHIVE_HINTS):
        return True
    # dumps de BD: {db}.{type}.sql(.gz|.zst|…)
    if ".sql" in base and (base.endswith((".gz", ".zst", ".zstd", ".sql", ".bz2", ".xz"))):
        return True
    return False


class _CountingReader:
    """Envuelve un fichero y notifica los bytes leídos (progreso del import)."""

    def __init__(self, fh, cb):
        self._fh = fh
        self._cb = cb

    def read(self, n=-1):
        data = self._fh.read(n)
        if data and self._cb:
            self._cb(len(data))
        return data

    def close(self):
        self._fh.close()


def safe_extract_tar(tar_path: str, dest: str, config_only: bool = False,
                     fileobj=None, progress_cb=None) -> list:
    """Extrae un .tar(.gz) validando que ningún miembro escape de `dest`.

    Soporta el filtro 'data' de Python 3.12+; en versiones previas valida a mano.
    Si `config_only`, omite los archivos de datos pesados (web data, buzones,
    dumps de BD): basta para analizar el manifiesto y evita extraer varios GB.
    Devuelve la lista de TODOS los nombres del tar (extraídos u omitidos), para
    que el análisis pueda saber qué datos existen sin haberlos extraído.

    `fileobj`: si se pasa, se lee el tar EN STREAMING de ese fichero/pipe (modo
    "r|*", no busca hacia atrás) en vez de abrir tar_path — lo usa la extracción
    de .zst para descomprimir directo a disco sin materializar el .tar entero.
    `progress_cb(n)`: notifica los bytes de cada miembro procesado (en un tar
    plano suman ~el tamaño del archivo → porcentaje fiable del import).
    """
    try:
        if fileobj is not None:
            tar = tarfile.open(fileobj=fileobj, mode="r|*")  # pipe, sin seek
        else:
            tar = tarfile.open(tar_path, "r:*")  # autodetecta gz/bz2/xz/plano
    except (tarfile.ReadError, tarfile.CompressionError, OSError):
        raise HestiaImportError(
            "El archivo no es un .tar válido de HestiaCP. Sube el backup que "
            "genera Hestia (v-backup-user), sin comprimir en .zip ni renombrar.")
    # Streaming miembro a miembro (tar.next()) en vez de getmembers()+extractall:
    # un backup de Hestia con un WordPress entero tiene decenas de miles de
    # ficheros, y materializar TODOS los TarInfo a la vez (getmembers, members=,
    # [m.name for m in members]) disparaba el uso de RAM a >1 GB y provocaba que
    # systemd matara el panel por OOM a media importación. Iterando con next() y
    # extrayendo de uno en uno, cada TarInfo se libera tras procesarlo; solo
    # acumulamos los NOMBRES (strings ligeros), que el llamador necesita para el
    # manifiesto.
    names: List[str] = []
    # Detección de Python ≥ 3.12 (soporta el filtro 'data') una sola vez, fuera
    # del bucle: no queremos cazar el TypeError por miembro.
    supports_filter = "filter" in inspect.signature(tarfile.TarFile.extract).parameters
    with tar:
        while True:
            m = tar.next()
            if m is None:
                break
            names.append(m.name)
            member_path = os.path.join(dest, m.name)
            # Una ruta de fichero que escapa del destino SÍ es un ataque → abortar.
            if not _is_within(dest, member_path):
                raise HestiaImportError(
                    f"El backup contiene una ruta no segura: {m.name!r}")
            # Modo análisis: saltar los datos pesados (no se leen para el manifiesto).
            if config_only and m.isfile() and _is_heavy_data_member(m.name):
                continue
            # Symlinks/hardlinks que apuntan FUERA del destino: NO abortamos. Los
            # backups de Hestia traen symlinks de config (p.ej. nginx.ssl.conf →
            # /etc/letsencrypt/...) que apuntan a rutas del sistema origen. No nos
            # sirven (regeneramos la config en SVQPanel) y extraerlos sería un
            # riesgo, así que simplemente los OMITIMOS y seguimos.
            if m.issym() or m.islnk():
                link_target = os.path.join(dest, os.path.dirname(m.name), m.linkname)
                if not _is_within(dest, link_target):
                    logger.info(f"Omitido enlace que apunta fuera del backup: {m.name!r}")
                    continue
            if supports_filter:
                tar.extract(m, dest, filter="data")  # Python ≥ 3.12
            else:
                tar.extract(m, dest)                 # validado arriba
            if progress_cb:
                progress_cb(m.size or 0)
        return names


# ─────────────────────────────────────────────────────────────────────────────
# Descompresión gz / zst (para domain_data, dumps, accounts)
# ─────────────────────────────────────────────────────────────────────────────
def has_zstd() -> bool:
    """¿Hay soporte zstd? (módulo python `zstandard` o binario `zstd`)."""
    try:
        import zstandard  # noqa: F401
        return True
    except ImportError:
        return shutil.which("zstd") is not None or shutil.which("unzstd") is not None


def is_zst(path: str) -> bool:
    return path.endswith(".zst") or path.endswith(".zstd")


# ─────────────────────────────────────────────────────────────────────────────
# Clase principal: representa un backup extraído y lo analiza
# ─────────────────────────────────────────────────────────────────────────────
class HestiaBackup:
    """Abre y analiza un backup de Hestia/Vesta. Context manager: limpia el tmp."""

    def __init__(self, tar_path: str, config_only: bool = False, progress_cb=None):
        if not os.path.isfile(tar_path):
            raise HestiaImportError(f"No existe el archivo de backup: {tar_path}")
        self.tar_path = tar_path
        self.tmpdir = tempfile.mkdtemp(prefix="svq_hestia_", dir=_tmp_dir())
        self.system: Optional[str] = None   # "hestia" | "vesta"
        self._extracted = False
        # En modo análisis no se extraen los datos pesados; guardamos los nombres
        # del tar para poder reportar has_data/has_dump sin haberlos extraído.
        self.config_only = config_only
        self._tar_names: List[str] = []
        self.progress_cb = progress_cb   # bytes extraídos → progreso del import

    def __enter__(self):
        self.extract()
        return self

    def __exit__(self, *exc):
        self.cleanup()

    def __del__(self):
        # Red de seguridad: si el objeto se creó sin 'with' o falló antes de
        # entrar al with, el GC limpia igualmente el tmpdir (no dejar basura).
        try:
            self.cleanup()
        except Exception:
            pass

    def cleanup(self):
        if self.tmpdir and os.path.isdir(self.tmpdir):
            shutil.rmtree(self.tmpdir, ignore_errors=True)
            self.tmpdir = None

    # ── extracción ──────────────────────────────────────────────────────────
    def extract(self):
        if self._extracted:
            return
        self._tar_names = safe_extract_tar(
            self.tar_path, self.tmpdir, config_only=self.config_only,
            progress_cb=self.progress_cb)
        self._extracted = True
        # Detectar sistema de origen: hay un fichero/carpeta marcador.
        for marker in ("hestia", "vesta"):
            if os.path.exists(os.path.join(self.tmpdir, marker)):
                self.system = marker
                break
        # Algunos backups anidan todo bajo ./{user}/ — detectar raíz real.
        self.root = self._find_root()
        if self.system is None:
            # Sin marcador: inferir por la presencia de las carpetas típicas.
            if any(os.path.isdir(os.path.join(self.root, d))
                   for d in ("web", "mail", "dns", "db")):
                self.system = "hestia"
            else:
                raise HestiaImportError(
                    "El archivo no parece un backup de HestiaCP/Vesta "
                    "(faltan las carpetas web/db/mail/dns).")

    def _find_root(self) -> str:
        """La raíz donde están web/db/mail/dns. Normalmente el propio tmpdir."""
        for cand in (self.tmpdir,):
            if any(os.path.isdir(os.path.join(cand, d))
                   for d in ("web", "db", "mail", "dns")):
                return cand
        # ¿Anidado un nivel? (./algo/web …)
        for entry in os.listdir(self.tmpdir):
            sub = os.path.join(self.tmpdir, entry)
            if os.path.isdir(sub) and any(
                    os.path.isdir(os.path.join(sub, d))
                    for d in ("web", "db", "mail", "dns")):
                return sub
        return self.tmpdir

    # ── helpers de lectura ────────────────────────────────────────────────────
    def _conf_dir(self, kind: str, name: str) -> Optional[str]:
        """Ruta del subdir de config del objeto: {kind}/{name}/{system}/."""
        for sysname in (self.system, "hestia", "vesta"):
            if not sysname:
                continue
            d = os.path.join(self.root, kind, name, sysname)
            if os.path.isdir(d):
                return d
        return None

    def _read(self, path: str) -> str:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return ""

    def _list_objects(self, kind: str) -> List[str]:
        base = os.path.join(self.root, kind)
        if not os.path.isdir(base):
            return []
        return sorted(d for d in os.listdir(base)
                      if os.path.isdir(os.path.join(base, d)))

    # ── análisis por tipo de recurso ──────────────────────────────────────────
    def analyze_user(self) -> Dict[str, str]:
        """Lee user.conf si está (email, nombre, paquete…)."""
        for cand in (
            os.path.join(self.root, "user.conf"),
            os.path.join(self.root, self.system or "hestia", "user.conf"),
        ):
            if os.path.isfile(cand):
                return parse_conf_single(self._read(cand))
        return {}

    def analyze_web(self) -> List[Dict]:
        out = []
        for domain in self._list_objects("web"):
            cdir = self._conf_dir("web", domain)
            conf = parse_conf_single(self._read(os.path.join(cdir, "web.conf"))) if cdir else {}
            data_tar = self._find_data_archive("web", domain, "domain_data")
            out.append({
                "domain": conf.get("DOMAIN", domain),
                "aliases": [a for a in conf.get("ALIAS", "").split(",") if a],
                "php_version": _php_from_backend(conf.get("BACKEND", "")),
                "ssl": conf.get("SSL", "no") == "yes",
                "letsencrypt": conf.get("LETSENCRYPT", "no") == "yes",
                "custom_docroot": conf.get("CUSTOM_DOCROOT", "") or None,
                "redirect": conf.get("REDIRECT", "") or None,
                # Suspensión del origen: se respeta al importar (el cliente la
                # puso a propósito — p.ej. web apagada pero correo activo).
                "suspended": conf.get("SUSPENDED", "no") == "yes",
                "has_data": bool(data_tar),
                "_data_tar": data_tar,
                "_conf_dir": cdir,
            })
        return out

    def analyze_db(self) -> List[Dict]:
        out = []
        for dbname in self._list_objects("db"):
            cdir = self._conf_dir("db", dbname)
            conf = parse_conf_single(self._read(os.path.join(cdir, "db.conf"))) if cdir else {}
            dump = self._find_db_dump(dbname, conf.get("TYPE", "mysql"))
            out.append({
                "db": conf.get("DB", dbname),
                "dbuser": conf.get("DBUSER", ""),
                "md5": conf.get("MD5", ""),     # hash nativo (reutilizable)
                "type": conf.get("TYPE", "mysql"),
                "charset": conf.get("CHARSET", "utf8mb4"),
                "has_dump": bool(dump),
                "_dump": dump,
            })
        return out

    def analyze_mail(self) -> List[Dict]:
        out = []
        for domain in self._list_objects("mail"):
            cdir = self._conf_dir("mail", domain)
            # accounts están en mail/{domain}/hestia/{domain}.conf (una por línea)
            accounts = []
            if cdir:
                acc_conf = os.path.join(cdir, f"{domain}.conf")
                if os.path.isfile(acc_conf):
                    vistos = set()
                    for a in parse_conf_multi(self._read(acc_conf), "ACCOUNT"):
                        # Hestia a veces trae la MISMA cuenta duplicada en el
                        # conf → nos quedamos con la primera. Sin esto, el
                        # segundo insert violaba la unicidad de la BD y (antes
                        # del rollback de import_mail) arrastraba al resto.
                        nombre = a.get("ACCOUNT", "")
                        if not nombre or nombre in vistos:
                            continue
                        vistos.add(nombre)
                        accounts.append({
                            "account": a.get("ACCOUNT", ""),
                            "md5": a.get("MD5", ""),      # hash (reutilizable)
                            "quota": a.get("QUOTA", "0"),
                            # Reenvío: FWD = destinos (coma-separados),
                            # FWD_ONLY='yes' = redirección pura (sin copia local).
                            "fwd": a.get("FWD", "") or None,
                            "fwd_only": (a.get("FWD_ONLY", "") or "").strip().lower() == "yes",
                            # Buzón suspendido en el origen → llega suspendido.
                            "suspended": (a.get("SUSPENDED", "") or "").strip().lower() == "yes",
                        })
            # Suspensión del DOMINIO de correo entero (mail.conf del dominio).
            dom_conf = {}
            if cdir and os.path.isfile(os.path.join(cdir, "mail.conf")):
                dom_conf = parse_conf_single(self._read(os.path.join(cdir, "mail.conf")))
            out.append({
                "domain": domain,
                "accounts": accounts,
                "suspended": dom_conf.get("SUSPENDED", "no") == "yes",
                "accounts_tar": self._find_data_archive("mail", domain, "accounts"),
                "_conf_dir": cdir,
            })
        return out

    def analyze_dns(self) -> List[Dict]:
        out = []
        for domain in self._list_objects("dns"):
            cdir = self._conf_dir("dns", domain)
            conf = parse_conf_single(self._read(os.path.join(cdir, "dns.conf"))) if cdir else {}
            records = []
            if cdir:
                rec_conf = os.path.join(cdir, f"{domain}.conf")
                if os.path.isfile(rec_conf):
                    records = parse_conf_multi(self._read(rec_conf), "RECORD")
            out.append({
                "domain": conf.get("DOMAIN", domain),
                "ip": conf.get("IP", "") or None,
                "ttl": conf.get("TTL", "14400"),
                "records_count": len(records),
                "_records": records,
            })
        return out

    def analyze_cron(self) -> List[Dict]:
        """Lee los cronjobs del backup. Hestia los guarda en cron/cron.conf con
        líneas tipo: JOB='1' MIN='*' HOUR='*' DAY='*' MONTH='*' WDAY='*'
        CMD='...' SUSPENDED='no'. Tolerante con la ubicación (cron.conf bajo
        cron/ o bajo {system}/)."""
        candidates = [
            os.path.join(self.root, "cron", "cron.conf"),
            os.path.join(self.root, self.system or "hestia", "cron.conf"),
            os.path.join(self.root, "cron.conf"),
        ]
        conf_path = next((c for c in candidates if os.path.isfile(c)), None)
        if not conf_path:
            return []
        out = []
        for j in parse_conf_multi(self._read(conf_path), "CMD"):
            out.append({
                "min":   j.get("MIN", "*"),
                "hour":  j.get("HOUR", "*"),
                "day":   j.get("DAY", "*"),
                "month": j.get("MONTH", "*"),
                "wday":  j.get("WDAY", "*"),
                "cmd":   j.get("CMD", ""),
                "suspended": (j.get("SUSPENDED", "no").lower() in ("yes", "true", "1")),
            })
        return out

    # ── localizar archivos de datos comprimidos ───────────────────────────────
    def _find_data_archive(self, kind: str, name: str, base: str) -> Optional[str]:
        """Busca {base}.tar.gz / .tar.zst en {kind}/{name}/.

        En modo config_only los datos no se extrajeron: buscamos en la lista de
        nombres del tar y devolvemos la ruta donde ESTARÁ tras la extracción real.
        """
        d = os.path.join(self.root, kind, name)
        for ext in (".tar.gz", ".tar.zst", ".tar.zstd", ".tar"):
            p = os.path.join(d, base + ext)
            if os.path.isfile(p):
                return p
        if self.config_only:
            suffix = f"{kind}/{name}/{base}"
            for n in self._tar_names:
                nn = n.rstrip("/")
                if (suffix in nn) and nn.split(suffix, 1)[1] in (
                        ".tar.gz", ".tar.zst", ".tar.zstd", ".tar"):
                    return os.path.join(d, os.path.basename(nn))
        return None

    def _find_db_dump(self, dbname: str, dbtype: str) -> Optional[str]:
        d = os.path.join(self.root, "db", dbname)
        if os.path.isdir(d):
            # {db}.{type}.sql.{gz,zst} — por robustez buscamos cualquier .sql.*
            for fn in os.listdir(d):
                if fn.startswith(dbname) and ".sql" in fn:
                    return os.path.join(d, fn)
        if self.config_only:
            frag = f"db/{dbname}/"
            for n in self._tar_names:
                base = os.path.basename(n.rstrip("/"))
                if frag in n and base.startswith(dbname) and ".sql" in base:
                    return os.path.join(d, base)
        return None

    def guess_username(self) -> str:
        """Usuario de Hestia del backup, para proponer el nombre del cliente nuevo.

        No viene en user.conf. v-backup-user nombra el fichero
        `{usuario}.{AAAA-MM-DD_hh-mm-ss}.tar`; algunos backups anidan todo bajo
        `./{usuario}/`. Cadena vacía si no se deduce (p.ej. el .tar temporal del
        origen SSH: ahí la UI usa el usuario que se pidió exportar).
        """
        if getattr(self, "root", None) and self.tmpdir and \
                os.path.normpath(self.root) != os.path.normpath(self.tmpdir):
            return os.path.basename(os.path.normpath(self.root)).lower()
        return username_from_backup_name(os.path.basename(self.tar_path))

    # ── manifiesto completo ────────────────────────────────────────────────────
    def analyze(self) -> Dict:
        """Manifiesto del backup (sin tocar el sistema)."""
        user = self.analyze_user()
        return {
            "system": self.system,
            "username": self.guess_username(),
            "user": {
                "contact": user.get("CONTACT", ""),
                "fname": user.get("FNAME", ""),
                "lname": user.get("LNAME", ""),
                "package": user.get("PACKAGE", ""),
            },
            "web": self.analyze_web(),
            "db": self.analyze_db(),
            "mail": self.analyze_mail(),
            "dns": self.analyze_dns(),
            "cron": self.analyze_cron(),
        }


_BACKUP_NAME_RE = re.compile(r"^([a-z0-9][a-z0-9_-]*)\.\d{4}-\d{2}-\d{2}", re.I)


def username_from_backup_name(name: str) -> str:
    """'obradormarilo.2026-10-07_16-40-01.tar' → 'obradormarilo'; '' si no encaja."""
    m = _BACKUP_NAME_RE.match(name or "")
    return m.group(1).lower() if m else ""


# ─────────────────────────────────────────────────────────────────────────────
# Análisis de la configuración EN VIVO de un Hestia (origen SSH, sin backup)
# ─────────────────────────────────────────────────────────────────────────────
# Los .conf de un backup de Hestia son copias de los que el panel guarda en vivo
# en /usr/local/hestia/data/users/USUARIO/ (unos KB). Analizar leyendo esos en
# vez de generar y traer el backup entero convierte un análisis de minutos (o de
# horas con cuentas de 40 GB, para luego quizá no migrar) en uno de segundos. El
# backup completo solo se genera al IMPORTAR.
#
# Disposición en vivo                  → disposición de un backup
#   user.conf                            {sys}/user.conf
#   web.conf   (una línea por dominio)   web/{d}/{sys}/web.conf
#   db.conf    (una línea por BD)        db/{db}/{sys}/db.conf
#   mail.conf  + mail/{d}.conf           mail/{d}/{sys}/mail.conf + {d}.conf
#   dns.conf   + dns/{d}.conf            dns/{d}/{sys}/dns.conf + {d}.conf
#   cron.conf                            cron/cron.conf
# Convertimos a la del backup y reutilizamos TODO el parser de HestiaBackup.

LIVE_DATA_MARKER = "(se genera al importar)"
_SAFE_COMPONENT_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")


def _safe_component(name: str) -> bool:
    """Nombre usable como componente de ruta (sin /, sin .., sin vacíos)."""
    return bool(name) and len(name) <= 255 and bool(_SAFE_COMPONENT_RE.fullmatch(name))


def _to_mb(v) -> int:
    try:
        return int(float(v or 0))
    except (TypeError, ValueError):
        return 0


def live_to_backup_layout(live_dir: str, out_dir: str, system: str = "hestia") -> Dict:
    """Reordena la config en vivo de un usuario de Hestia con la estructura de un
    backup. Devuelve los tamaños (MB, campo U_DISK de Hestia) por recurso."""
    sizes = {"total": 0, "web": {}, "db": {}, "mail": {}}

    def rd(rel):
        try:
            with open(os.path.join(live_dir, rel), encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return ""

    def wr(rel, text):
        p = os.path.join(out_dir, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)

    def lines(text, key):
        for line in text.splitlines():
            kv = parse_conf_line(line)
            name = kv.get(key, "")
            if _safe_component(name):
                yield name, line.strip() + "\n", kv

    os.makedirs(os.path.join(out_dir, system), exist_ok=True)  # marcador de sistema
    user_txt = rd("user.conf")
    wr(f"{system}/user.conf", user_txt)
    sizes["total"] = _to_mb(parse_conf_single(user_txt).get("U_DISK"))

    for d, line, kv in lines(rd("web.conf"), "DOMAIN"):
        wr(f"web/{d}/{system}/web.conf", line)
        sizes["web"][d] = _to_mb(kv.get("U_DISK"))
    for name, line, kv in lines(rd("db.conf"), "DB"):
        wr(f"db/{name}/{system}/db.conf", line)
        sizes["db"][name] = _to_mb(kv.get("U_DISK"))
    for d, line, kv in lines(rd("mail.conf"), "DOMAIN"):
        wr(f"mail/{d}/{system}/mail.conf", line)
        wr(f"mail/{d}/{system}/{d}.conf", rd(f"mail/{d}.conf"))
        sizes["mail"][d] = _to_mb(kv.get("U_DISK"))
    for d, line, _kv in lines(rd("dns.conf"), "DOMAIN"):
        wr(f"dns/{d}/{system}/dns.conf", line)
        wr(f"dns/{d}/{system}/{d}.conf", rd(f"dns/{d}.conf"))
    cron = rd("cron.conf")
    if cron:
        wr("cron/cron.conf", cron)
    return sizes


class HestiaLiveBackup(HestiaBackup):
    """Config en vivo de una cuenta de Hestia, analizable como si fuera un backup.

    `live_dir` es la copia local de /usr/local/hestia/data/users/USUARIO/. No hay
    datos (webs, dumps, buzones): has_data/has_dump salen a True porque el backup
    que se generará al importar sí los traerá.
    """

    def __init__(self, live_dir: str, username: str, system: str = "hestia"):
        # Sin super().__init__: ese exige un .tar existente.
        self.tar_path = ""
        self.tmpdir = tempfile.mkdtemp(prefix="svq_hestia_", dir=_tmp_dir())
        self.system = system if system in ("hestia", "vesta") else "hestia"
        self.config_only = True
        self._tar_names = []
        self.progress_cb = None
        self._extracted = False
        self._live_dir = live_dir
        self._username = username
        self.sizes: Dict = {}

    def extract(self):
        if self._extracted:
            return
        self.sizes = live_to_backup_layout(self._live_dir, self.tmpdir, self.system)
        self.root = self.tmpdir
        self._extracted = True

    def _find_data_archive(self, kind: str, name: str, base: str) -> Optional[str]:
        return LIVE_DATA_MARKER

    def _find_db_dump(self, dbname: str, dbtype: str) -> Optional[str]:
        return LIVE_DATA_MARKER

    def guess_username(self) -> str:
        return self._username

    def analyze(self) -> Dict:
        manifest = super().analyze()
        for kind, key in (("web", "domain"), ("db", "db"), ("mail", "domain")):
            for item in manifest[kind]:
                item["disk_mb"] = self.sizes.get(kind, {}).get(item[key], 0)
        manifest["size_mb"] = self.sizes.get("total", 0)
        manifest["live"] = True
        return manifest


def installed_php_versions() -> List[str]:
    """Versiones PHP instaladas (con pool FPM) en el servidor, ordenadas."""
    base = "/etc/php"
    if not os.path.isdir(base):
        return []
    vers = []
    for v in os.listdir(base):
        if os.path.isdir(os.path.join(base, v, "fpm", "pool.d")):
            vers.append(v)
    return sorted(vers, key=lambda s: [int(x) for x in s.split(".") if x.isdigit()])


def resolve_php_version(wanted: Optional[str]) -> str:
    """Devuelve `wanted` si está instalada; si no, la más cercana disponible.

    Hestia puede traer una versión PHP que el servidor destino no tenga (p. ej.
    8.2 cuando el server tiene 8.4). En vez de fallar, caemos a la disponible
    más cercana (preferimos una >= a la pedida; si no, la mayor instalada).
    """
    installed = installed_php_versions()
    if not installed:
        return wanted or "8.2"
    if wanted and wanted in installed:
        return wanted
    if wanted:
        try:
            wf = float(wanted)
            ge = [v for v in installed if _ver_float(v) >= wf]
            if ge:
                return min(ge, key=_ver_float)   # la menor >= pedida
        except ValueError:
            pass
    return installed[-1]   # la mayor instalada


def _ver_float(v: str) -> float:
    try:
        return float(v)
    except ValueError:
        return 0.0


def _php_from_backend(backend: str) -> Optional[str]:
    """Extrae la versión PHP del campo BACKEND de Hestia.

    Formatos típicos: 'user_domain_php82', 'PHP-8_2', 'php-fpm-8.2'. Devolvemos
    '8.2' o None si no se puede inferir.
    """
    if not backend:
        return None
    m = re.search(r"(\d)[._]?(\d)", backend)
    if m:
        return f"{m.group(1)}.{m.group(2)}"
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Detección de conflictos contra el panel (sin tocar nada)
# ─────────────────────────────────────────────────────────────────────────────
def find_conflicts(manifest: Dict, db, scope: Optional[List[str]] = None) -> List[str]:
    """Devuelve una lista de conflictos legibles (recursos que YA existen).

    `db` es una Session de SQLAlchemy del panel. `scope` limita las comprobaciones
    a lo que realmente se va a importar (web/db/mail/dns); si es None, comprueba
    todo. Así, si solo importas «Webs», no te bloquean las BD/correo/DNS que ya
    existan (porque no se van a tocar).
    """
    from api.models.models_domain import Domain
    from api.models.models_client_db import ClientDatabase
    conflicts: List[str] = []
    scope = scope if scope is not None else ["web", "db", "mail", "dns"]

    if "web" in scope:
        for w in manifest.get("web", []):
            if db.query(Domain).filter(Domain.domain_name == w["domain"]).first():
                conflicts.append(f"El dominio web «{w['domain']}» ya existe en el panel.")

    if "db" in scope:
        for d in manifest.get("db", []):
            if db.query(ClientDatabase).filter(ClientDatabase.db_name == d["db"]).first():
                conflicts.append(f"La base de datos «{d['db']}» ya existe en el panel.")

    # Mail y DNS: comprobar si los modelos existen (import defensivo).
    if "mail" in scope:
        try:
            from api.models.models_mail import MailDomain
            for m in manifest.get("mail", []):
                if db.query(MailDomain).filter(MailDomain.domain_name == m["domain"]).first():
                    conflicts.append(f"El dominio de correo «{m['domain']}» ya existe.")
        except ImportError:
            pass
    if "dns" in scope:
        try:
            from api.models.models_dns import DnsZone
            for z in manifest.get("dns", []):
                if db.query(DnsZone).filter(DnsZone.domain_name == z["domain"]).first():
                    conflicts.append(f"La zona DNS «{z['domain']}» ya existe.")
        except ImportError:
            pass

    return conflicts


# ─────────────────────────────────────────────────────────────────────────────
# Descompresión de un .tar.{gz,zst} a un directorio destino
# ─────────────────────────────────────────────────────────────────────────────
def extract_data_archive(archive: str, dest: str, progress_cb=None) -> None:
    """Extrae un domain_data/accounts .tar.(gz|zst) en `dest` de forma segura.

    Para .zst descomprime EN STREAMING directo a la extracción (módulo
    `zstandard` o el binario `zstd` en pipe), sin materializar el .tar
    intermedio de tamaño completo: antes, un accounts.tar.zst de 30GB creaba un
    .tar temporal de 30GB más durante toda la extracción (pico de disco
    duplicado). Para .gz lo gestiona tarfile directamente.

    `progress_cb(n)`: recibe los bytes COMPRIMIDOS consumidos del archivo (su
    suma final = getsize(archive), la misma unidad con la que el import calcula
    el total → porcentaje coherente).
    """
    os.makedirs(dest, exist_ok=True)
    if is_zst(archive):
        _extract_zst_streaming(archive, dest, progress_cb)
    elif progress_cb:
        with open(archive, "rb") as fin:
            safe_extract_tar(archive, dest,
                             fileobj=_CountingReader(fin, progress_cb))
    else:
        safe_extract_tar(archive, dest)


def _extract_zst_streaming(archive: str, dest: str, progress_cb=None) -> None:
    """Extrae un .tar.zst descomprimiendo en streaming (cero espacio intermedio).

    Con el módulo `zstandard` lee el tar del stream_reader; si no está, hace
    pipe del binario `zstd -dc`. Las validaciones de rutas/symlinks son las
    mismas de siempre (safe_extract_tar con fileobj).
    """
    try:
        import zstandard
        with open(archive, "rb") as fin:
            # El contador va sobre el fichero COMPRIMIDO (misma unidad que el
            # total del progreso), no sobre el stream descomprimido.
            src = _CountingReader(fin, progress_cb) if progress_cb else fin
            dctx = zstandard.ZstdDecompressor()
            with dctx.stream_reader(src) as reader:
                safe_extract_tar(archive, dest, fileobj=reader)
        return
    except ImportError:
        pass

    import subprocess
    zstd_bin = shutil.which("zstd") or shutil.which("unzstd")
    if not zstd_bin:
        raise HestiaImportError(
            "No hay soporte zstd (ni módulo `zstandard` ni binario `zstd`) "
            f"para extraer {os.path.basename(archive)}.")
    cmd = [zstd_bin, "-dc", archive] if os.path.basename(zstd_bin) != "unzstd" \
        else [zstd_bin, "-c", archive]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    try:
        safe_extract_tar(archive, dest, fileobj=proc.stdout)
        # Drenar lo que quede del pipe (el padding final del tar, que tarfile
        # no consume): si no, zstd muere por SIGPIPE al cerrar y devolvería un
        # código de error falso con la extracción ya completada.
        while proc.stdout.read(1024 * 1024):
            pass
    finally:
        proc.stdout.close()
        rc = proc.wait()
    if rc != 0:
        raise HestiaImportError(
            f"zstd devolvió error {rc} descomprimiendo {os.path.basename(archive)}.")
    if progress_cb:
        # Sin visibilidad por bytes en el fallback de binario: se abona el
        # archivo completo al terminar.
        progress_cb(os.path.getsize(archive) if os.path.isfile(archive) else 0)


def _zst_decompress(src: str, dst: str) -> None:
    try:
        import zstandard
        dctx = zstandard.ZstdDecompressor()
        with open(src, "rb") as fin, open(dst, "wb") as fout:
            dctx.copy_stream(fin, fout)
        return
    except ImportError:
        pass
    # Fallback al binario zstd
    import subprocess
    for tool in ("unzstd", "zstd"):
        if shutil.which(tool):
            args = [tool, "-d", "-f", "-o", dst, src] if tool == "zstd" else [tool, "-f", "-o", dst, src]
            r = subprocess.run(args, capture_output=True, text=True)
            if r.returncode == 0:
                return
    raise HestiaImportError(
        "El backup usa compresión zstd y el servidor no tiene soporte. "
        "Instala el paquete 'zstd' o el módulo python 'zstandard'.")


# ─────────────────────────────────────────────────────────────────────────────
# Informe de la importación
# ─────────────────────────────────────────────────────────────────────────────
class NullProgress:
    """Interfaz de progreso no-op (imports por CLI/tests, sin UI que informar).

    La implementación real (persistir % y fase en el MigrationJob para el poll
    de la UI) vive en api/routes/migrations.py (_JobProgress). El porcentaje se
    calcula por BYTES: total = tamaño del tar (extracción) + tamaño de los
    archivos de datos internos (restauración); done avanza con cada byte/miembro
    procesado. Eso lo hace fiable con cualquier reparto web/correo/BD.
    """

    def set_total(self, total: int, done: Optional[int] = None) -> None:
        pass

    def set_phase(self, detail: str) -> None:
        pass

    def add(self, n: int) -> None:
        pass


class ImportReport:
    """Acumula el resultado de una importación, serializable a JSON."""

    def __init__(self):
        self.created: List[Dict] = []     # {type, name, detail}
        self.errors: List[Dict] = []      # {type, name, error}
        self.passwords: List[Dict] = []   # {type, name, password} (nuevas generadas)

    def ok(self, rtype: str, name: str, detail: str = ""):
        self.created.append({"type": rtype, "name": name, "detail": detail})
        logger.info(f"[import] OK {rtype} {name} {detail}")

    def fail(self, rtype: str, name: str, error: str):
        self.errors.append({"type": rtype, "name": name, "error": str(error)})
        logger.warning(f"[import] FAIL {rtype} {name}: {error}")

    def password(self, rtype: str, name: str, password: str):
        self.passwords.append({"type": rtype, "name": name, "password": password})

    def to_dict(self) -> Dict:
        return {
            "created": self.created,
            "errors": self.errors,
            "passwords": self.passwords,
            "summary": {
                "created": len(self.created),
                "errors": len(self.errors),
                "new_passwords": len(self.passwords),
            },
        }


# ─────────────────────────────────────────────────────────────────────────────
# Importación de WEB (dominio + archivos + vhost + SSL)
# ─────────────────────────────────────────────────────────────────────────────
def import_web(backup: "HestiaBackup", web: Dict, owner, db, report: ImportReport,
               progress=None):
    """Crea el dominio en SVQPanel, restaura public_html y regenera el vhost.

    `web` es un item de manifest['web'] (incluye los campos internos _data_tar).
    `owner` es el User destino. Reutiliza DomainManager y persiste Domain en BD.
    """
    from scripts.domain_manager import DomainManager
    from api.models.models_domain import Domain
    from api.models.models_settings import Settings as _Settings

    progress = progress or NullProgress()
    domain_name = web["domain"]
    progress.set_phase(f"Restaurando la web de {domain_name}…")
    wanted_php = web.get("php_version") or "8.2"
    php_version = resolve_php_version(wanted_php)
    php_note = ""
    if php_version != wanted_php:
        php_note = f" (PHP {wanted_php} no disponible → {php_version})"

    mgr = DomainManager()
    # 1) Crear la estructura del dominio (dirs, pool PHP, vhost base)
    mgr.create_domain(owner.username, domain_name, php_version)

    # 2) Restaurar el contenido. Hestia trae un domain_data.tar.gz (_data_tar);
    #    cPanel trae los archivos ya descomprimidos en una carpeta (_data_dir).
    data_tar = web.get("_data_tar")
    data_dir = web.get("_data_dir")

    # Docroot personalizado. Viene del backup (semi-confiable: lo generó el
    # servidor de origen) → solo se acepta dentro de /home/<dueño>/web/.
    custom_docroot = None
    if web.get("custom_docroot"):
        from scripts.utils import validate_custom_docroot
        try:
            custom_docroot = validate_custom_docroot(web["custom_docroot"], owner.username,
                                                     must_exist=False)
        except ValueError as e:
            report.fail("web-docroot", domain_name,
                        f"docroot {web['custom_docroot']} descartado: {e}")
    # Web cuyo docroot estaba DENTRO de la de otro dominio (CWP: subdominios
    # que sirven public_html/carpeta del principal, o varios que comparten la
    # misma). No se copia otra vez: se apunta a la carpeta ya importada.
    nested = web.get("_nested_in")
    if nested:
        from scripts.utils import get_public_html as _gph
        target = _gph(owner.username, nested["domain"])
        if nested.get("rel"):
            target = f"{target}/{nested['rel'].strip('/')}"
        if os.path.isdir(target):
            custom_docroot = target
            report.ok("web-docroot", domain_name,
                      f"comparte carpeta con {nested['domain']}: {target}")
        else:
            # El principal no se importó (o no traía esa carpeta): copia propia.
            data_dir = web.get("_nested_data_dir") or data_dir
    public_html = f"/home/{owner.username}/web/{domain_name}/public_html"
    has_data = (data_tar and os.path.isfile(data_tar)) or (data_dir and os.path.isdir(data_dir))
    if has_data:
        web_root = f"/home/{owner.username}/web/{domain_name}"
        # Quitar el index.html placeholder del panel ANTES de copiar, para que
        # no conviva con el index.php del sitio importado (Apache/nginx
        # priorizarían el placeholder). Reutiliza la lógica del autoinstalador.
        try:
            from scripts.app_installer import _clean_placeholders
            _clean_placeholders(public_html)
        except Exception:
            pass
        if data_dir and os.path.isdir(data_dir):
            # cPanel: el documentroot del dominio ya es su public_html → copiamos
            # su CONTENIDO directamente al public_html creado por el panel.
            _copy_into(data_dir, public_html)
        else:
            _restore_web_files(data_tar, web_root, public_html,
                               progress_cb=progress.add)
        # Neutralizar en el .htaccess la regla "RewriteCond %{HTTPS} off → 301 a
        # https": es redundante (nginx ya fuerza https en el front) y en nuestra
        # arquitectura Apache-tras-Nginx causa un bucle infinito de redirección
        # (Apache siempre ve HTTPS off tras el proxy) → ERR_TOO_MANY_REDIRECTS.
        _neutralize_htaccess_https_redirect(public_html)
        # Si el cliente se llama distinto que en el origen, las rutas absolutas
        # /home/<viejo>/ (Wordfence en .user.ini, wp-config…) ya no existen:
        # PHP daría un fatal en TODAS las páginas por el auto_prepend_file.
        changed = _rewrite_old_home_paths(public_html, owner.username, domain_name)
        if changed:
            report.ok("web-paths", domain_name,
                      f"rutas /home/{changed[0]}/ → /home/{owner.username}/ en: "
                      + ", ".join(changed[1:]))
        # Permisos: el CONTENIDO al usuario del dominio (ver svqpanel-php-pool-user).
        import subprocess
        subprocess.run(["chown", "-R", f"{owner.username}:{owner.username}", web_root],
                       capture_output=True)
        # PERO el directorio del dominio debe tener grupo www-data + 750 para que
        # nginx (www-data) pueda atravesarlo; si no, da 403 Forbidden. El chown -R
        # de arriba lo había puesto a grupo del usuario → lo restauramos aquí.
        # (Mismo estado que un dominio creado por el panel normalmente.)
        subprocess.run(["chgrp", "www-data", web_root], capture_output=True)
        subprocess.run(["chmod", "750", web_root], capture_output=True)
        # Igual con logs/: el chown -R lo dejaba usuario:usuario y los workers de
        # nginx (www-data) no podían reabrir los logs al rotar (emerg cada noche).
        from scripts.utils import get_domain_logs
        logs_dir = get_domain_logs(owner.username, domain_name)
        if os.path.isdir(logs_dir):
            subprocess.run(["chgrp", "www-data", logs_dir], capture_output=True)
            subprocess.run(["chmod", "750", logs_dir], capture_output=True)

    # 3) Persistir el Domain en la BD del panel
    ipv4 = None
    try:
        _s = db.query(_Settings).filter(_Settings.id == 1).first()
        ipv4 = (_s.server_ipv4 or None) if _s else None
    except Exception:
        pass

    db_domain = Domain(
        user_id=owner.id,
        domain_name=domain_name,
        php_version=php_version,
        public_html=public_html,
        ipv4=ipv4,
        custom_docroot=custom_docroot,
        redirect_to=web.get("redirect") or None,
    )
    db.add(db_domain)
    db.commit()
    db.refresh(db_domain)

    # El pool lo creó create_domain() ANTES de existir la fila → su open_basedir
    # no incluye el docroot personalizado. Reescribirlo (write_pool lo lee de BD).
    if custom_docroot:
        try:
            from scripts import php_ini_manager as _phpini
            _phpini.write_pool(domain_name, php_version, owner.username, {})
        except Exception as e:
            report.fail("web-pool", domain_name, f"pool no actualizado con el docroot: {e}")

    # 4) Regenerar el vhost con los ajustes reales (docroot, redirect…). SSL se
    #    deja para emisión posterior (Let's Encrypt) — restaurar certs de Hestia
    #    es frágil; el panel puede emitir uno nuevo cuando el DNS apunte aquí.
    try:
        mgr.regenerate_vhost(
            owner.username, domain_name, php_version,
            custom_docroot=custom_docroot,
            redirect_to=web.get("redirect") or None,
        )
    except Exception as e:
        report.fail("web-vhost", domain_name, f"vhost no regenerado: {e}")

    # 5) Suspensión del origen: la web estaba suspendida en Hestia → llega
    #    suspendida aquí (página de "sitio suspendido", reversible desde el
    #    panel). Sin esto, importar reactivaba webs que el cliente apagó.
    if web.get("suspended"):
        try:
            from scripts.domain_suspend_manager import DomainSuspendManager
            DomainSuspendManager().suspend_domain(domain_name)
            db_domain.is_suspended = True
            db.commit()
            report.ok("web-suspend", domain_name,
                      "importado suspendido (como en el origen)")
        except Exception as e:
            report.fail("web-suspend", domain_name,
                        f"no se pudo suspender tras importar: {e}")

    report.ok("web", domain_name, f"PHP {php_version}"
              + (" + archivos" if has_data else " (sin datos)") + php_note)
    return db_domain


def _neutralize_htaccess_https_redirect(public_html: str) -> None:
    """Comenta la regla de redirección-a-https del .htaccess (redundante con el
    front Nginx y causa de bucle en Apache-tras-Nginx). Idempotente; deja backup."""
    import re
    ht = os.path.join(public_html, ".htaccess")
    if not os.path.isfile(ht):
        return
    try:
        with open(ht) as f:
            content = f.read()
    except OSError:
        return
    # Par: RewriteCond %{HTTPS} off  +  RewriteRule ... https://... [R=301]
    pat = re.compile(
        r'(^[ \t]*RewriteCond[ \t]+%\{HTTPS\}[ \t]+off[ \t]*\n'
        r'[ \t]*RewriteRule[ \t]+\^.*https://.*\[[^\]]*R=301[^\]]*\][ \t]*\n)',
        re.M | re.I)

    def _comment(m):
        return "".join("    # [SVQPanel] " + l if l.strip() else l
                       for l in m.group(1).splitlines(True))

    new, n = pat.subn(_comment, content)
    if n:
        try:
            with open(ht + ".svqbak", "w") as f:
                f.write(content)
            with open(ht, "w") as f:
                f.write(new)
            logger.info(f"Neutralizada la redirección https redundante en {ht} ({n})")
        except OSError as e:
            logger.warning(f"No se pudo editar {ht}: {e}")


# Ficheros (relativos a public_html) que suelen llevar rutas absolutas del
# servidor y rompen el sitio si apuntan a un /home/ que ya no existe. Lista
# cerrada y pequeña a propósito: NO se recorre la web entera.
_HOME_PATH_FILES = (".user.ini", ".htaccess", "php.ini", "wordfence-waf.php",
                    "wp-config.php", "wp-content/advanced-cache.php")


def _rewrite_old_home_paths(public_html: str, new_user: str, domain: str) -> List[str]:
    """Reescribe /home/<usuario_origen>/ → /home/<new_user>/ en _HOME_PATH_FILES.

    El usuario de origen se deduce de los propios ficheros (/home/X/web/<domain>/),
    así que funciona igual con backups subidos que por SSH. Sin copia .bak: un
    wp-config.php.svqbak dentro de public_html se podría descargar en claro.
    Devuelve [usuario_origen, fichero1, fichero2…] o [] si no tocó nada.
    """
    anchor = re.compile(r"/home/([A-Za-z0-9._-]+)/web/" + re.escape(domain) + "/")
    old_users = set()
    changed = []
    for rel in _HOME_PATH_FILES:
        path = os.path.join(public_html, rel)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        try:
            if os.path.getsize(path) > 2 * 1024 * 1024:
                continue
            with open(path, encoding="utf-8", errors="surrogateescape") as f:
                content = f.read()
        except OSError:
            continue
        olds = {u for u in anchor.findall(content) if u != new_user}
        if not olds:
            continue
        new = content
        for old in olds:
            new = new.replace(f"/home/{old}/", f"/home/{new_user}/")
        try:
            with open(path, "w", encoding="utf-8", errors="surrogateescape") as f:
                f.write(new)
        except OSError as e:
            logger.warning(f"No se pudieron reescribir las rutas de {path}: {e}")
            continue
        old_users |= olds
        changed.append(rel)
    if changed:
        logger.info(f"[import] {domain}: rutas /home/{','.join(sorted(old_users))}/ "
                    f"→ /home/{new_user}/ en {', '.join(changed)}")
        return [",".join(sorted(old_users))] + changed
    return []


def _restore_web_files(data_tar: str, web_root: str, public_html: str,
                       progress_cb=None) -> None:
    """Extrae domain_data a un tmp y copia public_html (y dirs hermanos) al sitio.

    Hestia guarda dentro del tar el árbol del dominio (public_html/, etc.). Para
    no pisar el vhost ni el pool, copiamos el CONTENIDO de public_html del backup
    dentro del public_html ya creado por create_domain().
    """
    # Tmp dentro del propio web_root (mismo filesystem que public_html): mover
    # es un rename sin duplicar espacio, y el domain_data.tar se borra en cuanto
    # está extraído (mismo ahorro de pico de disco que en _restore_maildirs).
    try:
        tmp = tempfile.mkdtemp(prefix="svq_webdata_", dir=web_root)
    except OSError:
        tmp = tempfile.mkdtemp(prefix="svq_webdata_", dir=_tmp_dir())
    try:
        extract_data_archive(data_tar, tmp, progress_cb)
        _remove_quiet(data_tar)   # ya extraído: liberar su tamaño AHORA
        # Buscar el public_html dentro del extraído (puede estar a distinta
        # profundidad según la versión de Hestia).
        src_ph = _find_subdir(tmp, "public_html")
        if src_ph:
            _move_into(src_ph, public_html)
        else:
            # Sin public_html explícito: mover todo el contenido extraído.
            _move_into(tmp, public_html)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _find_subdir(base: str, name: str) -> Optional[str]:
    """Busca un subdirectorio `name` hasta 3 niveles de profundidad."""
    for root, dirs, _ in os.walk(base):
        if os.path.relpath(root, base).count(os.sep) > 3:
            continue
        if name in dirs:
            return os.path.join(root, name)
    return None


def _copy_into(src_dir: str, dst_dir: str) -> None:
    """Copia el contenido de src_dir dentro de dst_dir (mezcla, no reemplaza dst)."""
    os.makedirs(dst_dir, exist_ok=True)
    for entry in os.listdir(src_dir):
        s = os.path.join(src_dir, entry)
        d = os.path.join(dst_dir, entry)
        if os.path.isdir(s):
            shutil.copytree(s, d, dirs_exist_ok=True)
        else:
            shutil.copy2(s, d)


def _remove_quiet(path: Optional[str]) -> None:
    """Borra un fichero ignorando errores. Para liberar temporales SOBRE LA
    MARCHA durante la importación (cada archivo interno del backup deja de
    hacer falta en cuanto se extrae) y que el pico de disco no sea ~3-4x el
    tamaño del backup (visto: ENOSPC importando un correo de 30GB)."""
    try:
        if path and os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


def _move_into(src_dir: str, dst_dir: str, on_entry=None) -> None:
    """Mueve el contenido de src_dir dentro de dst_dir (mezcla, pisa como
    _copy_into) LIBERANDO el origen sobre la marcha.

    Si origen y destino están en el mismo filesystem, cada entrada es un rename
    instantáneo (cero espacio extra). Si cruza de dispositivo, shutil.move copia
    y borra entrada a entrada: el pico de disco es ~la entrada más grande (un
    buzón, una carpeta), no el total del dominio.

    `on_entry(nombre, i, n)`: se llama por cada entrada del PRIMER nivel antes
    de moverla (progreso legible por buzón/carpeta); la recursión no lo llama.
    """
    os.makedirs(dst_dir, exist_ok=True)
    entries = sorted(os.listdir(src_dir))
    for idx, entry in enumerate(entries, 1):
        if on_entry:
            on_entry(entry, idx, len(entries))
        s = os.path.join(src_dir, entry)
        d = os.path.join(dst_dir, entry)
        if (os.path.isdir(s) and not os.path.islink(s)
                and os.path.isdir(d) and not os.path.islink(d)):
            _move_into(s, d)                    # el destino ya la tiene → merge
            shutil.rmtree(s, ignore_errors=True)
        else:
            if os.path.lexists(d):              # pisar lo que hubiera
                if os.path.isdir(d) and not os.path.islink(d):
                    shutil.rmtree(d, ignore_errors=True)
                else:
                    try:
                        os.remove(d)
                    except OSError:
                        pass
            shutil.move(s, d)


# ─────────────────────────────────────────────────────────────────────────────
# Importación de BASE DE DATOS (BD + usuario + dump)
# ─────────────────────────────────────────────────────────────────────────────
def import_db(backup: "HestiaBackup", dbinfo: Dict, owner, db, report: ImportReport,
              progress=None):
    """Recrea una BD MariaDB y su usuario, e importa el dump.

    Intenta reutilizar el hash de contraseña original del usuario MySQL
    (`IDENTIFIED BY PASSWORD '<hash>'`). Si no se puede, genera una nueva y la
    añade al informe. Registra la BD en la tabla ClientDatabase del panel.
    Solo MySQL/MariaDB (Hestia con pgsql no es habitual; se omite con aviso).
    """
    from api.routes.databases import (
        _run_mariadb, _hash_password, _encrypt_password, _generate_password)
    from api.models.models_client_db import ClientDatabase

    name = dbinfo["db"]
    dbuser = dbinfo.get("dbuser") or name
    md5 = (dbinfo.get("md5") or "").strip()    # hash nativo de MySQL
    dbtype = dbinfo.get("type", "mysql")
    charset = dbinfo.get("charset") or "utf8mb4"

    if dbtype not in ("mysql", "mariadb"):
        report.fail("db", name, f"tipo {dbtype} no soportado (solo MySQL/MariaDB)")
        return

    # Identificadores: respetamos el nombre original del backup EXACTO (sin
    # re-prefijar ni quitar puntos), para que el sitio importado siga encontrando
    # su BD por el nombre de siempre.
    try:
        safe_name = _ident(name)
        safe_user = _ident(dbuser, maxlen=80)
    except ValueError as e:
        report.fail("db", name, str(e))
        return
    new_password = None

    # 1) Crear la BD. Idempotente: si ya existe (de un intento de migración
    #    anterior que quedó a medias), la recreamos — el dump del backup es la
    #    fuente de verdad, así que partir de una BD limpia es lo correcto. Sin
    #    esto, reintentar la migración fallaba con "database exists" (ERROR 1007).
    _run_mariadb(f"DROP DATABASE IF EXISTS `{safe_name}`;")
    _run_mariadb(f"CREATE DATABASE `{safe_name}` CHARACTER SET {charset};")

    # 2) Crear el usuario reutilizando el hash, con fallback a pass nueva.
    #    También idempotente: si el usuario ya existía, lo recreamos.
    _run_mariadb(f"DROP USER IF EXISTS '{safe_user}'@'localhost';")
    created_user = _create_db_user_with_hash(_run_mariadb, safe_user, md5)
    if not created_user:
        new_password = _generate_password()
        _run_mariadb(f"CREATE USER '{safe_user}'@'localhost' "
                     f"IDENTIFIED BY '{new_password}';")
        report.password("db", f"{name} (usuario {dbuser})", new_password)

    # 3) Permisos
    _run_mariadb(
        f"GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, DROP, INDEX, ALTER, "
        f"CREATE TEMPORARY TABLES, LOCK TABLES, EXECUTE, CREATE VIEW, SHOW VIEW, "
        f"CREATE ROUTINE, ALTER ROUTINE, EVENT, TRIGGER ON `{safe_name}`.* "
        f"TO '{safe_user}'@'localhost';")
    _run_mariadb("FLUSH PRIVILEGES;")

    # 4) Importar el dump (y liberar su espacio en cuanto está dentro)
    dump = dbinfo.get("_dump")
    if dump and os.path.isfile(dump):
        progress = progress or NullProgress()
        progress.set_phase(f"Importando la base de datos {name}…")
        dump_size = os.path.getsize(dump)
        _import_sql_dump(dump, safe_name)
        _remove_quiet(dump)
        progress.add(dump_size)

    # 5) Registrar en el panel (ClientDatabase). Sin la pass en claro del hash
    #    reusado, guardamos un placeholder de hash y dejamos enc=None.
    #    Idempotente: si ya había una fila (intento anterior), la actualizamos en
    #    vez de insertar (db_name es UNIQUE → un add duplicado petaría).
    pw_for_panel = new_password or ""
    suffix = name.split("_", 1)[-1] if "_" in name else name
    usuffix = dbuser.split("_", 1)[-1] if "_" in dbuser else dbuser
    pw_hash = _hash_password(pw_for_panel) if pw_for_panel else _hash_password("!imported!")
    pw_enc = _encrypt_password(pw_for_panel) if pw_for_panel else None
    client_db = db.query(ClientDatabase).filter(ClientDatabase.db_name == name).first()
    if client_db:
        client_db.user_id = owner.id
        client_db.db_user = dbuser
        client_db.db_user_suffix = usuffix[:48]
        client_db.db_password_hash = pw_hash
        client_db.db_password_enc = pw_enc
        client_db.db_charset = charset
    else:
        client_db = ClientDatabase(
            user_id=owner.id,
            db_name=name,
            db_name_suffix=suffix[:48],
            db_user=dbuser,
            db_user_suffix=usuffix[:48],
            db_password_hash=pw_hash,
            db_password_enc=pw_enc,
            db_charset=charset,
        )
        db.add(client_db)
    db.commit()

    detail = "con dump" if dump else "sin dump"
    detail += "; contraseña conservada" if created_user else "; contraseña NUEVA (ver informe)"
    report.ok("db", name, detail)


def _create_db_user_with_hash(run_sql, safe_user: str, md5: str) -> bool:
    """Crea el usuario MySQL reutilizando el hash original. True si lo logró.

    El hash de Hestia es el hash nativo de MySQL/MariaDB. Probamos dos sintaxis:
    la moderna (`IDENTIFIED WITH mysql_native_password AS '<hash>'`) y la clásica
    (`IDENTIFIED BY PASSWORD '<hash>'`). Si ninguna funciona, devolvemos False.
    """
    if not md5:
        return False
    # El hash nativo de mysql_native_password empieza por '*'. Otros formatos
    # (caching_sha2, argon…) no se pueden reinyectar fiablemente → fallback.
    candidates = []
    if md5.startswith("*"):
        candidates.append(
            f"CREATE USER '{safe_user}'@'localhost' "
            f"IDENTIFIED WITH mysql_native_password AS '{md5}';")
        candidates.append(
            f"CREATE USER '{safe_user}'@'localhost' "
            f"IDENTIFIED BY PASSWORD '{md5}';")
    for sql in candidates:
        try:
            run_sql(sql)
            return True
        except Exception:
            continue
    return False


def _import_sql_dump(dump_path: str, db_name: str) -> None:
    """Importa un dump .sql(.gz|.zst) en la BD indicada vía el cliente CLI."""
    import subprocess
    from api.routes.databases import (
        _mariadb_binary, MARIADB_HOST, MARIADB_PANEL_USER, MARIADB_PANEL_PASSWORD)

    # Descomprimir a un .sql temporal si hace falta.
    tmp_sql = None
    sql_path = dump_path
    if is_zst(dump_path):
        tmp_sql = dump_path + ".__tmp.sql"
        _zst_decompress(dump_path, tmp_sql)
        sql_path = tmp_sql
    elif dump_path.endswith(".gz"):
        import gzip, shutil as _sh
        tmp_sql = dump_path + ".__tmp.sql"
        with gzip.open(dump_path, "rb") as fin, open(tmp_sql, "wb") as fout:
            _sh.copyfileobj(fin, fout)
        sql_path = tmp_sql
    try:
        binary = _mariadb_binary()
        with open(sql_path, "rb") as fin:
            r = subprocess.run(
                [binary, f"--host={MARIADB_HOST}", f"--user={MARIADB_PANEL_USER}",
                 f"--password={MARIADB_PANEL_PASSWORD}", db_name],
                stdin=fin, capture_output=True, timeout=1800)
        if r.returncode != 0:
            err = r.stderr.decode("utf-8", "replace").strip()
            raise HestiaImportError(f"error importando el dump: {err[:300]}")
    finally:
        if tmp_sql and os.path.exists(tmp_sql):
            os.remove(tmp_sql)


# Nombres de BD/usuario que aceptamos TAL CUAL del origen. Hestia permite puntos
# y guiones (un usuario "midominio.com" crea BDs "midominio.com_wp"), y el
# wp-config del sitio usa ese nombre exacto: antes los quitábamos ("midominiocom_wp")
# y la web importada daba "Error establishing a database connection". Van siempre
# entre `backticks` / 'comillas', así que basta con excluir comillas, barras y
# espacios; el primer carácter no puede ser "-" (el nombre va como argv a mariadb).
_DB_IDENT_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-]*")


def _ident(s: str, maxlen: int = 64) -> str:
    """Valida un identificador de BD (máx. 64) o usuario MariaDB (máx. 80) y lo
    devuelve SIN modificar. ValueError si trae caracteres no admitidos."""
    s = s or ""
    if not _DB_IDENT_RE.fullmatch(s) or len(s) > maxlen:
        raise ValueError(f"nombre no admitido para MariaDB: {s!r}")
    return s


# ─────────────────────────────────────────────────────────────────────────────
# Importación de CORREO (dominio + buzones + maildir, reusando el hash)
# ─────────────────────────────────────────────────────────────────────────────
def _dovecot_scheme(md5: str) -> Optional[str]:
    """Prefijo de esquema Dovecot para un hash de Hestia, o None si desconocido."""
    if not md5:
        return None
    if md5.startswith("{"):       # ya viene con esquema (p.ej. {SHA512-CRYPT}$6$…)
        return md5
    if md5.startswith("$6$"):
        return "{SHA512-CRYPT}" + md5
    if md5.startswith("$5$"):
        return "{SHA256-CRYPT}" + md5
    # MD5-CRYPT ($1$): formato viejo de Hestia para cuentas antiguas. Dovecot lo
    # soporta; sin esto se generaba contraseña nueva innecesariamente.
    if md5.startswith("$1$"):
        return "{MD5-CRYPT}" + md5
    if md5.startswith(("$2y$", "$2a$", "$2b$")):
        return "{BLF-CRYPT}" + md5
    if md5.startswith("$argon2"):
        return "{ARGON2ID}" + md5 if "argon2id" in md5 else "{ARGON2I}" + md5
    return None


def import_mail(backup: "HestiaBackup", mailinfo: Dict, owner, db, report: ImportReport,
                progress=None):
    """Crea el dominio de correo y sus buzones, reutilizando el hash de cada uno.

    Estrategia: usa create_mailbox() (que monta maildir + postfix + dovecot) con
    una contraseña temporal y luego sobrescribe el hash en Dovecot con el ORIGINAL
    del backup vía _dovecot_set(). Así conservamos la contraseña del usuario sin
    duplicar toda la lógica de mailbox. Si el hash no es reconocible, dejamos la
    contraseña nueva y la reportamos.
    """
    import os as _os
    if _os.getenv("MAIL_ENABLED", "false").lower() != "true":
        report.fail("mail", mailinfo["domain"], "el módulo de correo no está activo")
        return

    from scripts.mail_manager import MailManager
    from api.models.models_mail import MailDomain, Mailbox
    from api.routes.databases import _generate_password

    progress = progress or NullProgress()
    domain = mailinfo["domain"]
    progress.set_phase(f"Creando buzones de {domain}…")
    mgr = MailManager()

    # 1) Dominio de correo + registro
    mgr.create_mail_domain(domain, owner.username)
    mail_domain = MailDomain(user_id=owner.id, domain_name=domain, is_active=True)
    db.add(mail_domain)
    db.commit()
    db.refresh(mail_domain)

    # 2) Buzones
    n_ok = 0
    for acc in mailinfo.get("accounts", []):
        user = acc["account"]
        email = f"{user}@{domain}"
        try:
            quota = _quota_to_mb(acc.get("quota", "0"))
            scheme = _dovecot_scheme((acc.get("md5") or "").strip())

            tmp_pw = _generate_password()
            mgr.create_mailbox(owner.username, domain, user, tmp_pw, quota_mb=quota)

            if scheme:
                # Sobrescribir el hash temporal con el ORIGINAL del backup.
                mgr._dovecot_set(email, scheme, owner.username, domain, user, quota)
                mgr._reload_dovecot()
                stored_hash = scheme
            else:
                stored_hash = mgr.hash_password(tmp_pw)
                report.password("mail", email, tmp_pw)

            # Reenvío (FWD): Hestia lo guarda como un campo del propio buzón.
            #   FWD          → destinos separados por coma
            #   FWD_ONLY=yes → redirección pura (no se guarda copia local)
            fwd_raw = acc.get("fwd") or ""
            # Los destinos vienen de un servidor AJENO: validarlos uno a uno antes
            # de que acaben en virtual_alias. Un destino con espacios o comillas
            # se escribiría crudo en el mapa de Postfix y el reenvío se perdería
            # en silencio. Se descarta el inválido y se sigue: un forward roto no
            # debe abortar la migración de la cuenta entera.
            from api.schemas.mail_schemas import validate_email_address
            fwd_to = []
            for d in fwd_raw.split(","):
                d = d.strip()
                if not d:
                    continue
                try:
                    fwd_to.append(validate_email_address(d, "dirección de reenvío"))
                except ValueError as e:
                    report.fail("mail-forward", f"{user}@{domain}",
                                f"destino descartado {d!r}: {e}")
            keep_copy = not acc.get("fwd_only", False)

            mbox = Mailbox(
                mail_domain_id=mail_domain.id,
                username=user,
                password_hash=stored_hash,
                quota_mb=quota,
                is_active=True,
                forward_to=", ".join(fwd_to) if fwd_to else None,
                forward_keep_copy=keep_copy if fwd_to else True,
            )
            db.add(mbox)
            db.commit()

            # Aplicar el reenvío a nivel de Postfix (virtual_alias).
            if fwd_to:
                try:
                    mgr.set_forward(domain, user, fwd_to, keep_copy=keep_copy)
                    detalle = "solo reenvío" if not keep_copy else "reenvío + copia"
                    report.ok("mail-forward", email,
                              f"{detalle} → {', '.join(fwd_to)}")
                except Exception as e:
                    report.fail("mail-forward", email, e)

            n_ok += 1
        except Exception as e:
            # ROLLBACK obligatorio: sin él, un fallo aquí (p.ej. un duplicado)
            # dejaba la sesión envenenada y arrastraba a los buzones restantes,
            # al maildir e incluso al SIGUIENTE dominio de correo.
            db.rollback()
            report.fail("mail-account", email, e)

    # 2b) Reenviadores sin buzón (cPanel): alias puros, sin crear un buzón vacío.
    _import_mail_aliases(mgr, mail_domain, mailinfo.get("aliases") or [], db, report)

    # 3) Restaurar los maildir reales. Hestia los trae en accounts.tar(.gz);
    #    cPanel los trae descomprimidos en una carpeta (_accounts_dir).
    acc_dir = mailinfo.get("_accounts_dir")
    acc_tar = mailinfo.get("accounts_tar")
    if not acc_tar and not acc_dir and hasattr(backup, "_find_data_archive"):
        acc_tar = backup._find_data_archive("mail", domain, "accounts")
    try:
        progress.set_phase(f"Restaurando los correos de {domain}…")
        if acc_dir and os.path.isdir(acc_dir):
            _restore_maildirs_dir(acc_dir, owner.username, domain)
        elif acc_tar and os.path.isfile(acc_tar):
            _restore_maildirs(acc_tar, owner.username, domain,
                              progress=progress)
    except Exception as e:
        db.rollback()
        report.fail("mail-data", domain, f"maildir no restaurado: {e}")

    # Suscribir INBOX + carpetas estándar en cada buzón. Sin esto, el maildir
    # restaurado puede quedar con la INBOX NO suscrita → muchos clientes (y la
    # vista del panel) no muestran los correos aunque estén ahí. (Bug observado
    # en migraciones de Hestia.)
    for acc in mailinfo.get("accounts", []):
        _subscribe_mailboxes(f"{acc['account']}@{domain}")

    # Suspensiones del origen (al FINAL: la restauración/suscripción necesita
    # los buzones activos en Dovecot). Dominio entero suspendido → todos sus
    # buzones; si no, solo los buzones marcados SUSPENDED en el backup.
    try:
        suspended_accs = {a["account"] for a in mailinfo.get("accounts", [])
                          if a.get("suspended")}
        if mailinfo.get("suspended"):
            from scripts.suspend_manager import suspend_mail_domain
            suspend_mail_domain(mail_domain, owner.username, True, db)
            report.ok("mail-suspend", domain,
                      "dominio de correo importado suspendido (como en el origen)")
        elif suspended_accs:
            from scripts.suspend_manager import suspend_mailbox
            db.refresh(mail_domain)
            n_susp = 0
            for mb in mail_domain.mailboxes:
                if mb.username in suspended_accs:
                    suspend_mailbox(mb, owner.username, True)
                    mb.is_suspended = True
                    n_susp += 1
            db.commit()
            if n_susp:
                report.ok("mail-suspend", domain,
                          f"{n_susp} buzón(es) importados suspendidos (como en el origen)")
    except Exception as e:
        report.fail("mail-suspend", domain, e)

    report.ok("mail", domain, f"{n_ok} buzón(es)")


def _import_mail_aliases(mgr, mail_domain, aliases: List[Dict], db, report: "ImportReport"):
    """Crea los alias de correo del backup ({source, destinations}); source '@'
    = catch-all. Destinos validados (vienen de un servidor ajeno)."""
    from api.models.models_mail import MailAlias
    from api.schemas.mail_schemas import validate_email_address
    domain = mail_domain.domain_name
    for al in aliases:
        src = (al.get("source") or "").strip().lower()
        label = "catch-all" if src == "@" else f"{src}@{domain}"
        dests = []
        for d in al.get("destinations") or []:
            try:
                dests.append(validate_email_address(d, "dirección de destino"))
            except ValueError as e:
                report.fail("mail-alias", label, f"destino descartado {d!r}: {e}")
        if not src or not dests:
            continue
        dest = ",".join(dests)
        try:
            db.add(MailAlias(mail_domain_id=mail_domain.id, source=src, destination=dest))
            db.commit()
            if src == "@":
                mgr.set_catch_all(domain, dest)
            else:
                mgr.create_alias(domain, src, dest)
            report.ok("mail-alias", label, f"→ {', '.join(dests)}")
        except Exception as e:
            db.rollback()
            report.fail("mail-alias", label, e)


def _subscribe_mailboxes(email: str) -> None:
    """Suscribe INBOX + carpetas estándar en un buzón (idempotente)."""
    import subprocess
    folders = ["INBOX", "Sent", "Drafts", "Trash", "Junk", "Archive"]
    try:
        subprocess.run(["doveadm", "mailbox", "subscribe", "-u", email] + folders,
                       capture_output=True, timeout=30)
    except Exception as e:
        logger.warning(f"No se pudieron suscribir carpetas de {email}: {e}")


def _restore_maildirs_dir(src_dir: str, panel_username: str, domain: str) -> None:
    """Copia los maildir ya descomprimidos (cPanel) al mail dir del dominio."""
    import subprocess
    dest = f"/home/{panel_username}/mail/{domain}"
    _copy_into(src_dir, dest)
    subprocess.run(["chown", "-R", "vmail:vmail", dest], capture_output=True)


def _restore_maildirs(acc_tar: str, panel_username: str, domain: str,
                      progress=None) -> None:
    """Extrae accounts.tar y MUEVE los maildirs al mail dir del dominio.

    Ahorro de disco (correos grandes): el tmp se crea JUNTO al destino (mismo
    filesystem) para que mover cada buzón sea un rename sin duplicar espacio, y
    el accounts.tar se borra en cuanto está extraído. El pico pasa de ~3x el
    tamaño del correo a ~1x. Los restos de un proceso matado (OOM) los barre
    purge_migration_tmp al arrancar.
    """
    import subprocess
    progress = progress or NullProgress()
    dest = f"/home/{panel_username}/mail/{domain}"
    parent = os.path.dirname(dest)
    try:
        os.makedirs(parent, exist_ok=True)
        tmp = tempfile.mkdtemp(prefix="svq_maildata_", dir=parent)
    except OSError:
        tmp = tempfile.mkdtemp(prefix="svq_maildata_", dir=_tmp_dir())
    try:
        extract_data_archive(acc_tar, tmp, progress.add)
        _remove_quiet(acc_tar)   # ya extraído: liberar su tamaño AHORA
        # El tar suele contener {cuenta}/{cur,new,tmp}. Movemos su contenido.
        src = tmp
        # Si está anidado un nivel, ajustamos. OJO: un dominio con UNA sola
        # cuenta también produce una única carpeta ({cuenta}/), pero esa carpeta
        # ES el buzón, no un envoltorio: descender ahí volcaría cur/new/.Sent…
        # al nivel del dominio y el buzón quedaría "vacío" para Dovecot.
        entries = os.listdir(tmp)
        if len(entries) == 1 and os.path.isdir(os.path.join(tmp, entries[0])):
            inner = os.path.join(tmp, entries[0])
            is_maildir = any(os.path.isdir(os.path.join(inner, m))
                             for m in ("cur", "new", "tmp"))
            if not is_maildir and any(
                    os.path.isdir(os.path.join(inner, e))
                    for e in os.listdir(inner)):
                src = inner
        # Fase legible por buzón: sin esto, tras contar los bytes extraídos el
        # porcentaje aparca en 99% "Restaurando…" mientras se colocan los
        # buzones, sin señal de vida.
        _move_into(src, dest, on_entry=lambda name, i, n: progress.set_phase(
            f"Colocando el buzón {name}@{domain} ({i}/{n})…"))
        subprocess.run(["chown", "-R", "vmail:vmail", dest], capture_output=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _quota_to_mb(q: str) -> int:
    q = (q or "").strip().lower()
    if q in ("", "0", "unlimited"):
        return 0
    try:
        return int(float(q))
    except ValueError:
        return 1024


# ─────────────────────────────────────────────────────────────────────────────
# Propuesta de DNS (clasifica registros del backup; NO toca nada)
# ─────────────────────────────────────────────────────────────────────────────
# Tipos que descartamos: los nameservers y el SOA los genera SVQPanel para este
# servidor; importar los del backup dejaría la zona apuntando al panel viejo.
_DNS_DISCARD_TYPES = {"NS", "SOA"}


def build_dns_proposal(zoneinfo: Dict, server_ipv4: Optional[str],
                       server_ipv6: Optional[str], old_ip: Optional[str],
                       panel_ns: Optional[List[str]] = None) -> List[Dict]:
    """Convierte los registros crudos del backup en una propuesta clasificada.

    Cada registro propuesto: {name, type, content, ttl, priority,
        action: 'keep'|'rewrite'|'discard', rewrite_suggested: bool,
        original_content, new_content, note, include: bool}.

    Reglas (el núcleo del fix):
      - NS/SOA → action='discard' (los pone SVQPanel).
      - A/AAAA cuyo content == old_ip (la IP del servidor Hestia viejo) →
        rewrite a la IP de SVQPanel. CUALQUIER OTRA IP se MANTIENE intacta
        (correo externo, oficina, otro hosting…).
      - Resto (CNAME/MX/TXT/SRV/CAA…) → keep.
    Esto es solo una SUGERENCIA: el usuario decide cada registro en la UI.
    """
    proposal = []
    default_ttl = int(zoneinfo.get("ttl") or 14400)

    # Los NS de ESTE servidor (nssvq1/nssvq2…) se añaden como registros nuevos
    # para que el usuario los vea en la propuesta. Los NS del backup se descartan
    # más abajo (apuntan al panel viejo). create_zone los pondrá igualmente, pero
    # mostrarlos aquí evita la sensación de "se queda sin NS".
    for ns in (panel_ns or []):
        ns = (ns or "").strip()
        if not ns:
            continue
        if not ns.endswith("."):
            ns += "."
        proposal.append({
            "name": "@", "type": "NS", "content": ns,
            "ttl": default_ttl, "priority": 0,
            "original_content": ns, "new_content": ns,
            "rewrite_suggested": False, "action": "add", "include": True,
            "note": "Nameserver de este servidor (lo añade SVQPanel).",
        })

    for rec in zoneinfo.get("_records", []):
        rtype = (rec.get("TYPE") or "").upper()
        name = rec.get("RECORD") or "@"
        content = rec.get("VALUE") or ""
        if not rtype:
            continue
        try:
            ttl = int(rec.get("TTL") or default_ttl)
        except (ValueError, TypeError):
            ttl = default_ttl
        try:
            priority = int(rec.get("PRIORITY") or 0)
        except (ValueError, TypeError):
            priority = 0

        item = {
            "name": name, "type": rtype, "content": content,
            "ttl": ttl, "priority": priority,
            "original_content": content, "new_content": content,
            "rewrite_suggested": False, "note": "",
        }

        if rtype in _DNS_DISCARD_TYPES:
            item["action"] = "discard"
            item["include"] = False
            item["note"] = "Lo genera SVQPanel (nameservers/SOA del panel)."
        elif rtype == "A" and old_ip and content.strip() == old_ip.strip() and server_ipv4:
            item["action"] = "rewrite"
            item["rewrite_suggested"] = True
            item["new_content"] = server_ipv4
            item["include"] = True
            item["note"] = "Apuntaba al servidor antiguo → se reescribe a este servidor."
        elif rtype == "AAAA" and old_ip and server_ipv6 and content.strip() == (old_ip.strip()):
            # (poco común: AAAA == old_ip textual)
            item["action"] = "rewrite"
            item["rewrite_suggested"] = True
            item["new_content"] = server_ipv6
            item["include"] = True
            item["note"] = "Apuntaba al servidor antiguo → se reescribe a este servidor."
        elif rtype == "TXT" and _is_spf(content) and old_ip and old_ip.strip() in content:
            # SPF con la IP del servidor antiguo embebida (ip4:/ip6:): reescribir
            # esa IP a la de este servidor; el resto del registro se respeta.
            new_spf = _rewrite_spf_ip(content, old_ip.strip(), server_ipv4, server_ipv6)
            item["action"] = "rewrite"
            item["rewrite_suggested"] = True
            item["new_content"] = new_spf
            item["include"] = True
            item["note"] = "El SPF incluía la IP del servidor antiguo → se reescribe a esta."
        else:
            item["action"] = "keep"
            item["include"] = True
            if rtype in ("A", "AAAA"):
                item["note"] = "Apunta a otra IP (no al hosting migrado): se mantiene."

        proposal.append(item)
    return proposal


def _is_spf(content: str) -> bool:
    c = (content or "").strip().strip('"').lower()
    return c.startswith("v=spf1")


def _rewrite_spf_ip(content: str, old_ip: str, new_ipv4: Optional[str],
                    new_ipv6: Optional[str]) -> str:
    """Sustituye la IP antigua dentro de un SPF (ip4:/ip6:) por la de este
    servidor. Conserva las comillas y el resto de mecanismos intactos."""
    new = content
    if new_ipv4:
        # ip4:OLD  (con o sin máscara /NN)
        new = re.sub(r"(ip4:)" + re.escape(old_ip) + r"(\b)",
                     r"\g<1>" + new_ipv4 + r"\g<2>", new)
        # old_ip suelta usada como ip4 sin prefijo no es válida en SPF; el caso
        # real es ip4:old_ip, ya cubierto arriba.
    if new_ipv6 and ":" in old_ip:
        new = re.sub(r"(ip6:)" + re.escape(old_ip) + r"(\b)",
                     r"\g<1>" + new_ipv6 + r"\g<2>", new)
    return new


def _normalize_txt_content(content: str) -> str:
    """Convierte un TXT en formato de fichero de zona a su valor crudo.

    Los backups traen los TXT tal cual estaban en la zona BIND: con comillas
    ("v=spf1 …"), en trozos ("parte1" "parte2" — claves DKIM largas) y con
    puntos y coma escapados (\\;). Guardado así, ningún buscador del panel lo
    encuentra (LIKE 'v=spf1%', apply_ip6_to_spf, detector de SPF duplicado…).
    El valor crudo se sirve bien: el render de zona vuelve a entrecomillar.
    """
    c = (content or "").strip()
    if '"' in c:
        parts = re.findall(r'"([^"]*)"', c)
        if parts:
            c = "".join(parts)   # los trozos de un TXT se concatenan (RFC 1035)
    return c.replace("\\;", ";").strip()


def _mark_subdomain(db, d, parent_name: str, owner, server_ipv6: Optional[str], report: ImportReport):
    """Marca el Domain como subdominio de `parent_name` y regenera su vhost. La web
    se importa ANTES que el DNS, con vhost de dominio principal (www.sub… + forzar
    www); si no se regenera, el subdominio redirige a www.sub.dominio, que no
    existe (caso real: tienda.techocamper.com)."""
    d.is_subdomain = True
    d.parent_domain = parent_name
    # apply_subdomain_dns publica el AAAA con server_ipv6: hay que
    # reflejarlo en el Domain o el panel creerá que el subdominio no
    # tiene IPv6 y no actualizará ese registro si la IPv6 cambia.
    if server_ipv6 and not d.ipv6:
        d.ipv6 = server_ipv6
    db.commit()
    try:
        from api.routes.domains import _regenerate_domain_vhost
        _regenerate_domain_vhost(d, owner)
    except Exception as e:
        report.fail("web-vhost", d.domain_name, f"vhost de subdominio no regenerado: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# Importación de DNS (zona + registros aprobados)
# ─────────────────────────────────────────────────────────────────────────────
def _publish_zone(zone, db, domain: str, report: "ImportReport") -> None:
    """Publica la zona igual que la vista DNS: cluster (ns1 → ns2) si lo hay,
    si no BIND local. Un fallo se apunta en el informe en vez de perderse: la
    zona queda en la BD y se puede reenviar con «Regenerar» en la vista DNS."""
    from api.routes.dns import _sync_zone_to_bind
    try:
        _sync_zone_to_bind(zone, db)
    except PermissionError:
        pass
    except Exception as e:
        report.fail("dns", domain, f"zona creada pero NO publicada en los DNS: {e}")


def import_dns(backup: "HestiaBackup", zoneinfo: Dict, owner, db, report: ImportReport,
               approved_records: Optional[List[Dict]] = None,
               server_ipv4: Optional[str] = None, server_ipv6: Optional[str] = None):
    """Crea la zona DNS con los registros APROBADOS por el usuario.

    Si `approved_records` es None (p. ej. import por CLI sin UI), se usa la
    propuesta automática (rewrite de la IP vieja, mantener el resto). Los NS y el
    SOA SIEMPRE los pone SVQPanel (create_zone), nunca el backup.
    """
    from scripts.dns_manager import DNSManager
    from api.models.models_dns import DnsZone, DnsRecord
    from api.models.models_domain import Domain as _Domain

    domain = zoneinfo["domain"]
    old_ip = zoneinfo.get("ip")

    # ¿Es en realidad un SUBDOMINIO de una zona del panel (incluida una recién
    # importada en esta misma pasada — el bucle procesa los padres primero)?
    # → NO crear zona propia: A/AAAA en la zona padre + marcar el Domain,
    # igual que el alta manual. Los backups de Hestia traen una zona por CADA
    # dominio, subdominios incluidos; importarla tal cual dejaba una zona
    # redundante (lo que arregla a posteriori el CLI convert_subdomains).
    try:
        from api.routes.dns import find_parent_zone, apply_subdomain_dns
        parent = find_parent_zone(db, domain)
    except Exception:
        parent = None
    if parent:
        res = apply_subdomain_dns(db, domain, ipv4=server_ipv4 or old_ip,
                                  ipv6=server_ipv6)
        if res == "parent":
            d = db.query(_Domain).filter(_Domain.domain_name == domain).first()
            if d:
                _mark_subdomain(db, d, parent.domain_name, owner, server_ipv6, report)
            report.ok("dns", domain,
                      f"subdominio de {parent.domain_name}: A en la zona padre "
                      "(sin zona propia)")
            return

    mgr = DNSManager()

    # NS/SOA + zona base la crea SVQPanel apuntando a ESTE servidor. Sin pasar
    # ns1 explícito el SOA quedaba con el placeholder ns1.svqpanel.local
    # (default de la columna): las zonas importadas lo publicaban en el cluster.
    from scripts.dns_manager import get_panel_nameservers
    try:
        ns1, ns2 = get_panel_nameservers(db)
    except Exception:
        ns1 = ns2 = None
    try:
        serial = mgr.create_zone(domain, ipv4=server_ipv4 or old_ip, ns1=ns1, ns2=ns2)
    except PermissionError:
        from scripts.dns_manager import next_serial
        serial = next_serial()

    zone = DnsZone(domain_name=domain, serial=serial,
                   ip_address=server_ipv4 or old_ip, soa_ns=ns1 or None,
                   ttl=int(zoneinfo.get("ttl") or 14400))
    db.add(zone)
    db.commit()
    db.refresh(zone)

    # Registros a crear: los aprobados por el usuario o, en su defecto, la
    # propuesta automática.
    if approved_records is None:
        approved_records = build_dns_proposal(zoneinfo, server_ipv4, server_ipv6, old_ip)

    n = 0
    for rec in approved_records:
        try:
            if not rec.get("include", True):
                continue
            rtype = (rec.get("type") or "").upper()
            if not rtype:
                continue
            # NS/SOA del BACKUP se descartan (apuntan al panel viejo). Pero los NS
            # de ESTE servidor (action='add') SÍ se crean: son los nuestros.
            if rtype in _DNS_DISCARD_TYPES and rec.get("action") != "add":
                continue
            # El valor final: si la acción es rewrite usamos new_content; si no,
            # el content (que el usuario pudo editar en la UI).
            if rec.get("action") == "rewrite":
                content = rec.get("new_content") or rec.get("content") or ""
            else:
                content = rec.get("content") or ""
            if not content:
                continue
            # TXT: normalizar las comillas del formato de zona ("v=spf1 …" o
            # varios trozos "a" "b" de claves DKIM largas). Guardarlas DENTRO
            # del contenido rompía todos los buscadores del panel (LIKE
            # v=spf1%, apply_ip6_to_spf…) — visto 3 veces con zonas de Hestia.
            # El render de la zona vuelve a entrecomillar al servir.
            if rtype == "TXT":
                content = _normalize_txt_content(content)
            db.add(DnsRecord(
                zone_id=zone.id,
                record_type=rtype,
                name=rec.get("name") or "@",
                content=content,
                ttl=int(rec.get("ttl") or zoneinfo.get("ttl") or 14400),
                priority=int(rec.get("priority") or 0),
            ))
            n += 1
        except Exception:
            continue
    db.commit()

    # Publicar la zona con los registros aprobados: al cluster si lo hay, si no
    # al BIND local. Antes solo se recargaba el BIND local y, con cluster, la
    # zona no llegaba a los NS públicos (solo de rebote, si luego se tocaba el
    # SPF del correo).
    _publish_zone(zone, db, domain, report)

    # SPF: añadir la IPv6 por la que SALE el correo de este servidor. El SPF del
    # backup solo trae la IP vieja reescrita (ip4:) y con `-all` el correo que
    # Postfix envíe por IPv6 (Gmail, Outlook…) fallaba el SPF (obradormarilo.com,
    # oct 2026). Misma función que al cambiar la IP de salida en el panel; solo
    # si el correo del dominio está en este servidor (import_mail va antes).
    try:
        from api.models.models_mail import MailDomain
        from api.routes.mail import _sync_spf_out_ip6
        md = db.query(MailDomain).filter(MailDomain.domain_name == domain).first()
        if md:
            dom = db.query(_Domain).filter(_Domain.domain_name == domain).first()
            pref = getattr(md, "mail_out_ip_pref", "ipv4") or "ipv4"
            if _sync_spf_out_ip6(md, dom.ipv6 if dom else None, pref, db):
                report.ok("dns", domain, "SPF: añadida la IPv6 de salida del correo")
    except Exception as e:
        logger.warning(f"[import] SPF ip6 de {domain}: {e}")

    report.ok("dns", domain, f"{n} registro(s) (NS/SOA de SVQPanel)")


# ─────────────────────────────────────────────────────────────────────────────
# Orquestador de la importación (lo invoca el job en segundo plano)
# ─────────────────────────────────────────────────────────────────────────────
def open_backup(source_panel: str, tar_path: str, config_only: bool = False,
                progress_cb=None):
    """Factory: devuelve el backup adecuado según el panel de origen.

    Tanto HestiaBackup como CpanelBackup exponen analyze() y son context managers,
    así que el resto del pipeline los usa indistintamente.

    `config_only`: en el ANÁLISIS, no extrae los datos pesados (web/buzones/dumps)
    — basta con los .conf para el manifiesto y evita extraer varios GB (el 504).
    La importación real abre el backup SIN config_only (extrae todo).
    `progress_cb(n)`: bytes extraídos del tar (progreso del import en la UI).
    """
    if (source_panel or "hestia").lower() == "cwp":
        from scripts.cwp_import import CwpBackup
        return CwpBackup(tar_path, config_only=config_only, progress_cb=progress_cb)
    if (source_panel or "hestia").lower() == "cpanel":
        from scripts.cpanel_import import CpanelBackup
        try:
            return CpanelBackup(tar_path, config_only=config_only)
        except TypeError:
            return CpanelBackup(tar_path)  # cpanel aún no soporta config_only
    return HestiaBackup(tar_path, config_only=config_only, progress_cb=progress_cb)


def _adapt_cron_command(cmd: str, new_user: str, installed_php: List[str],
                        domain_php: Dict[str, str]) -> str:
    """Adapta un comando de cron del Hestia origen a nuestro sistema:
      - /home/USUARIO_VIEJO/ → /home/USUARIO_NUEVO/  (detecta el viejo del path)
      - phpX.Y → la versión del dominio (si el dominio del path tiene otra) o, si
        esa versión no está instalada, la más cercana instalada.
    """
    import re
    # 1) Reescribir /home/<viejo>/ → /home/<nuevo>/
    cmd = re.sub(r"/home/[A-Za-z0-9._-]+/", f"/home/{new_user}/", cmd)

    # 2) Versión de PHP: si el comando referencia un dominio del que sabemos su
    #    versión, usarla; si no, dejar la que trae salvo que no esté instalada.
    m_dom = re.search(r"/home/[^/]+/web/([^/]+)/", cmd)
    target_ver = None
    if m_dom and m_dom.group(1) in domain_php:
        target_ver = domain_php[m_dom.group(1)]

    def _fix_php(match):
        old = match.group(1)  # ej "8.1"
        ver = target_ver or old
        if installed_php and ver not in installed_php:
            # versión no instalada → la instalada más alta (mejor que romper)
            ver = installed_php[-1]
        return f"php{ver}"

    cmd = re.sub(r"php(\d+\.\d+)", _fix_php, cmd)
    return cmd


def import_cron(job: Dict, owner, db, report: "ImportReport"):
    """Crea un CronJob en el panel a partir de un job del backup, adaptando la
    ruta (/home/viejo → /home/owner) y la versión de PHP. Respeta el estado
    suspendido del origen. Asocia el cron al dominio si la ruta lo identifica."""
    from api.models.models_cron import CronJob
    from api.models.models_domain import Domain

    cmd = (job.get("cmd") or "").strip()
    if not cmd:
        return

    installed = installed_php_versions()
    # Mapa dominio→versión PHP de los dominios del propietario (para ajustar phpX.Y).
    domain_php = {d.domain_name: d.php_version
                  for d in db.query(Domain).filter(Domain.user_id == owner.id).all()}
    new_cmd = _adapt_cron_command(cmd, owner.username, installed, domain_php)

    # Asociar al dominio si la ruta lo identifica (/home/user/web/DOMINIO/...).
    import re
    domain_id = None
    m = re.search(r"/web/([^/]+)/", new_cmd)
    if m:
        d = db.query(Domain).filter(Domain.domain_name == m.group(1),
                                    Domain.user_id == owner.id).first()
        domain_id = d.id if d else None

    cj = CronJob(
        user_id=owner.id, domain_id=domain_id,
        minute=job.get("min", "*"), hour=job.get("hour", "*"),
        day=job.get("day", "*"), month=job.get("month", "*"),
        weekday=job.get("wday", "*"),
        command=new_cmd,
        comment=f"Importado de {job.get('origin') or 'Hestia'}",
        is_active=not job.get("suspended", False),
    )
    db.add(cj)
    db.commit()
    db.refresh(cj)

    # Escribir al crontab del sistema solo si está activo (los suspendidos viven
    # en la BD del panel pero no se ejecutan, igual que un cron suspendido normal).
    if cj.is_active:
        try:
            from scripts.cron_manager import CronManager
            CronManager().add_cron(owner.username, cj.id, cj.minute, cj.hour,
                                   cj.day, cj.month, cj.weekday, cj.command,
                                   comment=cj.comment or "")
        except Exception as e:
            logger.warning(f"cron importado {cj.id} no escrito al crontab: {e}")

    report.ok("cron", new_cmd[:50],
              "suspendido" if job.get("suspended") else "activo")


def run_import(tar_path: str, target_user_id: int, scope: List[str], db,
               dns_records: Optional[Dict[str, List[Dict]]] = None,
               source_panel: str = "hestia", cleanup_tar: bool = False,
               progress=None) -> Dict:
    """Importa el backup al usuario destino. Devuelve el informe (dict).

    `scope`: subconjunto de {'web','db','mail','dns'}. Asume que el preflight de
    conflictos ya pasó (terreno limpio). Cada recurso se registra en el informe;
    un fallo en uno no aborta los demás.
    `dns_records`: {domain: [registros aprobados]} desde la UI. Si una zona no
    está, se usa la propuesta automática.
    `source_panel`: 'hestia' | 'cpanel' | 'cwp'.
    `cleanup_tar`: el .tar es un temporal NUESTRO (upload/descarga, no una ruta
    del admin) → se borra en cuanto está extraído, liberando su tamaño para el
    resto de la importación (baja el pico de disco en backups grandes).
    `progress`: objeto con la interfaz de NullProgress; el % va por BYTES
    (extracción del tar + restauración de los datos internos del scope).
    """
    from api.models.models_user import User

    report = ImportReport()
    progress = progress or NullProgress()
    dns_records = dns_records or {}
    owner = db.query(User).filter(User.id == target_user_id).first()
    if not owner:
        raise HestiaImportError("El usuario destino no existe.")
    if owner.role == "admin" or owner.is_admin:
        raise HestiaImportError(
            "El destino no puede ser un administrador; elige una cuenta de cliente.")

    # IPs de ESTE servidor (destino de las reescrituras). Autodetecta si no está
    # en Settings (mismo helper que usa la creación de zonas DNS del panel).
    server_ipv4 = server_ipv6 = None
    try:
        from api.routes.dns import _get_server_ipv4
        server_ipv4 = _get_server_ipv4(db) or None
    except Exception:
        pass
    try:
        from api.models.models_settings import Settings as _S
        _s = db.query(_S).filter(_S.id == 1).first()
        if _s:
            server_ipv6 = getattr(_s, "server_ipv6", None) or None
    except Exception:
        pass

    # Progreso por bytes. Total provisional durante la extracción: el tar + ~su
    # mismo volumen de restauración (los datos pesados viajan DENTRO del tar).
    # Tras extraer se recalcula con los tamaños reales de los datos del scope.
    tar_size = 0
    try:
        tar_size = os.path.getsize(tar_path)
    except OSError:
        pass
    progress.set_total(max(1, tar_size * 2))
    progress.set_phase("Extrayendo el backup…")

    with open_backup(source_panel, tar_path, progress_cb=progress.add) as backup:
        manifest = backup.analyze()

        # El backup ya está extraído en su tmpdir: si el .tar era un temporal
        # nuestro, borrarlo YA (no al final) recorta el pico de disco en su
        # tamaño completo durante toda la restauración.
        if cleanup_tar:
            _remove_quiet(tar_path)

        # Total REAL: extracción (hecha = tar_size) + bytes de los archivos de
        # datos que se van a restaurar según el scope (web data, dumps, buzones).
        def _sz(p):
            try:
                return os.path.getsize(p) if p and os.path.isfile(p) else 0
            except OSError:
                return 0
        data_total = 0
        if "web" in scope:
            data_total += sum(_sz(w.get("_data_tar")) for w in manifest.get("web", []))
        if "db" in scope:
            data_total += sum(_sz(d.get("_dump")) for d in manifest.get("db", []))
        if "mail" in scope:
            for m_ in manifest.get("mail", []):
                t = m_.get("accounts_tar")
                if not t and hasattr(backup, "_find_data_archive"):
                    t = backup._find_data_archive("mail", m_["domain"], "accounts")
                data_total += _sz(t)
        progress.set_total(max(1, tar_size + data_total), done=tar_size)

        if "web" in scope:
            for web in manifest["web"]:
                try:
                    import_web(backup, web, owner, db, report, progress=progress)
                except Exception as e:
                    db.rollback()
                    report.fail("web", web["domain"], e)

        if "db" in scope:
            for dbinfo in manifest["db"]:
                try:
                    import_db(backup, dbinfo, owner, db, report, progress=progress)
                except Exception as e:
                    db.rollback()
                    report.fail("db", dbinfo["db"], e)

        if "mail" in scope:
            for mailinfo in manifest["mail"]:
                try:
                    import_mail(backup, mailinfo, owner, db, report,
                                progress=progress)
                except Exception as e:
                    db.rollback()
                    report.fail("mail", mailinfo["domain"], e)

        if "dns" in scope:
            progress.set_phase("Configurando las zonas DNS…")
            # Padres primero (menos etiquetas): así, cuando llegue la zona de
            # un subdominio, su padre ya existe y import_dns lo detecta.
            for zoneinfo in sorted(manifest["dns"],
                                   key=lambda z_: z_["domain"].count(".")):
                try:
                    approved = dns_records.get(zoneinfo["domain"])
                    import_dns(backup, zoneinfo, owner, db, report,
                               approved_records=approved,
                               server_ipv4=server_ipv4, server_ipv6=server_ipv6)
                except Exception as e:
                    db.rollback()
                    report.fail("dns", zoneinfo["domain"], e)

        progress.set_phase("Finalizando (registro de dominios, crons, zonas)…")

        # Dominios traídos SOLO como correo y/o DNS (el ámbito web no se importó
        # o el backup no traía web para ellos) → registrarlos en Dominios como
        # «solo correo\DNS», igual que si se hubieran creado a mano con esa
        # opción. Corre DESPUÉS de web: si import_web ya creó el Domain, el
        # helper lo detecta y no hace nada.
        if ("mail" in scope) or ("dns" in scope):
            names: List[str] = []
            if "mail" in scope:
                names += [m["domain"] for m in manifest.get("mail", [])]
            if "dns" in scope:
                names += [z["domain"] for z in manifest.get("dns", [])]
            for name in dict.fromkeys(names):   # únicos, en orden
                try:
                    _ensure_mail_dns_only_domain(name, owner, db, report, server_ipv4)
                except Exception as e:
                    db.rollback()
                    report.fail("domain", name, f"registro solo correo\\DNS: {e}")

        if "cron" in scope:
            for job in manifest.get("cron", []):
                try:
                    import_cron(job, owner, db, report)
                except Exception as e:
                    db.rollback()
                    report.fail("cron", (job.get("cmd") or "")[:40], e)

        # Aunque NO se importe el DNS del backup, todo dominio web migrado debe
        # tener una zona DNS con el template por defecto (igual que un dominio
        # creado normalmente en el panel) — si no, queda sin DNS propio. Los
        # dominios SOLO correo la reciben únicamente si el ámbito dns va
        # marcado: si el usuario no lo marca es que su DNS se administra FUERA
        # (registrador/otro proveedor) y una zona aquí solo estorbaría — los
        # registros de correo (MX/SPF/DKIM…) los crea allí. Idempotente: no
        # pisa zonas ya importadas por el ámbito dns.
        zone_targets: List[str] = []
        if "web" in scope:
            zone_targets += [w["domain"] for w in manifest.get("web", [])]
        if "mail" in scope and "dns" in scope:
            zone_targets += [m_["domain"] for m_ in manifest.get("mail", [])]
        # Procesar primero los dominios "padre" (menos etiquetas) y luego los
        # subdominios, para que la zona padre exista cuando se cuelgue el sub.
        for name in sorted(dict.fromkeys(zone_targets),
                           key=lambda d_: d_.count(".")):
            try:
                _ensure_default_zone(name, owner, db, report,
                                     server_ipv4, server_ipv6)
            except Exception as e:
                db.rollback()
                report.fail("dns", name, f"zona por defecto: {e}")

        # WordPress importado: .htaccess con sus reglas y canónico según su home.
        # Al final: necesita los ficheros (web) Y la base de datos (db) ya dentro.
        if "web" in scope:
            for web in manifest.get("web", []):
                try:
                    _finalize_wordpress(web["domain"], owner, db, report)
                except Exception as e:
                    db.rollback()
                    report.fail("wp-ajustes", web["domain"], e)

        # Pasos propios del panel de origen (CWP: rutas de las webs, DKIM con su
        # selector, Sieve, autorespuestas). Antes de reconciliar el DKIM: si el
        # origen trae la clave, el TXT se reconcilia con ESA clave.
        if hasattr(backup, "post_import"):
            try:
                backup.post_import(manifest, owner, db, report, scope)
            except Exception as e:
                db.rollback()
                report.fail("post-import", manifest.get("system") or "?", e)

        # DKIM: la zona importada del backup publica la clave pública VIEJA
        # del servidor origen, pero aquí Rspamd firma con una clave nueva →
        # reconciliar el TXT con la clave real (si no, DKIM_INVALID en todos
        # los correos del dominio). Corre al final: las zonas ya existen.
        if "mail" in scope:
            for m_ in manifest.get("mail", []):
                try:
                    _reconcile_dkim_txt(m_["domain"], db, report)
                except Exception as e:
                    db.rollback()
                    report.fail("dkim", m_["domain"], f"reconciliar TXT: {e}")

    return report.to_dict()


_WP_HTACCESS_BLOCK = """
# BEGIN WordPress
<IfModule mod_rewrite.c>
RewriteEngine On
RewriteRule .* - [E=HTTP_AUTHORIZATION:%{HTTP:Authorization}]
RewriteBase /
RewriteRule ^index\\.php$ - [L]
RewriteCond %{REQUEST_FILENAME} !-f
RewriteCond %{REQUEST_FILENAME} !-d
RewriteRule . /index.php [L]
</IfModule>
# END WordPress
"""


def _is_wordpress(root: str) -> bool:
    return bool(root) and os.path.isfile(os.path.join(root, "wp-config.php")) \
        and os.path.isfile(os.path.join(root, "wp-includes", "version.php"))


def ensure_wp_htaccess(root: str, owner_username: Optional[str] = None) -> bool:
    """Añade el bloque estándar de WordPress al .htaccess si no tiene reglas de
    WordPress. Devuelve True si lo añadió.

    Una web que en Hestia iba con nginx no necesitaba .htaccess (nginx resolvía
    los enlaces permanentes); en modo Apache+Nginx sin este bloque TODAS las
    páginas interiores dan 404 (5 de 12 webs migradas en oct 2026). El resto del
    .htaccess se conserva tal cual.
    """
    ht = os.path.join(root, ".htaccess")
    try:
        with open(ht, encoding="utf-8", errors="surrogateescape") as f:
            content = f.read()
    except FileNotFoundError:
        content = ""
    if "BEGIN WordPress" in content or re.search(r"RewriteRule\s+\.\s+/?index\.php", content):
        return False
    with open(ht, "w", encoding="utf-8", errors="surrogateescape") as f:
        f.write(content.rstrip("\n") + ("\n" if content else "") + _WP_HTACCESS_BLOCK.lstrip("\n"))
    if owner_username:
        import subprocess
        try:
            subprocess.run(["chown", f"{owner_username}:{owner_username}", ht], capture_output=True)
        except OSError:
            pass        # sin chown (desarrollo): el contenido ya está escrito
    return True


def canonical_from_home(home: str, domain: str) -> Optional[str]:
    """'www' / 'non-www' según el host del home de WordPress, o None si el home
    es de otro dominio (no se toca). Sin esto el panel forzaba www por defecto
    y, con un WordPress sin www, se formaba un bucle de redirección."""
    from urllib.parse import urlparse
    host = (urlparse((home or "").strip()).hostname or "").lower().rstrip(".")
    domain = domain.lower().rstrip(".")
    if host == f"www.{domain}":
        return "www"
    if host == domain:
        return "non-www"
    return None


def _finalize_wordpress(domain_name: str, owner, db, report: ImportReport) -> None:
    """Ajustes de un WordPress recién importado: reglas del .htaccess y dominio
    canónico coherente con su home. No hace nada si la web no es WordPress."""
    from api.models.models_domain import Domain
    d = db.query(Domain).filter(Domain.domain_name == domain_name).first()
    if not d:
        return
    root = d.custom_docroot or d.public_html
    if not _is_wordpress(root):
        return
    if ensure_wp_htaccess(root, owner.username):
        report.ok("wp-htaccess", domain_name, "añadidas las reglas de WordPress al .htaccess "
                  "(sin ellas las páginas interiores daban 404)")
    if getattr(d, "is_subdomain", False) or d.redirect_to:
        return          # subdominio (canónico 'none') o dominio que solo redirige
    from scripts.wp_manager import _wp
    rc, out, _err = _wp(root, owner.username, ["option", "get", "home"], timeout=120)
    wanted = canonical_from_home(out.strip().splitlines()[-1] if rc == 0 and out.strip() else "", domain_name)
    if not wanted or (d.canonical_domain or "www") == wanted:
        return
    prev = d.canonical_domain
    d.canonical_domain = wanted
    db.commit()
    try:
        from api.routes.domains import _regenerate_domain_vhost
        _regenerate_domain_vhost(d, owner)
        report.ok("wp-canonico", domain_name,
                  f"dominio canónico: {'www' if wanted == 'www' else 'sin www'} (según el home de WordPress)")
    except Exception as e:
        d.canonical_domain = prev
        db.commit()
        report.fail("wp-canonico", domain_name, f"no se pudo ajustar el canónico: {e}")


def _reconcile_dkim_txt(domain: str, db, report: ImportReport) -> None:
    """El TXT {selector}._domainkey de la zona debe publicar la clave con la
    que firma ESTE servidor.

    Bug real (visto con globatel.es): el backup de Hestia trae en su zona DNS
    la clave pública ANTIGUA, pero al importar el correo el panel genera una
    clave NUEVA para Rspamd → el TXT importado invalida TODAS las firmas
    (DKIM_INVALID en el receptor). Tras importar, se reescribe el TXT con la
    clave pública derivada del fichero privado real de Rspamd. Idempotente.
    """
    from api.models.models_mail import MailDomain
    from api.models.models_dns import DnsZone, DnsRecord

    md = db.query(MailDomain).filter(MailDomain.domain_name == domain).first()
    if not md or not getattr(md, "dkim_enabled", False):
        return
    selector = getattr(md, "dkim_selector", None) or "mail"
    key_path = f"/etc/rspamd/dkim/{domain}.{selector}.key"
    if not os.path.isfile(key_path):
        return
    import subprocess
    out = subprocess.run(["openssl", "rsa", "-in", key_path, "-pubout"],
                         capture_output=True, text=True)
    pub = "".join(l for l in (out.stdout or "").splitlines()
                  if l and not l.startswith("-"))
    if not pub:
        return
    if getattr(md, "dkim_public_key", None) != pub:
        md.dkim_public_key = pub
        db.commit()

    zone = db.query(DnsZone).filter(DnsZone.domain_name == domain).first()
    if not zone:
        return
    name = f"{selector}._domainkey"
    value = f"v=DKIM1; k=rsa; p={pub}"
    rec = db.query(DnsRecord).filter(DnsRecord.zone_id == zone.id,
                                     DnsRecord.record_type == "TXT",
                                     DnsRecord.name == name).first()
    changed = False
    if rec is None:
        db.add(DnsRecord(zone_id=zone.id, record_type="TXT", name=name,
                         content=value, ttl=14400, priority=0))
        changed = True
    elif pub not in (rec.content or ""):
        rec.content = value
        changed = True
    if changed:
        from api.routes.dns import _sync_zone_to_bind, _bump_serial
        zone.serial = _bump_serial(zone.serial)
        db.commit()
        _sync_zone_to_bind(zone, db)
        report.ok("dkim", domain,
                  "TXT de la zona actualizado a la clave DKIM de este servidor")


def _ensure_mail_dns_only_domain(domain: str, owner, db, report: ImportReport,
                                 server_ipv4: Optional[str] = None) -> None:
    """Registra el dominio como «solo correo/DNS» si no existe ya en Dominios.

    Un dominio importado sin el ámbito web (solo correo y/o DNS) no crea vhost,
    pool PHP ni directorios, pero debe aparecer en la lista de Dominios del
    panel igual que uno creado a mano marcando «solo correo/DNS» — con
    mail_dns_only=True y public_html vacío. Idempotente: si el Domain ya existe
    (importado como web en esta pasada, o previo), no toca nada. Enlaza además
    el MailDomain importado (domain_id) con el Domain creado.
    """
    from api.models.models_domain import Domain

    if db.query(Domain).filter(Domain.domain_name == domain).first():
        return  # ya existe (con web o sin ella): no pisar

    db_domain = Domain(
        user_id=owner.id,
        domain_name=domain,
        public_html="",          # sin web (misma convención que el alta manual)
        ipv4=server_ipv4,
        mail_dns_only=True,
    )
    db.add(db_domain)
    db.commit()
    db.refresh(db_domain)

    # Colgar el dominio de correo (si se importó) de este Domain.
    try:
        from api.models.models_mail import MailDomain
        md = db.query(MailDomain).filter(MailDomain.domain_name == domain).first()
        if md and not md.domain_id:
            md.domain_id = db_domain.id
            db.commit()
    except Exception:
        db.rollback()

    report.ok("domain", domain, "registrado como solo correo\\DNS (sin web)")


def _ensure_default_zone(domain: str, owner, db, report, server_ipv4, server_ipv6):
    """Crea la zona DNS con el template por defecto si el dominio no tiene ya una
    (mismo comportamiento que crear un dominio en el panel). Idempotente.

    Si el dominio es en realidad un SUBDOMINIO de una zona ya gestionada en el
    panel, NO crea zona separada: añade su A/AAAA en la zona padre y marca el
    Domain como subdominio."""
    from api.models.models_dns import DnsZone, DnsRecord
    from scripts.dns_manager import DNSManager, get_panel_nameservers
    from api.routes.dns import (_build_template_records, find_parent_zone,
                                apply_subdomain_dns)
    from api.models.models_domain import Domain as _Domain

    if db.query(DnsZone).filter(DnsZone.domain_name == domain).first():
        return  # ya tiene zona (importada o previa)

    # ¿Subdominio de una zona del panel? → registro en la padre, no zona propia.
    parent = find_parent_zone(db, domain)
    if parent:
        res = apply_subdomain_dns(db, domain, ipv4=server_ipv4, ipv6=server_ipv6)
        if res == "parent":
            d = db.query(_Domain).filter(_Domain.domain_name == domain).first()
            if d:
                _mark_subdomain(db, d, parent.domain_name, owner, server_ipv6, report)
            report.ok("dns", domain, f"subdominio de {parent.domain_name} (A/AAAA en la zona padre)")
            return

    mgr = DNSManager()
    try:
        ns1, ns2 = get_panel_nameservers(db)
    except Exception:
        ns1 = ns2 = None
    try:
        serial = mgr.create_zone(domain, ipv4=server_ipv4, ipv6=server_ipv6, ns1=ns1)
    except PermissionError:
        from scripts.dns_manager import next_serial
        serial = next_serial()
    zone = DnsZone(domain_name=domain, serial=serial,
                   ip_address=server_ipv4, soa_ns=ns1 or None, ttl=14400)
    db.add(zone)
    db.commit()
    db.refresh(zone)
    for r in _build_template_records(domain, server_ipv4, server_ipv6, ns1, ns2,
                                     server_ipv6=server_ipv6):
        db.add(DnsRecord(zone_id=zone.id, **r))
    db.commit()
    _publish_zone(zone, db, domain, report)
    report.ok("dns", domain, "zona por defecto creada")
