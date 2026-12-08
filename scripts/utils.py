"""Utility functions for system management"""

import re
import logging
from typing import Optional

logger = logging.getLogger(__name__)

# ── Política TLS del servidor (centralizada) ────────────────────────────────
# Nivel "moderno" (NCSC-NL 2025): TLS 1.2 SOLO con cifrados AEAD (ECDHE + GCM/
# CHACHA20) — sin CBC, Camellia, ARIA ni CCM_8, que el test marca como
# insufficient/phase-out. TLS 1.3 negocia sus propios cifrados (todos buenos).
# Compatible con cualquier navegador/móvil de los últimos ~8 años.
# Fuente única: usar SSL_PROTOCOLS / SSL_CIPHERS en todos los vhosts (web,
# correo, webmail, panel) para que un cambio de política se propague a la vez.
SSL_PROTOCOLS = "TLSv1.2 TLSv1.3"
SSL_CIPHERS = (
    "ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:"
    "ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:"
    "ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305"
)
# Algoritmos de firma TLS 1.2 (handshake). Dejamos SOLO SHA-256/384/512 — fuera
# SHA-224 (phase-out NCSC) y SHA-1 (insuficiente). Requiere nginx 1.19.4+ /
# OpenSSL 1.1.1+ (la directiva ssl_conf_command). TLS 1.3 ya lo gestiona solo.
SSL_SIGN_ALGS = (
    "ECDSA+SHA256:ECDSA+SHA384:ECDSA+SHA512:"
    "RSA-PSS+SHA256:RSA-PSS+SHA384:RSA-PSS+SHA512:"
    "RSA+SHA256:RSA+SHA384:RSA+SHA512"
)
# Línea nginx lista para inyectar tras los ssl_ciphers (con su \n al final).
SSL_CONF_COMMAND_LINE = f"    ssl_conf_command SignatureAlgorithms {SSL_SIGN_ALGS};\n"


# Nombres que NO puede usar un cliente del panel: son cuentas/grupos del sistema
# o de los servicios que gestionamos. Crear un usuario del panel con uno de estos
# nombres haría que `useradd` fallara (ya existe) o, peor, que el panel creyera
# que la cuenta es suya y tocara su home, cuota o permisos. Equivalente al fix de
# HestiaCP "Added that local usernames can't be used in Hestia" (hestiacp#5134).
RESERVED_USERNAMES = frozenset({
    # Cuentas base de Linux
    "root", "daemon", "bin", "sys", "sync", "games", "man", "lp", "mail", "news",
    "uucp", "proxy", "backup", "list", "irc", "gnats", "nobody", "systemd",
    "syslog", "messagebus", "sshd", "ftp", "adm", "tty", "disk", "shadow",
    "operator", "halt", "shutdown",
    # Servicios que gestiona el panel
    "www-data", "nginx", "apache", "apache2", "httpd", "postfix", "dovecot",
    "vmail", "rspamd", "clamav", "amavis", "opendkim", "postgres", "postgresql",
    "mysql", "mariadb", "redis", "memcached", "bind", "named", "unbound",
    "crowdsec", "fail2ban", "certbot", "letsencrypt", "restic", "ttyd",
    # Propias del panel
    "svqpanel", "panel", "hestiaweb",
})
# Nota: "admin"/"administrator" NO están en la lista a propósito. No son cuentas
# del sistema en Debian y el install.sh permite elegir ese nombre para el admin
# del panel (`SVQ_ADMIN_USER`); bloquearlo dejaría instalaciones existentes con
# un usuario que el panel se niega a recrear o migrar.


def validate_username(username: str) -> bool:
    """Validate Linux username format (solo FORMATO).

    ⚠️ No comprueba nombres reservados a propósito: esta función también valida
    el nombre en operaciones sobre cuentas que YA existen (delete_user,
    change_password, suspend…). Si rechazara los reservados, un admin llamado
    `admin` no podría cambiar su propia contraseña. Para CREAR una cuenta usa
    `validate_new_username()`, que además rechaza los reservados.
    """
    # Usernames must start with letter/underscore, contain only alphanumeric and underscore
    pattern = r'^[a-zA-Z_][a-zA-Z0-9_-]{2,31}$'
    return bool(re.match(pattern, username))


def validate_new_username(username: str) -> bool:
    """Valida un username para CREAR una cuenta nueva: formato + no reservado.

    Se usa solo en creación; para cuentas existentes ver `validate_username()`.
    """
    if not validate_username(username):
        return False
    return username.lower() not in RESERVED_USERNAMES


def validate_domain(domain: str) -> bool:
    """Validate domain name format"""
    pattern = r'^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$'
    return bool(re.match(pattern, domain.lower()))


def validate_ipv6(ipv6: str) -> bool:
    """Validate IPv6 address format"""
    import ipaddress
    try:
        ipaddress.IPv6Address(ipv6)
        return True
    except ValueError:
        return False


def validate_email(email: str) -> bool:
    """Validate email format"""
    pattern = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
    return bool(re.match(pattern, email))


def get_home_directory(username: str) -> str:
    """Get home directory for a user — /home/username"""
    return f"/home/{username}"


def get_web_root(username: str) -> str:
    """Get web root for a user — /home/username/web"""
    return f"/home/{username}/web"


def get_domain_root(username: str, domain: str) -> str:
    """Get domain root directory — /home/username/web/domain.com"""
    return f"/home/{username}/web/{domain}"


def get_public_html(username: str, domain: str) -> str:
    """Get public_html path — /home/username/web/domain.com/public_html"""
    return f"/home/{username}/web/{domain}/public_html"


def get_domain_logs(username: str, domain: str) -> str:
    """Get domain logs directory — /home/username/web/domain.com/logs"""
    return f"/home/{username}/web/{domain}/logs"


def get_domain_private(username: str, domain: str) -> str:
    """Get domain private directory — /home/username/web/domain.com/private"""
    return f"/home/{username}/web/{domain}/private"


def is_safe_ua_pattern(p: str) -> bool:
    """Patrón de user-agent por dominio: va dentro de `if ($http_user_agent ~*
    "<patrón>")` en el vhost. Sin control chars ni ; { } y sin '\\' final (que
    escaparía la comilla de cierre y dejaría inyectar directivas)."""
    if not p or len(p) > 200:
        return False
    # '"' fuera: con '\"' en el patrón, el escape del generador ('"'→'\"')
    # dejaría '\\"', que CIERRA la cadena.
    if any(ord(c) < 32 or ord(c) == 127 for c in p) or any(c in p for c in ';{}"'):
        return False
    trailing = len(p) - len(p.rstrip("\\"))
    return trailing % 2 == 0


# Caracteres admitidos en un docroot: va TAL CUAL en `root ...;` (nginx) y en
# DocumentRoot (Apache) y en el open_basedir del pool. Un ';', '{', espacio o
# salto de línea permitiría inyectar directivas en el vhost.
_DOCROOT_RE = re.compile(r"^/[A-Za-z0-9._@+/-]+$")


def validate_custom_docroot(path: Optional[str], owner: str,
                            must_exist: bool = True) -> Optional[str]:
    """Valida un docroot personalizado y lo devuelve normalizado (o None si vacío).

    Solo se admite DENTRO de /home/{owner}/web/<algo>/ del DUEÑO del dominio, y
    se comprueba también la ruta REAL (un symlink no puede sacarlo de ahí). Sin
    esto un cliente podía apuntar su vhost a la carpeta de otro cliente o a /etc
    y nginx (www-data) le serviría esos ficheros. Lanza ValueError con el motivo.
    """
    import os
    import posixpath
    p = (path or "").strip()
    if not p:
        return None
    if not _DOCROOT_RE.match(p):
        raise ValueError("El docroot solo puede contener letras, números y . _ - @ + /")
    parts = p.split("/")[1:]
    if any(x in ("", ".", "..") for x in parts[:-1]) or parts[-1] in (".", ".."):
        raise ValueError("El docroot no puede contener '..', '.' ni '//'")
    p = p.rstrip("/")
    base = f"{get_web_root(owner)}/"

    def _inside(x: str) -> bool:
        # /home/u/web/<dominio-o-carpeta>/... (no la raíz web/ entera)
        return x.startswith(base) and len(x) > len(base)

    if not _inside(p):
        raise ValueError(f"El docroot debe estar dentro de {base}")
    real = os.path.realpath(p) if os.name == "posix" else posixpath.normpath(p)
    if not _inside(real):
        raise ValueError(f"El docroot apunta (por un enlace) fuera de {base}")
    if must_exist and not os.path.isdir(real):
        raise ValueError(f"La carpeta {p} no existe")
    return p


def get_nginx_config_path(domain: str) -> str:
    """Get nginx config file path"""
    return f"/etc/nginx/sites-available/{domain}"


# ─────────────────────────────────────────────────────────────────────────────
# FastCGI cache (Fase 14)
# ─────────────────────────────────────────────────────────────────────────────
FASTCGI_CACHE_ROOT = "/var/cache/nginx/fastcgi"
FASTCGI_CACHE_GLOBAL_CONF = "/etc/nginx/conf.d/svqpanel-fastcgi-cache-global.conf"
FASTCGI_CACHE_GLOBAL_CONTENT = '''# SVQPanel — directivas de cache de página compartidas (nivel http)
# La cache_key debe declararse UNA sola vez en todo nginx; aquí la centralizamos.
# Las zonas (keys_zone) las define cada dominio en su svqpanel-cache-{domain}.conf.
# fastcgi_cache_key → modo nginx-puro; proxy_cache_key → modo Apache (proxy a :8181).
fastcgi_cache_key "$scheme$request_method$host$request_uri";
proxy_cache_key   "$scheme$request_method$host$request_uri";
'''

# Rate limiting (anti-abuso). Una zona por dominio (igual que la caché), con
# su propio 'rate' (peticiones/seg por IP) y 'burst' (ráfaga tolerada). nginx
# fija el rate en la zona (nivel http) y lo aplica con limit_req en el location.
RATELIMIT_GLOBAL_CONF = "/etc/nginx/conf.d/svqpanel-ratelimit-global.conf"
RATELIMIT_GLOBAL_CONTENT = '''# SVQPanel — rate limiting (nivel http)
# Las zonas (limit_req_zone) las define cada dominio en su propio fichero
# svqpanel-ratelimit-{domain}.conf. Aquí solo el código de respuesta.
limit_req_status 429;
'''


# ── Exención del reto ACME en la redirección al dominio canónico ─────────────
# El 301 de dominio canónico (www ↔ non-www) NO debe aplicarse al reto ACME:
# certbot valida cada identificador en SU propio nombre, y si el reto de la
# variante no canónica se redirige a la canónica el token no existe allí → 404
# y la emisión falla. Tampoco debe aplicarse en el redirect a HTTPS (rompería
# las RENOVACIONES, que se validan por HTTP).
#
# Se resuelve con un `map` global: $canonical_redirect vale "" (cadena vacía)
# cuando la petición es un reto ACME, y $host en cualquier otro caso. Así el
# `if ($canonical_redirect = "dominio.com")` del vhost no entra durante el reto.
# Hace falta un map (y no un `location`) porque en nginx los `if` de la fase
# rewrite se evalúan ANTES que cualquier location.
ACME_EXEMPT_GLOBAL_CONF = "/etc/nginx/conf.d/svqpanel-acme-exempt.conf"
ACME_EXEMPT_GLOBAL_CONTENT = '''# SVQPanel — exime el reto ACME de las redirecciones (nivel http)
# $canonical_redirect = "" durante /.well-known/acme-challenge/, si no = $host.
# Lo usan los vhosts para no redirigir la validación de Let's Encrypt: un 301
# del reto rompe la emisión (404 del token) y la renovación automática.
map $request_uri $canonical_redirect {
    ~^/\\.well-known/acme-challenge/  "";
    default                          $host;
}
'''


def ensure_acme_exempt_global() -> None:
    """Crea el map global $canonical_redirect. Idempotente.

    Debe existir SIEMPRE que un vhost lo referencie: nginx no arranca si usa
    una variable de un map inexistente, así que se escribe también al regenerar
    vhosts (no solo al instalar).
    """
    import os
    if not os.path.isfile(ACME_EXEMPT_GLOBAL_CONF):
        with open(ACME_EXEMPT_GLOBAL_CONF, "w") as f:
            f.write(ACME_EXEMPT_GLOBAL_CONTENT)


# Dominios de tipo «Aplicación»: cabecera Connection hacia el proceso del
# cliente. "upgrade" solo si el navegador pide WebSocket; si no, vacía (así la
# conexión nginx→app se reutiliza). La referencian los vhosts de aplicación,
# así que debe existir antes de escribir el primero (nginx no arranca si usa
# una variable de un map inexistente).
APP_PROXY_GLOBAL_CONF = "/etc/nginx/conf.d/svqpanel-app-proxy.conf"
APP_PROXY_GLOBAL_CONTENT = '''# SVQPanel — proxy a aplicaciones de cliente (nivel http)
map $http_upgrade $svq_app_connection {
    default upgrade;
    ""      "";
}
'''


def ensure_app_proxy_global() -> None:
    """Crea el map global $svq_app_connection. Idempotente."""
    import os
    if not os.path.isfile(APP_PROXY_GLOBAL_CONF):
        with open(APP_PROXY_GLOBAL_CONF, "w") as f:
            f.write(APP_PROXY_GLOBAL_CONTENT)


def get_ratelimit_conf_path(domain: str) -> str:
    """Ruta del fichero conf con la zona de rate limit del dominio."""
    return f"/etc/nginx/conf.d/svqpanel-ratelimit-{domain}.conf"


def _ratelimit_zone_name(domain: str) -> str:
    """Nombre de zona único por dominio (alfanumérico)."""
    return "svqrl_" + domain.replace('.', '_').replace('-', '_')


def ensure_ratelimit_global() -> None:
    """Crea el conf global (limit_req_status). Idempotente."""
    import os
    if not os.path.isfile(RATELIMIT_GLOBAL_CONF):
        with open(RATELIMIT_GLOBAL_CONF, "w") as f:
            f.write(RATELIMIT_GLOBAL_CONTENT)


def write_ratelimit_zone(domain: str, rps: int) -> str:
    """
    Escribe /etc/nginx/conf.d/svqpanel-ratelimit-{domain}.conf con la zona
    limit_req_zone del dominio (rate = rps peticiones/seg por IP).
    """
    ensure_ratelimit_global()
    zone = _ratelimit_zone_name(domain)
    path = get_ratelimit_conf_path(domain)
    content = (
        f"# SVQPanel — rate limit de {domain}\n"
        f"limit_req_zone $binary_remote_addr zone={zone}:10m rate={rps}r/s;\n"
    )
    with open(path, "w") as f:
        f.write(content)
    return path


def remove_ratelimit_zone(domain: str) -> None:
    """Borra el fichero de zona de rate limit de un dominio."""
    import os
    path = get_ratelimit_conf_path(domain)
    if os.path.isfile(path):
        os.remove(path)


def _ratelimit_directive(domain: str, burst: int) -> str:
    """Línea limit_req para inyectar en el location del dominio."""
    zone = _ratelimit_zone_name(domain)
    return f"\n        limit_req zone={zone} burst={burst} nodelay;"


# ── Rate-limit específico de /wp-login.php (anti fuerza bruta WordPress) ──────
# Zona propia, independiente del rate-limit general del sitio, para poder
# aplicar un límite muy estricto solo al login (p.ej. 3 req/min por IP) sin
# afectar al tráfico normal del dominio.
def get_wplogin_conf_path(domain: str) -> str:
    return f"/etc/nginx/conf.d/svqpanel-wplogin-{domain}.conf"


def _wplogin_zone_name(domain: str) -> str:
    return "svqwp_" + domain.replace('.', '_').replace('-', '_')


def write_wplogin_zone(domain: str, per_min: int) -> str:
    """
    Escribe la zona limit_req_zone para /wp-login.php del dominio.
    per_min = peticiones/min por IP (nginx admin r/m). Idempotente.
    """
    ensure_ratelimit_global()  # reutiliza limit_req_status 429
    zone = _wplogin_zone_name(domain)
    path = get_wplogin_conf_path(domain)
    content = (
        f"# SVQPanel — rate limit de wp-login.php de {domain}\n"
        f"limit_req_zone $binary_remote_addr zone={zone}:10m rate={per_min}r/m;\n"
    )
    with open(path, "w") as f:
        f.write(content)
    return path


def remove_wplogin_zone(domain: str) -> None:
    import os
    path = get_wplogin_conf_path(domain)
    if os.path.isfile(path):
        os.remove(path)


def _wplogin_location_block(domain: str, backend_name: str, ssl: bool,
                            proxy_to_apache: bool = False) -> str:
    """
    Rate-limit de wp-login.php: aplica el límite y sirve la petición por el MISMO
    camino que el resto del vhost: fastcgi a PHP-FPM en modo nginx puro, o proxy a
    Apache (:8181) en modo dual (para no saltarse los .htaccess). burst=2 + nodelay
    deja pasar un par de reintentos humanos pero corta el flood.

    Usa `location ~ ^/+wp-login\\.php` (regex) y NO `location = /wp-login.php`
    (match exacto): igual que con xmlrpc, el exacto no normaliza las barras
    iniciales y `//wp-login.php` se lo saltaría sin rate-limit. El regex captura
    cualquier número de barras. Un regex gana al 'location ~ \\.php$' / 'location /'
    por orden de aparición (va antes en el vhost).
    """
    zone = _wplogin_zone_name(domain)
    if proxy_to_apache:
        return (
            f"    location ~ ^/+wp-login\\.php {{\n"
            f"        limit_req zone={zone} burst=2 nodelay;\n"
            f"        proxy_pass http://127.0.0.1:8181;\n"
            f"        proxy_set_header Host $host;\n"
            f"        proxy_set_header X-Real-IP $remote_addr;\n"
            f"        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
            f"        proxy_set_header X-Forwarded-Proto $scheme;\n"
            f"    }}\n"
        )
    https_param = "        fastcgi_param HTTPS on;\n" if ssl else ""
    return (
        f"    location ~ ^/+wp-login\\.php {{\n"
        f"        limit_req zone={zone} burst=2 nodelay;\n"
        f"        try_files $uri =404;\n"
        f"        fastcgi_pass php_{backend_name};\n"
        f"        fastcgi_index index.php;\n"
        f"        fastcgi_param SCRIPT_FILENAME $document_root$fastcgi_script_name;\n"
        f"{https_param}"
        f"        include fastcgi_params;\n"
        f"    }}\n"
    )


def get_fastcgi_cache_conf_path(domain: str) -> str:
    """Ruta del fichero conf en /etc/nginx/conf.d/ con la zona de cache del dominio."""
    return f"/etc/nginx/conf.d/svqpanel-cache-{domain}.conf"


def get_fastcgi_cache_dir(domain: str) -> str:
    """Directorio donde nginx guarda los ficheros cacheados de un dominio."""
    return f"{FASTCGI_CACHE_ROOT}/{domain}"


def fastcgi_cache_zone_name(domain: str) -> str:
    """Nombre de la keys_zone nginx (alfanumérico). Limita a 32 chars."""
    safe = domain.replace('.', '_').replace('-', '_')[:24]
    return f"SVQ_{safe}"


def _domain_proxies_to_apache() -> bool:
    """True si el webserver está en modo Apache (nginx hace de proxy a :8181).
    En ese modo la cache de página debe ser proxy_cache, no fastcgi_cache."""
    try:
        from scripts.webserver_config import get_webserver
        return get_webserver() in ("apache", "apache+nginx")
    except Exception:
        return False


def generate_fastcgi_cache_zone_conf(domain: str) -> str:
    """
    Devuelve el contenido del fichero /etc/nginx/conf.d/svqpanel-cache-{domain}.conf.
    Define la zona de cache (keys_zone) que se referencia desde la vhost.

    En modo Apache usa proxy_cache_path (nginx hace proxy_pass a :8181, y el
    fastcgi_cache NO aplica al proxy). En modo nginx-puro usa fastcgi_cache_path.
    El nombre de zona (keys_zone) es el mismo; solo cambia la directiva _path.
    """
    cache_dir = get_fastcgi_cache_dir(domain)
    zone = fastcgi_cache_zone_name(domain)
    directive = "proxy_cache_path" if _domain_proxies_to_apache() else "fastcgi_cache_path"
    return f"""# SVQPanel — cache de página para {domain}
{directive} {cache_dir}
    levels=1:2
    keys_zone={zone}:10m
    max_size=500m
    inactive=1h
    use_temp_path=off;
"""


def _fastcgi_cache_block(domain: str, ttl_minutes: int, sec_headers: str = "") -> str:
    """
    Devuelve el snippet que se inserta DENTRO del 'location ~ \\.php$' cuando
    la cache está habilitada para este dominio.
    Bypass automático para WordPress/WooCommerce admin/logueados/POST.
    """
    zone = fastcgi_cache_zone_name(domain)
    return f"""
        # ── FastCGI cache (SVQPanel) ─────────────────────────────────────
        fastcgi_cache_bypass $skip_cache;
        fastcgi_no_cache     $skip_cache;
        fastcgi_cache        {zone};
        fastcgi_cache_valid  200 301 302 {ttl_minutes}m;
        fastcgi_cache_valid  404 1m;
        fastcgi_cache_use_stale error timeout invalid_header updating http_500 http_503;
        fastcgi_cache_lock   on;
        add_header X-Cache-Status $upstream_cache_status always;{sec_headers}
"""


def _proxy_cache_block(domain: str, ttl_minutes: int, sec_headers: str = "") -> str:
    """
    Equivalente a _fastcgi_cache_block pero para modo Apache (proxy_pass a :8181):
    el fastcgi_cache NO funciona con proxy_pass, hay que usar proxy_cache. Mismas
    exclusiones ($skip_cache: admin/POST/logueados/carrito WooCommerce) y misma
    zona por dominio. Se inserta DENTRO del 'location /' que hace proxy a Apache.
    """
    zone = fastcgi_cache_zone_name(domain)
    return f"""
        # ── Proxy cache (SVQPanel, modo Apache) ──────────────────────────
        proxy_cache          {zone};
        proxy_cache_bypass   $skip_cache;
        proxy_no_cache       $skip_cache;
        proxy_cache_valid    200 301 302 {ttl_minutes}m;
        proxy_cache_valid    404 1m;
        proxy_cache_use_stale error timeout invalid_header updating http_500 http_503;
        proxy_cache_lock     on;
        add_header X-Cache-Status $upstream_cache_status always;{sec_headers}
"""


_SOLO_NGINX_RE = re.compile(r"[ \t]*# >>> solo-nginx[^\n]*\n.*?[ \t]*# <<< solo-nginx[^\n]*\n?", re.S)
_ROOT_LOCATION_RE = re.compile(r"^\s*location\s+/\s*\{", re.M)


def template_extra_for_mode(extra: Optional[str], proxy_to_apache: bool) -> Optional[str]:
    """Reglas de plantilla según el modo del servidor.

    Lo que va entre `# >>> solo-nginx` y `# <<< solo-nginx` solo aplica en modo
    nginx puro: en Apache+Nginx ese trabajo ya lo hace el .htaccess de la app
    (rewrites, PATH_INFO…) y hacerlo también en el front lo duplicaría o, peor,
    se saltaría Apache. En modo nginx se quitan solo las marcas.
    """
    if not extra:
        return extra
    if proxy_to_apache:
        return _SOLO_NGINX_RE.sub("", extra)
    return re.sub(r"[ \t]*# (?:>>>|<<<) solo-nginx[^\n]*\n?", "", extra)


def template_owns_root_location(extra: Optional[str]) -> bool:
    """¿La plantilla define su propio `location /`? Entonces sustituye al del panel."""
    return bool(extra and _ROOT_LOCATION_RE.search(extra))


def _size_to_mb(value) -> Optional[int]:
    m = re.match(r"^\s*(\d+)\s*([KMG]?)\s*$", str(value or ""), re.I)
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2).upper()
    return n * 1024 if unit == "G" else (max(1, n // 1024) if unit == "K" else n)


def upload_mb_from_php(php_ini_overrides: Optional[str], default: int = 64,
                       php_version: Optional[str] = None) -> int:
    """MB para client_max_body_size a partir del PHP del dominio.

    Antes nginx tenía siempre 64 MB: aunque el dominio subiera
    upload_max_filesize/post_max_size (Nextcloud 16G, Moodle 256M…), nginx cortaba
    con 413 antes de llegar a PHP. Toma el mayor de los dos; nunca baja de `default`.

    php_version: un dominio SIN valor propio hereda el php.ini global de su
    versión, que el admin puede subir (Ajustes → PHP → Límites): nginx no debe
    cortar por debajo de ese global.
    """
    import json as _json
    try:
        vals = _json.loads(php_ini_overrides) if php_ini_overrides else {}
    except (ValueError, TypeError):
        vals = {}
    best = default
    for key in ("upload_max_filesize", "post_max_size"):
        mb = _size_to_mb(vals.get(key))
        if mb is None and php_version:
            try:
                from scripts.php_ini_manager import read_server_ini_value
                mb = _size_to_mb(read_server_ini_value(php_version, key))
            except Exception:
                mb = None
        if mb is not None:
            best = max(best, mb)
    return best


def _skip_cache_block() -> str:
    """Variable $skip_cache compartida por http/https — se evalúa a nivel server."""
    return """
    # ── $skip_cache: bypass de FastCGI cache para admin/POST/logueados ─
    set $skip_cache 0;
    if ($request_method = POST)              { set $skip_cache 1; }
    if ($query_string != "")                 { set $skip_cache 1; }
    if ($request_uri ~* "/wp-admin/|/xmlrpc.php|wp-.*\\.php|/feed/|/sitemap(_index)?\\.xml") { set $skip_cache 1; }
    # WooCommerce: carrito, pago y cuenta nunca desde caché (el primer visitante aún
    # no tiene cookie de sesión). Slugs por defecto en inglés y en español.
    if ($request_uri ~* "/(cart|checkout|my-account|carrito|finalizar-compra|mi-cuenta)/|/wc-api/|/wp-json/wc/") { set $skip_cache 1; }
    if ($http_cookie ~* "comment_author|wordpress_[a-f0-9]+|wp-postpass|wordpress_no_cache|wordpress_logged_in|woocommerce_items_in_cart|woocommerce_cart_hash|wp_woocommerce_session") {
        set $skip_cache 1;
    }
"""


def _generate_redirect_config(
    domain: str,
    redirect_to: str,
    ssl_enabled: bool = False,
    ipv6: Optional[str] = None,
    ipv4: Optional[str] = None,
) -> str:
    """Genera un vhost nginx que redirige permanentemente (301) a redirect_to."""
    from scripts.ssl_paths import cert_paths
    _ssl_fc, _ssl_pk = cert_paths(domain)
    # Sin la IPv6 literal en server_name: nunca coincidía (ver generate_nginx_config).
    server_names = f"{domain} www.{domain}"

    # IPv4: escuchar genérico (listen 80), NO atado a una IP concreta. Atarlo a
    # la IP (listen 185.x.x.x:80) en un servidor de una sola IP hace que ESE
    # vhost capture TODO el tráfico de la IP (un listen con IP es más específico
    # que el genérico) y rompe el enrutado por server_name de los demás dominios.
    # El enrutado lo hace server_name; la IP solo importaría con multi-IP real.
    ipv4_listen_http  = "80"
    ipv4_listen_https = "443"
    # IPv6: escuchar en [::]:80 y enrutar por server_name. NO
    # default_server (ese rol es del vhost de bienvenida; duplicarlo da 404).
    ipv6_listen_http  = "listen [::]:80;"
    ipv6_listen_https = "listen [::]:443 ssl;"

    # Asegurarse de que redirect_to no termina en /
    destination = redirect_to.rstrip("/")

    config = f"""server {{
    listen {ipv4_listen_http};
    {ipv6_listen_http}
    server_name {server_names};

    return 301 {destination}$request_uri;
}}
"""
    if ssl_enabled:
        config += f"""
server {{
    listen {ipv4_listen_https} ssl http2;
    {ipv6_listen_https}
    server_name {server_names};

    ssl_certificate {_ssl_fc};
    ssl_certificate_key {_ssl_pk};
    ssl_protocols {SSL_PROTOCOLS};
    ssl_ciphers {SSL_CIPHERS};
    ssl_prefer_server_ciphers on;
{SSL_CONF_COMMAND_LINE}
    return 301 {destination}$request_uri;
}}
"""
    return config


def _canonical_redirect_block(domain: str, canonical_domain: Optional[str]) -> str:
    """Bloque nginx que fuerza el dominio canónico (www / non-www) con un 301.

    Se inyecta dentro del server{} (que escucha tanto dominio como www.dominio).
    Usa $host para detectar la variante pedida y redirige a la canónica
    preservando esquema y URI. Devuelve "" si canonical_domain es 'none'/None.

    El reto ACME queda EXENTO de la redirección ($acme_challenge, definido en
    _acme_exempt_map): certbot valida cada identificador en su propio nombre, y
    un 301 de dominio.com → www.dominio.com hace que el reto de la variante NO
    canónica aterrice en la canónica, donde ese token no existe → 404 y la
    emisión falla ("Invalid response … acme-challenge/…: 404"). La exención va
    DENTRO del if: en nginx un `if` de la fase rewrite se evalúa antes que
    cualquier `location`, así que un `location ^~ /.well-known/…` no basta.
    """
    if canonical_domain == "www":
        # dominio.com → www.dominio.com (la variante con www es la canónica)
        return (
            f"\n    # ── Dominio canónico: forzar www (excepto el reto ACME) ──\n"
            f"    if ($canonical_redirect = \"{domain}\") {{\n"
            f"        return 301 $scheme://www.{domain}$request_uri;\n"
            f"    }}\n"
        )
    if canonical_domain == "non-www":
        # www.dominio.com → dominio.com (la variante sin www es la canónica)
        return (
            f"\n    # ── Dominio canónico: forzar sin www (excepto el reto ACME) ──\n"
            f"    if ($canonical_redirect = \"www.{domain}\") {{\n"
            f"        return 301 $scheme://{domain}$request_uri;\n"
            f"    }}\n"
        )
    return ""


def _readonly_mode_block(allowed_ips_json: Optional[str]) -> str:
    """
    Genera el bloque nginx limit_except que bloquea POST/PUT/DELETE/PATCH
    excepto desde las IPs indicadas (JSON array de IPs o CIDRs).
    Si allowed_ips_json es None o vacío, bloquea a TODOS.
    """
    import json
    lines = ["    limit_except GET HEAD OPTIONS {"]
    ips = []
    if allowed_ips_json:
        try:
            ips = json.loads(allowed_ips_json)
        except Exception:
            ips = []
    for ip in ips:
        lines.append(f"        allow {ip};")
    lines.append("        deny all;")
    lines.append("    }")
    return "\n".join(lines) + "\n"


def _httpauth_maps(key: str, folders: list) -> str:
    """maps (nivel http) para la contraseña por carpetas: realm y .htpasswd según
    $uri. La más específica primero (/a/b antes que /a: en un map gana la primera
    regex que casa). El reto ACME nunca pide contraseña."""
    import re as _re
    realm = ['    default off;', '    "~^/\\.well-known/acme-challenge/" off;']
    files = ['    default /dev/null;']
    for f in sorted(folders, key=lambda f: -len(f["path"])):
        rx = "~^" + _re.sub(r"([.\\+*?()\[\]{}|^$])", r"\\\1", f["path"].rstrip("/")) + "(?:/|$)"
        realm.append(f'    "{rx}" "Zona restringida";')
        files.append(f'    "{rx}" {f["file"]};')
    return (f"# Contraseña por carpetas (lo genera el panel)\n"
            f"map $uri $svq_auth_{key} {{\n" + "\n".join(realm) + "\n}\n"
            f"map $uri $svq_authf_{key} {{\n" + "\n".join(files) + "\n}\n")


# PHP que NUNCA se ejecuta por URL, aunque exista en disco. Va ANTES de cualquier
# `location ~ \.php$` (el de la app o el de una plantilla): nginx usa el PRIMER
# regex que casa. Hasta 0.284.0 el deny de uploads iba al final del server y no
# se aplicaba nunca en modo solo-nginx (el .php lo cogía antes el bloque FPM).
#  - wp-content/uploads: anti-webshell de WordPress.
#  - vendor/ (a cualquier profundidad, p. ej. el de un plugin): las librerías
#    Composer se cargan con require, nunca por URL; ejecutarlas por URL es el
#    vector clásico (phpunit/.../eval-stdin.php, CVE-2017-9841).
PHP_DENY_BLOCK = (
    "    # PHP que nunca se ejecuta por URL (webshells en uploads, librerias de vendor/).\n"
    "    location ~* /wp-content/uploads/.*\\.php$ { deny all; }\n"
    "    location ~* /vendor/.*\\.php$ { deny all; }\n"
)


def generate_nginx_config(
    domain: str,
    user: str,
    php_version: str,
    ssl_enabled: bool = False,
    ipv6: Optional[str] = None,
    fastcgi_cache_enabled: bool = False,
    fastcgi_cache_ttl_minutes: int = 60,
    php_socket_override: Optional[str] = None,
    template_nginx_extra: Optional[str] = None,
    redirect_to: Optional[str] = None,
    custom_docroot: Optional[str] = None,
    ipv4: Optional[str] = None,
    force_https: bool = False,
    hsts: bool = False,
    rate_limit_enabled: bool = False,
    rate_limit_burst: int = 20,
    docroot_subdir: Optional[str] = None,
    readonly_mode_enabled: bool = False,
    allowed_mutation_ips: Optional[str] = None,
    blocked_user_agents: Optional[list] = None,
    security_headers_enabled: bool = False,
    http3_enabled: bool = False,
    proxy_to_apache: bool = False,
    custom_nginx_config: Optional[str] = None,
    httpauth: Optional[dict] = None,
    canonical_domain: Optional[str] = "www",
    is_subdomain: bool = False,
    xmlrpc_blocked: bool = False,
    wp_login_ratelimit: int = 0,
    upload_max_mb: int = 64,
    aliases: Optional[list] = None,
    access_deny_var: Optional[str] = None,
    httpauth_paths: Optional[list] = None,
    hotlink: Optional[dict] = None,
    app_proxy: Optional[dict] = None,
) -> str:
    """
    Generate Nginx vhost configuration (Hestia-style paths).

    app_proxy: {"port": N, "static_root": "/ruta/abs" | None} → dominio de tipo
    «Aplicación» (scripts/app_manager.py): nginx sirve los estáticos de
    static_root y pasa el resto al proceso del cliente en 127.0.0.1:N. Sustituye
    a PHP-FPM y al proxy a Apache; el resto del vhost (SSL, bots, acceso por
    país, contraseña, alias…) es el mismo.

    aliases: [{"name": "dominio.es", "redirect": True}, …]. Los que sirven la
    misma web (redirect=False) se añaden al server_name; los de redirección
    tienen su propio server{} que hace 301 al dominio principal.

    Si proxy_to_apache=True, el bloque que sirve PHP se reemplaza por un
    proxy_pass a Apache (127.0.0.1:8181), que sirve el sitio respetando los
    .htaccess. Nginx sigue siendo el front (SSL, headers, bots, HTTP/3); solo
    delega la ejecución del PHP+.htaccess a Apache. El resto del vhost (TLS,
    seguridad, ficheros bloqueados) es idéntico al modo nginx puro.
    """

    # Certificado: el propio (subido) si existe, si no el de Let's Encrypt
    from scripts.ssl_paths import cert_paths
    _ssl_fc, _ssl_pk = cert_paths(domain)

    # Si hay redirección activa, generar vhost mínimo de 301
    if redirect_to:
        return _generate_redirect_config(domain, redirect_to, ssl_enabled, ipv6, ipv4)

    # Dominio de tipo «Aplicación»: nada de lo específico de PHP/WordPress aplica
    # (plantilla, caché FastCGI, proxy a Apache, xmlrpc, wp-login, subcarpeta).
    app_port = None
    if app_proxy and app_proxy.get("port"):
        app_port = int(app_proxy["port"])
        if not 1024 <= app_port <= 65535:
            raise ValueError(f"Puerto de aplicación no válido: {app_port}")
        proxy_to_apache = False
        fastcgi_cache_enabled = False
        template_nginx_extra = None
        xmlrpc_blocked = False
        wp_login_ratelimit = 0
        docroot_subdir = None

    # Directiva de rate limit a inyectar en location / (vacío si desactivado)
    rl_directive = _ratelimit_directive(domain, rate_limit_burst) if rate_limit_enabled else ""

    # Docroot: personalizado o el estándar
    public_html = custom_docroot or get_public_html(user, domain)
    if app_port:
        # root = SOLO la carpeta de estáticos de la app. Nunca la carpeta de la
        # app entera: ahí están el binario, el .env y la base de datos. Sin
        # carpeta de estáticos, una ruta que no existe (nginx no sirve nada).
        _static = (app_proxy.get("static_root") or "").strip()
        if _static and not re.fullmatch(r"/[A-Za-z0-9_./-]+", _static):
            raise ValueError("Carpeta de estáticos de la aplicación no válida")
        public_html = _static or "/nonexistent"
    # docroot_subdir (p.ej. 'public' en Laravel): la app sirve desde una
    # subcarpeta del docroot. Lo aporta la plantilla; no toca el custom_docroot.
    if docroot_subdir:
        safe_sub = docroot_subdir.strip("/").replace("..", "")
        if safe_sub:
            public_html = f"{public_html.rstrip('/')}/{safe_sub}"
    logs_dir = get_domain_logs(user, domain)
    # Si el dominio tiene php.ini propio, usa su pool dedicado
    php_socket = php_socket_override or f"/run/php/php{php_version}-fpm.sock"
    backend_name = domain.replace('.', '_').replace('-', '_')

    # Tamaño máx. de subida a nivel nginx. SIN esto nginx aplica su default de 1 MB
    # y corta con 413 cualquier subida mayor (p.ej. un PDF de 1,1 MB en la
    # biblioteca de medios de WordPress → "Respuesta inesperada del servidor",
    # porque el 413 no es JSON). Debe ir alineado con el upload_max_filesize de PHP
    # (o por encima); el tope real lo pone PHP. Se inyecta en cada server{}.
    try:
        _upload_mb = int(upload_max_mb)
    except (TypeError, ValueError):
        _upload_mb = 64
    if _upload_mb < 1:
        _upload_mb = 64
    client_max_body = f"    client_max_body_size {_upload_mb}m;\n"

    skip_block  = _skip_cache_block() if fastcgi_cache_enabled else ""
    cache_block = ""  # built below after _sh is defined
    readonly_block = _readonly_mode_block(allowed_mutation_ips) if readonly_mode_enabled else ""
    # Bloqueo de XML-RPC (WordPress): 444 = cierra la conexión sin responder, así
    # el bot no gasta PHP-FPM ni recibe pista de que el endpoint existe. Coherente
    # con el bloqueo de bad-bots (también 444). Solo si el dominio lo activó.
    # OJO al regex y no `location = /xmlrpc.php`: el match exacto NO normaliza las
    # barras iniciales, así que `//xmlrpc.php` (doble barra) se lo salta y llega a
    # PHP/Apache arrancando WordPress. Los bots lo explotan en masa (visto ~18k
    # hits/min a //xmlrpc.php esquivando el bloqueo). `~ ^/+xmlrpc\.php` captura
    # cualquier número de barras iniciales y con o sin querystring.
    xmlrpc_block = (
        "    location ~ ^/+xmlrpc\\.php { return 444; }\n" if xmlrpc_blocked else ""
    )
    # Rate-limit de wp-login.php (anti fuerza bruta). Necesita su zona en
    # /etc/nginx/conf.d (la escriben los callers con write_wplogin_zone). Aquí
    # solo el location. Hay variante http/https por el fastcgi_param HTTPS.
    wp_login_http = (
        _wplogin_location_block(domain, backend_name, ssl=False, proxy_to_apache=proxy_to_apache)
        if wp_login_ratelimit and wp_login_ratelimit > 0 else ""
    )
    wp_login_ssl = (
        _wplogin_location_block(domain, backend_name, ssl=True, proxy_to_apache=proxy_to_apache)
        if wp_login_ratelimit and wp_login_ratelimit > 0 else ""
    )
    # Bloques combinados de protección WordPress que se insertan en cada server.
    wp_protect_http = xmlrpc_block + wp_login_http
    wp_protect_ssl  = xmlrpc_block + wp_login_ssl

    # Bloque de bloqueo de user-agents.
    #   1) Catálogo GLOBAL (Seguridad → Bloqueo de bots): /etc/nginx/conf.d/
    #      bad-bots.conf define `map $http_user_agent $bad_bot`. Aquí lo
    #      consultamos para que ese catálogo aplique a TODOS los dominios. El
    #      map siempre trae `default 0`, así que es inocuo si no hay bots.
    #   2) Patrones POR DOMINIO (blocked_user_agents): específicos de este sitio.
    bot_lines = ["    if ($bad_bot) { return 444; }"]
    if blocked_user_agents:
        for pattern in blocked_user_agents:
            pattern = pattern.strip()
            # Los que podrían romper la cadena entre comillas (y meter
            # directivas) se ignoran, aunque vengan de la BD.
            if pattern and is_safe_ua_pattern(pattern):
                safe = pattern.replace('"', '\\"').replace("'", "\\'")
                bot_lines.append(f'    if ($http_user_agent ~* "{safe}") {{ return 444; }}')
    # Acceso por país/IP del dominio (scripts/geo_access.py): la variable la
    # define su conf.d; va antes que los bots para que un bloqueado no llegue a nada.
    if access_deny_var:
        bot_lines.insert(0, f"    if ({access_deny_var}) {{ return 403; }}")
    # Hotlinking (scripts/hotlink.py): sus maps van al principio del fichero
    from scripts import hotlink as _hl
    hotlink_maps = _hl.render_maps(domain, hotlink or {}, [a["name"] for a in (aliases or [])])
    if hotlink_maps:
        bot_lines.append(f"    if ({_hl.deny_var(domain)}) {{ return 403; }}   # hotlinking")
    bots_block = "\n" + "\n".join(bot_lines) + "\n"

    # Un SUBDOMINIO (gestion.zococoria.es) NO lleva www. (nadie usa
    # www.gestion.zococoria.es) ni redirección canónica: se sirve tal cual.
    if is_subdomain:
        server_names = domain
    else:
        server_names = f"{domain} www.{domain}"
    # Alias que sirven la misma web: su nombre y su www. en este mismo server{}.
    # La redirección canónica solo mira $host == dominio / www.dominio, así que no
    # los toca. Los alias que redirigen van en un server{} aparte (ver abajo).
    serve_aliases = [a["name"] for a in (aliases or []) if not a.get("redirect", True)]
    redirect_aliases = [a["name"] for a in (aliases or []) if a.get("redirect", True)]
    for _a in serve_aliases:
        server_names += f" {_a} www.{_a}"
    # La IPv6 del dominio NO va en server_name. Se puso para servir la web en
    # http://[ipv6]/, pero nunca coincidía: el navegador manda "Host: [ipv6]"
    # (con corchetes) y nginx lo mandaba al vhost por defecto igualmente. Solo
    # producía "conflicting server name" en nginx -t con IPv6 repetidas entre
    # dominios. El tráfico IPv6 por nombre lo enruta server_name (oct 2026).

    # Redirección al dominio canónico (www / non-www). Vacío si 'none'/None o si
    # es un subdominio (no aplica el concepto www).
    canonical_block = "" if is_subdomain else _canonical_redirect_block(domain, canonical_domain)
    if canonical_block:
        # El vhost va a usar $canonical_redirect: el map global DEBE existir o
        # nginx no arranca ("unknown variable"), tumbando TODOS los dominios.
        try:
            ensure_acme_exempt_global()
        except OSError:
            pass  # sin permisos (tests/dry-run): el install/update lo crea

    # Inyección dentro del server{}: primero la plantilla, luego las directivas
    # personalizadas del dominio (pueden complementar/sobrescribir a la plantilla).
    template_nginx_extra = template_extra_for_mode(template_nginx_extra, proxy_to_apache)
    tpl_owns_root = template_owns_root_location(template_nginx_extra)
    tpl_extra = ("\n" + template_nginx_extra.rstrip()) if template_nginx_extra else ""
    if custom_nginx_config and custom_nginx_config.strip():
        tpl_extra += "\n    # ── Directivas personalizadas del dominio ──\n" + custom_nginx_config.rstrip() + "\n"
    auth_maps = ""
    # Protección con contraseña (auth básica) a nivel de server → protege todo
    # el sitio. .well-known/acme-challenge se exime para no romper Let's Encrypt.
    if httpauth and httpauth.get("file"):
        _realm = (httpauth.get("realm") or "Zona restringida").replace('"', "'")
        tpl_extra += (
            f'\n    # ── Protección con contraseña ──\n'
            f'    auth_basic "{_realm}";\n'
            f'    auth_basic_user_file {httpauth["file"]};\n'
            f'    location ^~ /.well-known/acme-challenge/ {{ auth_basic off; allow all; }}\n')
    elif httpauth_paths:
        # Solo algunas carpetas: auth_basic con VARIABLES (un map por $uri decide si
        # pide contraseña y con qué .htpasswd). Así no hace falta un location por
        # carpeta, que obligaría a duplicar el manejo de PHP de cada plantilla.
        # $uri ya va normalizado: //admin o /%61dmin no se lo saltan.
        _k = backend_name
        tpl_extra += (
            f'\n    # ── Contraseña en carpetas: {", ".join(f["path"] for f in httpauth_paths)} ──\n'
            f'    auth_basic $svq_auth_{_k};\n'
            f'    auth_basic_user_file $svq_authf_{_k};\n')
        auth_maps = _httpauth_maps(_k, httpauth_paths)


    # IPv4: escuchar genérico (listen 80), NO atado a una IP concreta. Atarlo a
    # la IP (listen 185.x.x.x:80) en un servidor de una sola IP hace que ESE
    # vhost capture TODO el tráfico de la IP (un listen con IP es más específico
    # que el genérico) y rompe el enrutado por server_name de los demás dominios.
    # El enrutado lo hace server_name; la IP solo importaría con multi-IP real.
    ipv4_listen_http  = "80"
    ipv4_listen_https = "443"
    # IPv6: escuchar en [::]:80 (todas) y enrutar por server_name. NO default_server: ese rol es del vhost de bienvenida
    # (svqpanel-welcome); duplicarlo aquí roba el tráfico IPv6 y da 404.
    ipv6_listen_http  = "listen [::]:80;"
    ipv6_listen_https = "listen [::]:443 ssl;"

    hsts_header = (
        '    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains; preload" always;'
        if (hsts and ssl_enabled) else ""
    )

    # HTTP/3 (QUIC) — requiere nginx 1.25+ con http_v3_module
    # Añade listen quic en puerto 443 y el header Alt-Svc para anunciar HTTP/3
    http3_listen = ""
    http3_header = ""
    if http3_enabled and ssl_enabled:
        # listen genérico (sin IP), por la misma razón que el resto: atarlo a la
        # IP rompe el enrutado en servidores de una sola IP.
        # OJO: NADA de `reuseport` aquí. `reuseport` solo puede aparecer UNA vez
        # por puerto en TODA la config de nginx; ponerlo en cada vhost hace que el
        # SEGUNDO dominio con HTTP/3 reviente nginx entero con "duplicate listen
        # options for 0.0.0.0:443" (y bloquea cualquier reload → migraciones y
        # cambios de vhost fallan). reuseport no es necesario para que QUIC
        # funcione: solo balancea conexiones UDP entre workers.
        http3_listen = "\n    listen 443 quic;"
        if ipv6:
            http3_listen += "\n    listen [::]:443 quic;"
        http3_header = '\n    add_header Alt-Svc \'h3=":443"; ma=86400\' always;'

    # Headers de seguridad HTTP (sin CSP para no romper contenido de clientes)
    # Permissions-Policy: cámara/micro/ubicación en (self), NO (): con () el
    # navegador se lo deniega a la propia web sin preguntar (lectores QR,
    # videollamadas, mapas "cerca de mí"). (self) sigue pidiendo permiso al
    # visitante y bloquea los iframes de terceros. Ver updates/0166.
    sec_headers_http = ""
    sec_headers_https = ""
    _sh = ""
    if security_headers_enabled:
        _sh = """\
    add_header X-Frame-Options "SAMEORIGIN" always;
    add_header X-Content-Type-Options "nosniff" always;
    add_header Referrer-Policy "strict-origin-when-cross-origin" always;
    add_header Permissions-Policy "accelerometer=(), camera=(self), geolocation=(self), gyroscope=(), magnetometer=(), microphone=(self), payment=(), usb=()" always;
    add_header X-XSS-Protection "1; mode=block" always;"""
        sec_headers_http = "\n" + _sh
        sec_headers_https = "\n" + _sh
    # cache_block: security headers para HTTP; cache_block_ssl: todos (incluye HSTS+Alt-Svc)
    _sh_https = _sh
    if hsts and ssl_enabled:
        _sh_https += '\n    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains; preload" always;'
    if http3_enabled and ssl_enabled:
        _sh_https += '\n    add_header Alt-Svc \'h3=":443"; ma=86400\' always;'
    cache_block     = _fastcgi_cache_block(domain, fastcgi_cache_ttl_minutes, sec_headers=_sh) if fastcgi_cache_enabled else ""
    cache_block_ssl = _fastcgi_cache_block(domain, fastcgi_cache_ttl_minutes, sec_headers=_sh_https) if fastcgi_cache_enabled else ""

    # ── Service discovery .well-known (CalDAV/CardDAV/webfinger/nodeinfo) ──
    # Nextcloud (y otras apps DAV) avisan de "El servidor no está configurado
    # correctamente para resolver /.well-known/caldav" si estos redirects faltan:
    # los clientes de calendario/contactos los usan para autodescubrir la ruta DAV.
    # Son inofensivos en un dominio SIN Nextcloud (esas rutas no se usarían), así
    # que los ponemos siempre y cualquier dominio que instale Nextcloud ya los tiene.
    # Ref: docs.nextcloud.com — "Service discovery".
    wellknown_block = (
        "    # Service discovery (CalDAV/CardDAV) — necesario para Nextcloud/DAV\n"
        "    location = /.well-known/carddav { return 301 /remote.php/dav; }\n"
        "    location = /.well-known/caldav  { return 301 /remote.php/dav; }\n"
        "    location = /.well-known/webfinger { return 301 /index.php/.well-known/webfinger; }\n"
        "    location = /.well-known/nodeinfo  { return 301 /index.php/.well-known/nodeinfo; }\n"
    )

    # ── Bloque que ejecuta la aplicación (location / + PHP) ──
    # Modo nginx puro: try_files + fastcgi_pass a PHP-FPM.
    # Modo apache (proxy_to_apache): proxy_pass a Apache backend (:8181), que
    # sirve el sitio respetando .htaccess. Nginx sigue siendo front (SSL, bots,
    # headers); solo delega la ejecución a Apache.
    # Modo aplicación (app_proxy): estáticos desde disco y el resto al proceso
    # del cliente. `try_files $uri` (sin `$uri/`): una carpeta nunca se lista ni
    # se sirve su index; va a la app. Cabeceras Upgrade para WebSocket.
    if app_port:
        wellknown_block = ""   # los redirects DAV son de PHP/Nextcloud; la app decide
        _proxy = (
            f"        proxy_pass http://127.0.0.1:{app_port};\n"
            "        proxy_http_version 1.1;\n"
            "        proxy_set_header Host $host;\n"
            "        proxy_set_header X-Real-IP $remote_addr;\n"
            "        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
            "        proxy_set_header X-Forwarded-Proto $scheme;\n"
            "        proxy_set_header X-Forwarded-Host $host;\n"
            "        proxy_set_header Upgrade $http_upgrade;\n"
            "        proxy_set_header Connection $svq_app_connection;\n"
            "        proxy_read_timeout 300;\n"
        )
        if public_html != "/nonexistent":
            # Caché de navegador para los estáticos que SÍ están en disco (CSS/JS de
            # Vite, fuentes, imágenes): sin ella cada visita vuelve a pedirlos y
            # Lighthouse marca «tiempos de vida de caché». Igual que en los vhosts
            # PHP (30 días).
            #  · Solo `expires` (emite Cache-Control: max-age), SIN `add_header`: un
            #    add_header dentro del location anularía los heredados del server
            #    (cabeceras de seguridad, X-Robots-Tag de las directivas del dominio).
            #  · Si el fichero no existe la petición salta a @svqapp y allí manda la
            #    config de @svqapp: una imagen que genera la app NO se cachea.
            #  · `(?!.*/\.)`: las rutas con carpeta o fichero oculto (/.git/x.png) no
            #    entran aquí y siguen cayendo en los bloqueos de más abajo.
            #  · Sin pdf: en una aplicación suelen ser documentos generados.
            app_static_cache = (
                "    location ~* ^(?!.*/\\.).+\\.(?:css|js|mjs|jpg|jpeg|png|gif|ico|webp|avif|svg|woff|woff2|ttf|eot|otf|mp4|webm|ogg|mp3)$ {\n"
                "        expires 30d;\n"
                "        access_log off;\n"
                f"{readonly_block}        try_files $uri @svqapp;\n"
                "    }\n"
            )
            app_block_http = (
                app_static_cache +
                f"    location / {{{rl_directive}\n"
                f"{readonly_block}        try_files $uri @svqapp;\n"
                f"    }}\n"
                f"    location @svqapp {{\n{_proxy}    }}\n"
            )
        else:
            app_block_http = (
                f"    location / {{{rl_directive}\n"
                f"{readonly_block}{_proxy}    }}\n"
            )
        app_block_ssl = app_block_http
    elif proxy_to_apache:
        # En modo Apache la cache de página es proxy_cache (fastcgi_cache no aplica
        # al proxy_pass). Mismas exclusiones que en nginx-puro (via $skip_cache).
        pcache_http = _proxy_cache_block(domain, fastcgi_cache_ttl_minutes, sec_headers=_sh) \
            if fastcgi_cache_enabled else ""
        pcache_ssl = _proxy_cache_block(domain, fastcgi_cache_ttl_minutes, sec_headers=_sh_https) \
            if fastcgi_cache_enabled else ""

        def _proxy_loc(pcache: str) -> str:
            return (
                "    location / {\n"
                "        proxy_pass http://127.0.0.1:8181;\n"
                "        proxy_set_header Host $host;\n"
                "        proxy_set_header X-Real-IP $remote_addr;\n"
                "        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
                "        proxy_set_header X-Forwarded-Proto $scheme;\n"
                "        proxy_set_header X-Forwarded-Host $host;\n"
                "        proxy_read_timeout 300;\n"
                f"{pcache}"
                "    }\n"
            )
        app_block_http = _proxy_loc(pcache_http)
        app_block_ssl  = _proxy_loc(pcache_ssl)
        if tpl_owns_root:
            # La plantilla sirve el sitio ella misma (SPA estática, proxy a Node…):
            # su `location /` sustituye al proxy a Apache (si no, duplicate location).
            app_block_http = app_block_ssl = ""
    else:
        # Cache de navegador para estáticos: CSS/JS/imágenes/fuentes con expires
        # largo (acelera la web en visitas repetidas; el navegador no los re-pide).
        static_cache = (
            "    location ~* \\.(?:css|js|jpg|jpeg|png|gif|ico|webp|avif|svg|woff|woff2|ttf|eot|otf|mp4|webm|ogg|mp3|pdf)$ {\n"
            "        expires 30d;\n"
            "        add_header Cache-Control \"public, max-age=2592000\";\n"
            "        access_log off;\n"
            "        try_files $uri =404;\n"
            "    }\n\n"
        )
        # Bloque clásico nginx: estáticos cacheados + location / con try_files + PHP.
        # Si la plantilla trae su propio `location /` (SPA, proxy a Node…), el del
        # panel se omite: dos `location /` en el mismo server = duplicate location.
        root_loc = "" if tpl_owns_root else (
            f"    location / {{{rl_directive}\n"
            f"{readonly_block}        try_files $uri $uri/ /index.php?$query_string;\n"
            f"    }}\n\n"
        )
        app_block_http = (
            static_cache +
            root_loc +
            f"    location ~ \\.php$ {{\n"
            f"        try_files $uri =404;\n"
            f"        fastcgi_pass php_{backend_name};\n"
            f"        fastcgi_index index.php;\n"
            f"        fastcgi_param SCRIPT_FILENAME $document_root$fastcgi_script_name;\n"
            f"        include fastcgi_params;{cache_block}\n"
            f"    }}\n"
        )
        app_block_ssl = (
            static_cache +
            root_loc +
            f"    location ~ \\.php$ {{\n"
            f"        try_files $uri =404;\n"
            f"        fastcgi_pass php_{backend_name};\n"
            f"        fastcgi_index index.php;\n"
            f"        fastcgi_param SCRIPT_FILENAME $document_root$fastcgi_script_name;\n"
            # Decirle a PHP que la petición llega por HTTPS. Sin esto, apps como
            # WordPress detectan $_SERVER['HTTPS'] vacío (nginx terminó el SSL) y
            # redirigen a HTTPS en bucle infinito → ERR_TOO_MANY_REDIRECTS.
            f"        fastcgi_param HTTPS on;\n"
            f"        include fastcgi_params;{cache_block_ssl}\n"
            f"    }}\n"
        )

    # Si force_https: el bloque HTTP solo redirige a HTTPS
    if force_https and ssl_enabled:
        # $server_name al redirigir a https da el primer nombre del bloque (el
        # dominio raíz); para respetar la variante pedida usamos $host. El
        # canonical_block (si aplica) ya redirige a la variante correcta antes.
        #
        # El reto ACME se sirve por HTTP y NO se redirige: Let's Encrypt valida
        # las renovaciones por el puerto 80, y mandarlo a HTTPS antes de tener
        # (o con) el certificado rompe la renovación automática. Va como
        # `location ^~` para ganar a los location de regex, y aquí sí funciona
        # porque el `return` de este server{} no es un `if` de fase rewrite.
        http_block = f"""server {{
    listen {ipv4_listen_http};
    {ipv6_listen_http}
    server_name {server_names};

    # Reto ACME por HTTP (renovaciones): no redirigir a HTTPS ni al canónico.
    location ^~ /.well-known/acme-challenge/ {{
        root {public_html};
        default_type "text/plain";
        try_files $uri =404;
    }}
{canonical_block}    return 301 https://$host$request_uri;
}}
"""
    else:
        http_block = None  # se construye abajo

    server_block = auth_maps + hotlink_maps + f"""upstream php_{backend_name} {{
    server unix:{php_socket};
}}
"""

    if http_block:
        server_block += http_block
    else:
        server_block += f"""server {{
    listen {ipv4_listen_http};
    {ipv6_listen_http}
    server_name {server_names};
    root {public_html};
{client_max_body}{sec_headers_http}
    index index.php index.html index.htm;
{skip_block}
    # Pasamos el upstream al template via variable para que los location blocks
    # de la plantilla puedan usar $phpfpm_backend en lugar del nombre hardcodeado
    set $phpfpm_backend php_{backend_name};
{canonical_block}{PHP_DENY_BLOCK}{tpl_extra}{bots_block}{wp_protect_http}{wellknown_block}{app_block_http}
    location ~ /\\.ht {{
        deny all;
    }}
    # Bloquea el acceso a metadatos de VCS y ficheros de config sensibles: los bots
    # sondean /.git/config, /.env, /.svn/… para robar credenciales o el repo entero.
    # 444 (cierra sin responder, no da pistas). El regex cubre el path en cualquier
    # posición (p.ej. /subdir/.git/config).
    location ~ /\\.(git|svn|hg|env|bzr)(/|$) {{
        return 444;
    }}

    # .well-known SIEMPRE permitido (certbot/ACME, autodiscover) — va antes de
    # los deny de ficheros ocultos para no bloquear la validación de SSL.
    location ~ /\\.well-known {{
        allow all;
    }}

    # Bloquear ficheros sensibles (credenciales, VCS, dumps y backups).
    location ~ /\\.(?:env|git|svn|hg|bzr)(?:/|$) {{
        deny all;
    }}
    location ~* \\.(?:sql|bak|old|orig|save|swp|swo|log|sh)$ {{
        deny all;
    }}
    location ~ ~$ {{
        deny all;
    }}
    location = /composer.json {{ deny all; }}
    location = /composer.lock {{ deny all; }}
    location = /package.json {{ deny all; }}
    location = /.user.ini {{ deny all; }}
    location = /wp-config.php.bak {{ deny all; }}

    error_log {logs_dir}/nginx.error.log;
    access_log {logs_dir}/nginx.access.log;
}}
"""

    if ssl_enabled:
        server_block += f"""
server {{
    listen {ipv4_listen_https} ssl;
    http2 on;
    {ipv6_listen_https}{http3_listen}
    server_name {server_names};
    root {public_html};
{client_max_body}
    ssl_certificate {_ssl_fc};
    ssl_certificate_key {_ssl_pk};
    ssl_protocols {SSL_PROTOCOLS};
    ssl_ciphers {SSL_CIPHERS};
    ssl_prefer_server_ciphers on;
{SSL_CONF_COMMAND_LINE}{hsts_header}{http3_header}{sec_headers_https}

    index index.php index.html index.htm;
{skip_block}    set $phpfpm_backend php_{backend_name};
{canonical_block}{PHP_DENY_BLOCK}{tpl_extra}{bots_block}{wp_protect_ssl}{wellknown_block}{app_block_ssl}
    location ~ /\\.ht {{
        deny all;
    }}
    # Bloquea el acceso a metadatos de VCS y ficheros de config sensibles: los bots
    # sondean /.git/config, /.env, /.svn/… para robar credenciales o el repo entero.
    # 444 (cierra sin responder, no da pistas). El regex cubre el path en cualquier
    # posición (p.ej. /subdir/.git/config).
    location ~ /\\.(git|svn|hg|env|bzr)(/|$) {{
        return 444;
    }}

    # Bloquear acceso a ficheros sensibles que algunos frameworks dejan en la
    # raíz web (credenciales, control de versiones, dumps y backups).
    location ~ /\\.(?:env|git|svn|hg|bzr)(?:/|$) {{
        deny all;
    }}
    location ~* \\.(?:sql|bak|old|orig|save|swp|swo|log|sh)$ {{
        deny all;
    }}
    location ~ ~$ {{
        deny all;
    }}
    location = /composer.json {{ deny all; }}
    location = /composer.lock {{ deny all; }}
    location = /package.json {{ deny all; }}
    location = /.user.ini {{ deny all; }}
    location = /wp-config.php.bak {{ deny all; }}

    error_log {logs_dir}/nginx.error.log;
    access_log {logs_dir}/nginx.access.log;
}}
"""

    # Alias con redirección: 301 al dominio principal conservando la ruta. El
    # reto ACME se sirve aquí mismo (no se redirige): el alias tiene que poder
    # validarse para entrar en el certificado del dominio.
    if redirect_aliases:
        target = domain if (is_subdomain or canonical_domain in ("non-www", "none")) \
            else f"www.{domain}"
        scheme = "https" if ssl_enabled else "http"
        names = " ".join(f"{a} www.{a}" for a in redirect_aliases)
        redirect_body = f"""
    location ^~ /.well-known/acme-challenge/ {{
        root {public_html};
        default_type "text/plain";
        try_files $uri =404;
    }}
    location / {{
        return 301 {scheme}://{target}$request_uri;
    }}

    access_log {logs_dir}/nginx.access.log;
    error_log {logs_dir}/nginx.error.log;
}}
"""
        server_block += f"""
# ── Dominios alias que redirigen a {target} ──
server {{
    listen {ipv4_listen_http};
    {ipv6_listen_http}
    server_name {names};
{redirect_body}"""
        if ssl_enabled:
            server_block += f"""
server {{
    listen {ipv4_listen_https} ssl;
    http2 on;
    {ipv6_listen_https}
    server_name {names};
    ssl_certificate {_ssl_fc};
    ssl_certificate_key {_ssl_pk};
    ssl_protocols {SSL_PROTOCOLS};
    ssl_ciphers {SSL_CIPHERS};
{redirect_body}"""

    return server_block


# ─────────────────────────────────────────────────────────────────────────────
# Helpers de cache (lectura/escritura/purga)
# ─────────────────────────────────────────────────────────────────────────────
def ensure_fastcgi_cache_root() -> None:
    """
    Crea /var/cache/nginx/fastcgi/ con permisos correctos para que nginx
    pueda escribir. Crea también el conf global con fastcgi_cache_key.
    Idempotente.
    """
    import os
    import subprocess
    os.makedirs(FASTCGI_CACHE_ROOT, exist_ok=True)
    try:
        subprocess.run(["chown", "-R", "www-data:www-data", FASTCGI_CACHE_ROOT], check=False)
    except FileNotFoundError:
        pass
    # Conf global con fastcgi_cache_key (nivel http) — se incluye una sola vez
    if not os.path.isfile(FASTCGI_CACHE_GLOBAL_CONF):
        with open(FASTCGI_CACHE_GLOBAL_CONF, "w") as f:
            f.write(FASTCGI_CACHE_GLOBAL_CONTENT)


def write_fastcgi_cache_zone(domain: str) -> str:
    """Escribe /etc/nginx/conf.d/svqpanel-cache-{domain}.conf con la zona. Devuelve la ruta."""
    import os
    ensure_fastcgi_cache_root()
    os.makedirs(get_fastcgi_cache_dir(domain), exist_ok=True)
    try:
        import subprocess
        subprocess.run(["chown", "-R", "www-data:www-data", get_fastcgi_cache_dir(domain)], check=False)
    except FileNotFoundError:
        pass
    path = get_fastcgi_cache_conf_path(domain)
    with open(path, "w") as f:
        f.write(generate_fastcgi_cache_zone_conf(domain))
    return path


def remove_fastcgi_cache_zone(domain: str) -> None:
    """Borra el fichero de zona y el directorio de cache de un dominio."""
    import os
    import shutil
    path = get_fastcgi_cache_conf_path(domain)
    if os.path.isfile(path):
        os.remove(path)
    cache_dir = get_fastcgi_cache_dir(domain)
    if os.path.isdir(cache_dir):
        shutil.rmtree(cache_dir, ignore_errors=True)


def purge_fastcgi_cache(domain: str) -> int:
    """
    Vacía el directorio de cache del dominio (sin borrar el dir). Devuelve
    el número de bytes liberados aproximado.
    """
    import os
    cache_dir = get_fastcgi_cache_dir(domain)
    if not os.path.isdir(cache_dir):
        return 0
    freed = 0
    for root, dirs, files in os.walk(cache_dir):
        for name in files:
            fp = os.path.join(root, name)
            try:
                freed += os.path.getsize(fp)
                os.remove(fp)
            except OSError:
                pass
    return freed


def nginx_configtest() -> tuple:
    """
    Ejecuta `nginx -t`. Devuelve (ok: bool, salida: str).
    No recarga nada; solo valida la sintaxis de TODA la config.
    """
    import subprocess
    import os

    env = os.environ.copy()
    env["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    try:
        proc = subprocess.run(["nginx", "-t"], capture_output=True, env=env)
        out = (proc.stderr or b"").decode(errors="replace")
        return proc.returncode == 0, out
    except Exception as e:
        return False, str(e)


def reload_nginx_or_diagnose(domain_name: str) -> None:
    """
    Recarga nginx tras crear/editar el vhost de `domain_name`. Si el configtest
    falla, distingue si el problema es ESTE vhost o uno AJENO (huérfano de un
    borrado anterior cuyo root/logs ya no existen). Así un vhost roto de otro
    dominio no hace fracasar el alta del nuevo con un mensaje engañoso.

    Lanza RuntimeError con un mensaje específico si no puede recargar.
    """
    ok, out = nginx_configtest()
    if ok:
        if not reload_nginx():
            raise RuntimeError("Nginx no pudo recargar (configtest OK pero reload falló)")
        return

    out = (out or "").strip()
    if domain_name in out:
        raise RuntimeError(f"Nginx configtest falló por el vhost de este dominio: {out}")
    raise RuntimeError(
        "Nginx no puede recargar porque OTRO vhost tiene un error (no es de este "
        "dominio); suele ser un vhost huérfano de un borrado anterior. Ejecuta "
        f"`python -m api.cli clean_orphan_vhosts --yes` para sanearlos. Detalle: {out}")


def reload_nginx() -> bool:
    """
    Valida la config y recarga nginx con un delay de 1s mediante un proceso
    completamente desacoplado (doble fork). Así el request HTTP termina y
    llega al cliente antes de que nginx recargue y corte la conexión.
    """
    import subprocess
    import os

    env = os.environ.copy()
    env["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

    # Validar config de forma síncrona — si hay error de sintaxis, no recargar
    try:
        subprocess.run(["nginx", "-t"], check=True, capture_output=True, env=env)
    except subprocess.CalledProcessError as e:
        logger.error(f"Nginx config test failed: {e.stderr.decode() if e.stderr else e}")
        return False

    # Lanzar reload con 1s de delay como proceso totalmente independiente
    # (doble fork vía shell: el hijo se desacopla del proceso uvicorn)
    try:
        subprocess.Popen(
            "sleep 1 && nginx -s reload",
            shell=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,  # desacopla del grupo de procesos de uvicorn
            env=env,
        )
        logger.info("Nginx reload scheduled (1s delay, detached)")
    except Exception as e:
        logger.error(f"Failed to schedule nginx reload: {e}")
        return False

    return True
