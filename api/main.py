from fastapi import FastAPI, Depends, HTTPException, status, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from sqlalchemy.orm import Session
from datetime import datetime
import os
import sys

# Añadir el directorio parent al path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api.models.database import create_tables, get_db
from config.config import PANEL_NAME, PANEL_VERSION

from api.routes import domain_aliases, domain_resources, domain_access, malware, db_import
from api.routes import svq_migrations
from api.routes import laravel as laravel_routes
from api.routes import applications as application_routes
from api.routes import pg_databases
from api.routes import users, domains, php, ssl, ipv6, auth, settings, dns, system, mail, databases, firewall, fail2ban, security_monitor, ip_lists, file_manager, crowdsec, plans, sftp, crons, server_ips, backups, templates, notifications, dns_cluster, git, git_webhook, monitoring, db_tuner, migrations, migration_sources, terminal, license, api_tokens, mail_queue, process_manager, outbound_mail, antispam, branding

# ── Descripción de la API (se muestra en /docs y /redoc) ──────────────────────
API_DESCRIPTION = f"""
API REST de **{PANEL_NAME}** para automatizar el panel: dominios, bases de datos,
DNS, correo, copias de seguridad, SSL, etc. Todo lo que hace la interfaz web está
disponible aquí.

## Autenticación

Hay dos formas de autenticarte; en ambas se envía un *token* en la cabecera:

```
Authorization: Bearer <token>
```

1. **Login con usuario/contraseña** — `POST /api/auth/login` devuelve un token JWT
   que caduca a las 24 h. Si tienes 2FA, requiere un segundo paso. Útil para la
   propia web del panel.
2. **API token** (recomendado para scripts/integraciones) — crea uno en el panel
   (*Sistema → API Tokens*). Empieza por `svq_`, **no caduca** (salvo que le pongas
   fecha), **salta el 2FA** y puede limitarse a IPs concretas. Revócalo cuando
   quieras desde el panel.

### Ejemplo (API token)

```bash
# Listar tus dominios
curl -H "Authorization: Bearer svq_tu_token_aqui" \\
     https://tu-panel:8083/api/domains

# Crear un dominio
curl -X POST -H "Authorization: Bearer svq_tu_token_aqui" \\
     -H "Content-Type: application/json" \\
     -d '{{"domain_name": "ejemplo.com", "php_version": "8.3"}}' \\
     https://tu-panel:8083/api/domains
```

## Permisos según tu rol

El token **hereda tus permisos**: solo puede hacer lo que tú puedes hacer en el panel.

- **Administrador**: gestiona todo el servidor (usuarios, IPs, firewall, tuning…).
- **Revendedor**: gestiona sus clientes y los dominios/BD de estos.
- **Usuario final**: gestiona únicamente sus propios dominios, BD, correo y archivos.

Si un token intenta una acción para la que su dueño no tiene permiso, la API
responde **403 Forbidden** (igual que en la web).

## Códigos de respuesta habituales

| Código | Significado |
|--------|-------------|
| 200 / 201 | OK / creado |
| 401 | Falta el token o no es válido / caducado |
| 402 | El panel no tiene una licencia válida (operaciones de escritura bloqueadas) |
| 403 | Tu rol no tiene permiso para esa acción (o IP no autorizada del token) |
| 404 | El recurso no existe |
| 422 | Datos de entrada inválidos (mira el detalle del error) |

> Consejo: usa **API tokens** con *allowlist de IPs* para automatizaciones — son
> revocables y no dependen de tu contraseña ni del 2FA.
"""

# Agrupaciones de endpoints (orden y descripción de cada sección en /docs).
TAGS_METADATA = [
    {"name": "Authentication", "description": "Login, logout, cambio de contraseña y 2FA."},
    {"name": "API Tokens", "description": "Crear/listar/revocar tokens de acceso programático."},
    {"name": "Domains", "description": "Alta, baja y configuración de dominios (PHP, SSL, IPv6…)."},
    {"name": "Databases", "description": "Bases de datos MariaDB de clientes y acceso remoto."},
    {"name": "DNS", "description": "Zonas y registros DNS."},
    {"name": "Mail", "description": "Dominios de correo, buzones y alias."},
    {"name": "Backups", "description": "Copias de seguridad (local, SFTP, S3; restic)."},
    {"name": "Users", "description": "Cuentas del panel (admin/revendedor/usuario)."},
    {"name": "SSL", "description": "Certificados Let's Encrypt por dominio."},
    {"name": "PHP", "description": "Versiones de PHP y ajustes por dominio."},
    {"name": "Firewall", "description": "Reglas de firewall (solo admin)."},
    {"name": "System", "description": "Estado del servidor y servicios (solo admin)."},
]

# Subidas multipart a disco real, no a /tmp (tmpfs en Debian 13): un backup de
# varios GB para el importador llenaba la RAM antes de llegar a nuestro código.
from api.utils import upload_tmp as _upload_tmp
_upload_tmp.install()

# Crear app FastAPI
app = FastAPI(
    title=f"{PANEL_NAME} — API",
    description=API_DESCRIPTION,
    version=PANEL_VERSION,
    openapi_tags=TAGS_METADATA,
    contact={"name": "SVQHost", "url": "https://svqhost.red"},
    license_info={"name": "SVQPanel"},
)

# ── Cabeceras de seguridad HTTP en todas las respuestas del panel ──
class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        # Clickjacking: el panel no debe poder embeberse en iframes de terceros
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        # MIME sniffing
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        # No filtrar la URL del panel a sitios externos
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        # Desactivar APIs del navegador que el panel no usa
        response.headers.setdefault(
            "Permissions-Policy", "geolocation=(), microphone=(), camera=(), payment=()"
        )
        # CSP: bloquea embedding y limita orígenes. Permisivo con los CDN que
        # usa la SPA (Bootstrap Icons, fuentes) e inline styles de Vue.
        #
        # Swagger UI (/docs) inyecta un <script> inline de inicialización y usa
        # workers blob:, que la CSP estricta del panel bloquea (página en blanco).
        # Solo en las rutas de documentación servimos una CSP algo más laxa
        # (script inline + worker blob:), SIN debilitar la del resto del panel.
        path = request.url.path
        if path.startswith("/docs") or path.startswith("/redoc"):
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "img-src 'self' data: blob: https://cdn.jsdelivr.net https://fastapi.tiangolo.com; "
                "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
                "font-src 'self' https://cdn.jsdelivr.net https://fonts.gstatic.com; "
                "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
                "worker-src 'self' blob:; "
                "connect-src 'self'; "
                "frame-ancestors 'self'; base-uri 'self'"
            )
        else:
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; "
                "img-src 'self' data: blob:; "
                "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
                "font-src 'self' https://cdn.jsdelivr.net https://fonts.gstatic.com; "
                "script-src 'self' https://cdn.jsdelivr.net; "
                "connect-src 'self'; "
                "frame-ancestors 'self'; "
                "base-uri 'self'; "
                "form-action 'self'"
            )
        return response

app.add_middleware(SecurityHeadersMiddleware)


# ── Enforcement de licencia ──────────────────────────────────────────────────
# En modo 'restrict' (beta y producción), sin licencia válida se bloquean las
# operaciones de escritura (POST/PUT/DELETE) de la API, PERO se permite: login,
# ver datos (GET), activar/consultar licencia y logout. Así el usuario puede
# entrar, ver su panel y activar la licencia, pero no operar hasta activarla.
# Un único punto de control (178 rutas de escritura) en vez de decorar cada una.
_LICENSE_EXEMPT_PREFIXES = (
    "/api/auth",            # login / logout / refresh
    "/api/license",         # activar y consultar licencia
)

class LicenseEnforcementMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        import os
        mode = os.getenv("SVQ_LICENSE_ENFORCEMENT", "restrict").strip().lower()
        if mode == "warn":
            return await call_next(request)

        method = request.method.upper()
        path = request.url.path
        is_write = method in ("POST", "PUT", "PATCH", "DELETE")
        is_api = path.startswith("/api/")
        exempt = any(path.startswith(p) for p in _LICENSE_EXEMPT_PREFIXES)

        if is_api and is_write and not exempt:
            try:
                from scripts import license_client
                st = license_client.status()
                if not st.get("valid"):
                    st = license_client.validate()
                valid = bool(st.get("valid"))
                reason = st.get("reason")
            except Exception:
                valid, reason = True, None   # fail-open ante error propio
            if not valid:
                from starlette.responses import JSONResponse
                return JSONResponse(
                    status_code=402,
                    content={"detail": (
                        "Licencia del panel no válida o caducada. Actívala en "
                        "Ajustes → Licencia o en tu área de cliente de SVQHost."),
                        "license_reason": reason},
                )
        return await call_next(request)

app.add_middleware(LicenseEnforcementMiddleware)

# CORS — el panel se sirve desde su propio dominio (frontend y API en el mismo
# host vía nginx), así que no se necesitan orígenes cruzados. Restringido a los
# definidos en PANEL_CORS_ORIGINS (coma-separados); por defecto, ninguno externo.
_cors_origins = [o.strip() for o in os.getenv("PANEL_CORS_ORIGINS", "").split(",") if o.strip()]
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

# Crear tablas al iniciar
@app.on_event("startup")
async def startup():
    create_tables()
    _run_migrations()
    # Backups programados: hilo de fondo DENTRO del proceso del panel (los imports
    # pesados de backup_scheduler están a nivel de módulo → se cargan una vez, sin
    # la fuga de memoria que tenía la versión antigua que re-importaba en cada
    # tick). Sustituye al timer systemd que arrancaba un proceso Python entero
    # cada minuto (ruido en el log + ~1s CPU x1440/día para 0 jobs casi siempre).
    try:
        from scripts.backup_scheduler import start_scheduler
        start_scheduler()
    except Exception as e:
        print(f"⚠ No se pudo arrancar el backup scheduler: {e}")
    # Muestreo de métricas como hilo interno (sustituye al timer systemd que
    # arrancaba Python cada 5 min con ruido en el log).
    try:
        from scripts.metrics_scheduler import start_metrics_scheduler
        start_metrics_scheduler()
    except Exception as e:
        print(f"⚠ No se pudo arrancar el metrics scheduler: {e}")
    # Consumo de CPU/RAM por dominio (pools PHP-FPM), pasada cada 10s.
    try:
        from scripts.domain_resources import start_domain_resources_sampler
        start_domain_resources_sampler()
    except Exception as e:
        print(f"⚠ No se pudo arrancar el muestreo por dominio: {e}")

    # Ingestor de la cola de ejecuciones de cron (historial de crons).
    try:
        from scripts.cron_run_scheduler import start_cron_run_scheduler
        start_cron_run_scheduler()
    except Exception as e:
        print(f"⚠ No se pudo arrancar el cron-run ingestor: {e}")

    # Auto-update nocturno de WordPress (dominios con wp_auto_update).
    try:
        from scripts.wp_safe_update import start_wp_update_scheduler
        start_wp_update_scheduler()
    except Exception as e:
        print(f"⚠ No se pudo arrancar el scheduler de WP auto-update: {e}")

    # Workers de cola de Laravel: rehacer las unidades systemd desde la BD
    # (servidor migrado/restaurado) y borrar las de dominios que ya no existen.
    try:
        from scripts.laravel_workers import start_reconcile_thread
        start_reconcile_thread()
    except Exception as e:
        print(f"⚠ No se pudo reconciliar los workers de Laravel: {e}")

    # Migraciones zombie: un job en 'running' tras arrancar significa que el
    # proceso que lo ejecutaba murió a media importación (p.ej. OOM → systemd
    # reinició svqpanel). El background task vive DENTRO de este proceso, así que
    # no puede haber un 'running' legítimo recién arrancados → lo marcamos failed
    # para que la UI deje de mostrar "Importando…" eternamente.
    try:
        _recover_zombie_migrations()
    except Exception as e:
        print(f"⚠ No se pudieron recuperar migraciones zombie: {e}")

    # Temporales de migración huérfanos: un OOM/SIGKILL del restore se salta la
    # limpieza del context manager y deja directorios de varios GB colgados (en
    # /tmp, que suele ser un tmpfs pequeño → se llenaba). Barremos los que tengan
    # >1 h (no pisar uno que pudiera estar en curso justo al arrancar).
    try:
        from api.routes.migrations import purge_migration_tmp
        n = purge_migration_tmp(max_age=3600)
        if n:
            print(f"⚠ {n} temporal(es) de migración huérfano(s) eliminado(s)")
    except Exception as e:
        print(f"⚠ No se pudieron limpiar temporales de migración: {e}")

    print(f"✓ {PANEL_NAME} v{PANEL_VERSION} iniciado")
    print(f"✓ Base de datos sincronizada")


def _recover_zombie_migrations():
    """Marca como 'failed' los MigrationJob que quedaron en 'running' de un
    proceso anterior (muerto a mitad de la importación). Se ejecuta al arrancar:
    al no haber ningún task vivo todavía, cualquier 'running' es un zombie."""
    from api.models.database import SessionLocal
    from api.models.models_migration import MigrationJob
    from datetime import datetime
    db = SessionLocal()
    try:
        zombies = db.query(MigrationJob).filter(MigrationJob.status == "running").all()
        if not zombies:
            return
        for job in zombies:
            job.status = "failed"
            job.error = ("La importación se interrumpió: el panel se reinició "
                         "mientras corría (posible falta de memoria). Vuelve a "
                         "intentar la migración.")
            job.finished_at = datetime.utcnow()
        db.commit()
        print(f"⚠ {len(zombies)} migración(es) zombie marcada(s) como fallida(s)")
    finally:
        db.close()


def _run_migrations():
    """Migraciones incrementales para instalaciones existentes"""
    from api.models.database import engine
    from sqlalchemy import text
    migrations = [
        # Fase 5+: columna parent_id para sistema reseller
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS parent_id INTEGER REFERENCES users(id) ON DELETE SET NULL",
        # Fase 6: interfaz de red en settings
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS network_interface VARCHAR(20) DEFAULT 'eth0'",
        # Fase 7: DNS — tablas dns_zones y dns_records (ya las crea create_all, pero por si acaso)
        # El DEFAULT del serial se CALCULA (YYYYMMDD01 de hoy), no es una
        # constante: un literal se congela en la fecha en que se escribió y una
        # zona nueva nacería con un serial del pasado, que el esclavo ignoraría
        # por anti-rollback (ver scripts/dns_manager.next_serial).
        """CREATE TABLE IF NOT EXISTS dns_zones (
            id SERIAL PRIMARY KEY,
            domain_name VARCHAR(255) UNIQUE NOT NULL,
            serial INTEGER DEFAULT (to_char(NOW(), 'YYYYMMDD')::bigint * 100 + 1),
            is_active BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMP DEFAULT NOW(),
            updated_at TIMESTAMP DEFAULT NOW()
        )""",
        """CREATE TABLE IF NOT EXISTS dns_records (
            id SERIAL PRIMARY KEY,
            zone_id INTEGER NOT NULL REFERENCES dns_zones(id) ON DELETE CASCADE,
            record_type VARCHAR(10) NOT NULL,
            name VARCHAR(255) NOT NULL,
            content TEXT NOT NULL,
            ttl INTEGER DEFAULT 14400,
            priority INTEGER DEFAULT 0
        )""",
        # Fase 7b: campos extra en dns_zones
        "ALTER TABLE dns_zones ADD COLUMN IF NOT EXISTS ip_address VARCHAR(45)",
        "ALTER TABLE dns_zones ADD COLUMN IF NOT EXISTS soa_ns VARCHAR(255)",
        # El default antiguo (placeholder .local) se colaba en el SOA; NULL = NS del panel
        "ALTER TABLE dns_zones ALTER COLUMN soa_ns DROP DEFAULT",
        "ALTER TABLE dns_zones ADD COLUMN IF NOT EXISTS ttl INTEGER DEFAULT 14400",
        "ALTER TABLE dns_zones ADD COLUMN IF NOT EXISTS template VARCHAR(50) DEFAULT 'default'",
        "ALTER TABLE dns_zones ADD COLUMN IF NOT EXISTS dnssec_enabled BOOLEAN DEFAULT FALSE",
        "ALTER TABLE dns_zones ADD COLUMN IF NOT EXISTS expires_at DATE",
        # Fase 9b: tablas de correo
        """CREATE TABLE IF NOT EXISTS mail_domains (
            id            SERIAL PRIMARY KEY,
            user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            domain_id     INTEGER REFERENCES domains(id) ON DELETE SET NULL,
            domain_name   VARCHAR(255) UNIQUE NOT NULL,
            is_active     BOOLEAN DEFAULT TRUE,
            dkim_enabled  BOOLEAN DEFAULT FALSE,
            dkim_selector VARCHAR(50) DEFAULT 'mail',
            dkim_public_key TEXT,
            catch_all     VARCHAR(255),
            max_mailboxes INTEGER DEFAULT 0,
            created_at    TIMESTAMP DEFAULT NOW(),
            updated_at    TIMESTAMP DEFAULT NOW()
        )""",
        """CREATE TABLE IF NOT EXISTS mailboxes (
            id             SERIAL PRIMARY KEY,
            mail_domain_id INTEGER NOT NULL REFERENCES mail_domains(id) ON DELETE CASCADE,
            username       VARCHAR(255) NOT NULL,
            password_hash  VARCHAR(255) NOT NULL,
            quota_mb       INTEGER DEFAULT 1024,
            is_active      BOOLEAN DEFAULT TRUE,
            created_at     TIMESTAMP DEFAULT NOW(),
            updated_at     TIMESTAMP DEFAULT NOW(),
            UNIQUE (mail_domain_id, username)
        )""",
        """CREATE TABLE IF NOT EXISTS mail_aliases (
            id             SERIAL PRIMARY KEY,
            mail_domain_id INTEGER NOT NULL REFERENCES mail_domains(id) ON DELETE CASCADE,
            source         VARCHAR(255) NOT NULL,
            destination    VARCHAR(255) NOT NULL,
            is_active      BOOLEAN DEFAULT TRUE,
            created_at     TIMESTAMP DEFAULT NOW(),
            UNIQUE (mail_domain_id, source)
        )""",
        # Fase 9f: campos antispam por dominio
        "ALTER TABLE mail_domains ADD COLUMN IF NOT EXISTS spam_tag_threshold FLOAT DEFAULT 6.0",
        "ALTER TABLE mail_domains ADD COLUMN IF NOT EXISTS spam_reject_threshold FLOAT DEFAULT 15.0",
        "ALTER TABLE mail_domains ADD COLUMN IF NOT EXISTS whitelist_senders TEXT DEFAULT ''",
        "ALTER TABLE mail_domains ADD COLUMN IF NOT EXISTS blacklist_senders TEXT DEFAULT ''",
        # Dominio "solo correo/DNS": sin hosting web (la A apunta a otro servidor)
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS mail_dns_only BOOLEAN DEFAULT FALSE NOT NULL",
        # Email NO único: el login es por username; un dueño puede tener varias
        # cuentas con el mismo email (migrar varios sitios de un cliente).
        "ALTER TABLE users DROP CONSTRAINT IF EXISTS users_email_key",
        # Importación: datos del job que lee el subproceso aislado (run_migration_job)
        "ALTER TABLE migration_jobs ADD COLUMN IF NOT EXISTS tar_path TEXT",
        "ALTER TABLE migration_jobs ADD COLUMN IF NOT EXISTS cleanup_tar INTEGER DEFAULT 0",
        "ALTER TABLE migration_jobs ADD COLUMN IF NOT EXISTS dns_records_json TEXT",
        # Progreso en vivo del import (porcentaje por bytes + fase actual)
        "ALTER TABLE migration_jobs ADD COLUMN IF NOT EXISTS progress INTEGER DEFAULT 0 NOT NULL",
        "ALTER TABLE migration_jobs ADD COLUMN IF NOT EXISTS progress_detail TEXT",
        # Migrador SVQPanel→SVQPanel: credenciales SSH del origen cifradas mientras
        # dura el job (se borran al terminar) + marca «migrada» en la cuenta origen
        "ALTER TABLE migration_jobs ADD COLUMN IF NOT EXISTS ssh_cfg_enc TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS migrated_to VARCHAR(255)",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS migrated_at TIMESTAMP",
        # Suspensión administrativa (cascada de usuario + granular)
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_suspended BOOLEAN DEFAULT FALSE",
        "ALTER TABLE mail_domains ADD COLUMN IF NOT EXISTS is_suspended BOOLEAN DEFAULT FALSE",
        "ALTER TABLE mailboxes ADD COLUMN IF NOT EXISTS is_suspended BOOLEAN DEFAULT FALSE",
        "ALTER TABLE client_databases ADD COLUMN IF NOT EXISTS is_suspended BOOLEAN DEFAULT FALSE",
        # Peso en disco cacheado (du es caro): la lista de dominios lee de aquí en
        # vez de hacer du en vivo por cada dominio. Lo refresca el cron 2/día o el botón.
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS disk_public_html_bytes BIGINT",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS disk_logs_bytes BIGINT",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS disk_total_bytes BIGINT",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS disk_calculated_at TIMESTAMP",
        # Índices de correo para consultas frecuentes
        "CREATE INDEX IF NOT EXISTS ix_mail_domains_user_id ON mail_domains(user_id)",
        "CREATE INDEX IF NOT EXISTS ix_mailboxes_mail_domain_id ON mailboxes(mail_domain_id)",
        "CREATE INDEX IF NOT EXISTS ix_mail_aliases_mail_domain_id ON mail_aliases(mail_domain_id)",
        # Fase 10: MariaDB — bases de datos de clientes
        """CREATE TABLE IF NOT EXISTS client_databases (
            id               SERIAL PRIMARY KEY,
            user_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            domain_id        INTEGER REFERENCES domains(id) ON DELETE SET NULL,
            db_name          VARCHAR(64)  UNIQUE NOT NULL,
            db_name_suffix   VARCHAR(48)  NOT NULL,
            db_user          VARCHAR(64)  UNIQUE NOT NULL,
            db_user_suffix   VARCHAR(48)  NOT NULL,
            db_password_hash VARCHAR(255) NOT NULL,
            db_charset       VARCHAR(20)  DEFAULT 'utf8mb4',
            db_collation     VARCHAR(50)  DEFAULT 'utf8mb4_unicode_ci',
            quota_mb         INTEGER      DEFAULT 1024,
            size_mb          INTEGER      DEFAULT 0,
            is_active        BOOLEAN      DEFAULT TRUE,
            created_at       TIMESTAMP    DEFAULT NOW(),
            updated_at       TIMESTAMP    DEFAULT NOW()
        )""",
        "CREATE INDEX IF NOT EXISTS ix_client_databases_user_id   ON client_databases(user_id)",
        "CREATE INDEX IF NOT EXISTS ix_client_databases_domain_id  ON client_databases(domain_id)",
        # Límite de BDs por usuario
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS databases_limit INTEGER DEFAULT 5",
        # Fase 10b: contraseña cifrada con Fernet para phpMyAdmin autologin
        "ALTER TABLE client_databases ADD COLUMN IF NOT EXISTS db_password_enc VARCHAR(500)",
        # ─────────────────────────────────────────────────────────────────
        # Fase 12: Seguridad (firewall nftables, fail2ban, listas IP, auditoría)
        # ─────────────────────────────────────────────────────────────────
        """CREATE TABLE IF NOT EXISTS firewall_rules (
            id           SERIAL PRIMARY KEY,
            action       VARCHAR(10)  NOT NULL,
            protocol     VARCHAR(10)  NOT NULL DEFAULT 'tcp',
            port_range   VARCHAR(50),
            source_ip    VARCHAR(64),
            description  VARCHAR(255),
            is_whitelist BOOLEAN      NOT NULL DEFAULT FALSE,
            priority     INTEGER      NOT NULL DEFAULT 100,
            is_active    BOOLEAN      NOT NULL DEFAULT TRUE,
            created_by   INTEGER      REFERENCES users(id) ON DELETE SET NULL,
            created_at   TIMESTAMP    NOT NULL DEFAULT NOW(),
            updated_at   TIMESTAMP    DEFAULT NOW()
        )""",
        "CREATE INDEX IF NOT EXISTS ix_firewall_rules_priority ON firewall_rules(priority)",
        """CREATE TABLE IF NOT EXISTS banned_ips (
            id          SERIAL PRIMARY KEY,
            ip          VARCHAR(45)  NOT NULL,
            banned_by   VARCHAR(20)  NOT NULL,
            jail_name   VARCHAR(64),
            reason      VARCHAR(255),
            banned_at   TIMESTAMP    NOT NULL DEFAULT NOW(),
            expires_at  TIMESTAMP,
            unbanned_at TIMESTAMP
        )""",
        "CREATE INDEX IF NOT EXISTS ix_banned_ips_ip       ON banned_ips(ip)",
        "CREATE INDEX IF NOT EXISTS ix_banned_ips_active   ON banned_ips(unbanned_at) WHERE unbanned_at IS NULL",
        """CREATE TABLE IF NOT EXISTS ip_lists (
            id                      SERIAL PRIMARY KEY,
            name                    VARCHAR(64)  UNIQUE NOT NULL,
            description             VARCHAR(255),
            url                     VARCHAR(2048) NOT NULL,
            action                  VARCHAR(10)  NOT NULL DEFAULT 'block',
            address_family          VARCHAR(10)  NOT NULL DEFAULT 'both',
            refresh_interval_hours  INTEGER      NOT NULL DEFAULT 24,
            max_entries             INTEGER      NOT NULL DEFAULT 500000,
            enabled                 BOOLEAN      NOT NULL DEFAULT TRUE,
            last_fetched_at         TIMESTAMP,
            last_success_at         TIMESTAMP,
            last_error              TEXT,
            sha256_last             VARCHAR(64),
            entry_count_v4          INTEGER      DEFAULT 0,
            entry_count_v6          INTEGER      DEFAULT 0,
            created_by              INTEGER      REFERENCES users(id) ON DELETE SET NULL,
            created_at              TIMESTAMP    NOT NULL DEFAULT NOW(),
            updated_at              TIMESTAMP    DEFAULT NOW()
        )""",
        """CREATE TABLE IF NOT EXISTS security_audit_log (
            id          SERIAL PRIMARY KEY,
            user_id     INTEGER  REFERENCES users(id) ON DELETE SET NULL,
            user_label  VARCHAR(64),
            category    VARCHAR(20)  NOT NULL,
            action      VARCHAR(40)  NOT NULL,
            target      VARCHAR(255),
            before      TEXT,
            after       TEXT,
            ip_origin   VARCHAR(45),
            success     BOOLEAN      NOT NULL DEFAULT TRUE,
            error       TEXT,
            created_at  TIMESTAMP    NOT NULL DEFAULT NOW()
        )""",
        # Fase 11: límites de upload en settings
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS max_upload_mb INTEGER DEFAULT 100",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS max_text_file_mb INTEGER DEFAULT 2",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS max_extract_mb INTEGER DEFAULT 500",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS pwd_min_length INTEGER DEFAULT 12",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS pwd_require_upper BOOLEAN DEFAULT TRUE",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS pwd_require_lower BOOLEAN DEFAULT TRUE",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS pwd_require_digit BOOLEAN DEFAULT TRUE",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS pwd_require_symbol BOOLEAN DEFAULT FALSE",
        "CREATE INDEX IF NOT EXISTS ix_security_audit_user_id            ON security_audit_log(user_id)",
        "CREATE INDEX IF NOT EXISTS ix_security_audit_category           ON security_audit_log(category)",
        "CREATE INDEX IF NOT EXISTS ix_security_audit_created_at         ON security_audit_log(created_at)",
        "CREATE INDEX IF NOT EXISTS ix_security_audit_category_created   ON security_audit_log(category, created_at DESC)",
        # ─────────────────────────────────────────────────────────────────
        # Fase 13: Planes (plantillas de límites) — snapshot a usuarios
        # ─────────────────────────────────────────────────────────────────
        """CREATE TABLE IF NOT EXISTS plans (
            id                      SERIAL PRIMARY KEY,
            name                    VARCHAR(64)  NOT NULL,
            description             VARCHAR(255),
            owner_id                INTEGER      REFERENCES users(id) ON DELETE CASCADE,
            disk_quota_mb           INTEGER      NOT NULL DEFAULT 1024,
            traffic_quota_mb_month  INTEGER      NOT NULL DEFAULT 10240,
            domains_limit           INTEGER      NOT NULL DEFAULT 5,
            databases_limit         INTEGER      NOT NULL DEFAULT 5,
            mailboxes_limit         INTEGER      NOT NULL DEFAULT 10,
            dns_zones_limit         INTEGER      NOT NULL DEFAULT 10,
            is_default              BOOLEAN      NOT NULL DEFAULT FALSE,
            created_at              TIMESTAMP    NOT NULL DEFAULT NOW(),
            updated_at              TIMESTAMP    DEFAULT NOW(),
            CONSTRAINT uq_plans_owner_name UNIQUE (owner_id, name)
        )""",
        "CREATE INDEX IF NOT EXISTS ix_plans_owner_id ON plans(owner_id)",
        # Solo 1 plan default por owner (índice parcial donde is_default=TRUE)
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_plans_default_per_owner ON plans(COALESCE(owner_id, 0)) WHERE is_default = TRUE",
        # Campos en users que el plan rellena al asignarlo (snapshot)
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS plan_id INTEGER REFERENCES plans(id) ON DELETE SET NULL",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS plan_name VARCHAR(64)",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS disk_quota_mb INTEGER DEFAULT 1024",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS traffic_quota_mb_month INTEGER DEFAULT 10240",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS mailboxes_limit INTEGER DEFAULT 10",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS dns_zones_limit INTEGER DEFAULT 10",
        # Aplicaciones (dominios con proceso propio): límites por plan/usuario e
        # interruptor global. apps_limit 0 = el plan no las incluye.
        "ALTER TABLE plans ADD COLUMN IF NOT EXISTS apps_limit INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE plans ADD COLUMN IF NOT EXISTS app_memory_mb INTEGER NOT NULL DEFAULT 512",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS apps_limit INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS app_memory_mb INTEGER DEFAULT 512",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS apps_enabled BOOLEAN DEFAULT FALSE",
        # Stats que el cron va actualizando (Fase 13.2)
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS disk_used_mb INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS traffic_used_mb_month INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS stats_updated_at TIMESTAMP",
        # Desglose del disco (web/correo/bd) para el resumen del listado.
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS disk_web_mb INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS disk_mail_mb INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS disk_db_mb INTEGER DEFAULT 0",
        # ─────────────────────────────────────────────────────────────────
        # Fase 14: FastCGI cache por dominio (nginx)
        # ─────────────────────────────────────────────────────────────────
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS fastcgi_cache_enabled BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS fastcgi_cache_ttl_minutes INTEGER NOT NULL DEFAULT 60",
        # ─────────────────────────────────────────────────────────────────
        # Fase 14.2: SFTP por usuario (chroot, password, SSH keys)
        # ─────────────────────────────────────────────────────────────────
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS sftp_enabled BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS sftp_password_set_at TIMESTAMP",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS ssh_keys_count INTEGER NOT NULL DEFAULT 0",
        # ─────────────────────────────────────────────────────────────────
        # Fase 14.3: php.ini por dominio (pool FPM dedicado)
        # ─────────────────────────────────────────────────────────────────
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS php_ini_overrides TEXT",
        # ─────────────────────────────────────────────────────────────────
        # Fase 14.4: cuentas SFTP adicionales (subcuentas con jaula bind-mount)
        # ─────────────────────────────────────────────────────────────────
        """CREATE TABLE IF NOT EXISTS sftp_accounts (
            id              SERIAL PRIMARY KEY,
            owner_id        INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            username        VARCHAR(64)  UNIQUE NOT NULL,
            label           VARCHAR(32)  NOT NULL,
            target_path     VARCHAR(512) NOT NULL,
            jail_path       VARCHAR(512) NOT NULL,
            mount_name      VARCHAR(64)  NOT NULL,
            password_set_at TIMESTAMP,
            ssh_keys_count  INTEGER      NOT NULL DEFAULT 0,
            created_at      TIMESTAMP    NOT NULL DEFAULT NOW()
        )""",
        "CREATE INDEX IF NOT EXISTS ix_sftp_accounts_owner_id ON sftp_accounts(owner_id)",
        # Subcuenta SFTP de solo lectura (internal-sftp -R)
        "ALTER TABLE sftp_accounts ADD COLUMN IF NOT EXISTS read_only BOOLEAN NOT NULL DEFAULT FALSE",
        # ─────────────────────────────────────────────────────────────────
        # SSL del propio panel (hostname + certificado)
        # ─────────────────────────────────────────────────────────────────
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS panel_hostname VARCHAR(255)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS ssl_panel_enabled BOOLEAN DEFAULT FALSE",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS ssl_panel_expires TIMESTAMP",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS force_https BOOLEAN DEFAULT FALSE",
        # 2FA
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_secret VARCHAR(256)",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_enabled BOOLEAN DEFAULT FALSE",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_enabled_at TIMESTAMP",
        # Asegurar longitud correcta si la columna ya existía con 64 chars
        "ALTER TABLE users ALTER COLUMN totp_secret TYPE VARCHAR(256)",
        # Suspensión individual de dominio
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS is_suspended BOOLEAN DEFAULT FALSE",
        # Subdominios: tipo + zona padre
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS is_subdomain BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS parent_domain VARCHAR(255)",
        # Subcarpeta docroot de la plantilla (Laravel/Symfony 'public') — debe
        # persistir para no perderla al regenerar el vhost (404).
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS docroot_subdir VARCHAR(64)",
        # Cron jobs de clientes
        """CREATE TABLE IF NOT EXISTS cron_jobs (
            id         SERIAL PRIMARY KEY,
            user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            domain_id  INTEGER REFERENCES domains(id) ON DELETE SET NULL,
            minute     VARCHAR(20) NOT NULL DEFAULT '*',
            hour       VARCHAR(20) NOT NULL DEFAULT '*',
            day        VARCHAR(20) NOT NULL DEFAULT '*',
            month      VARCHAR(20) NOT NULL DEFAULT '*',
            weekday    VARCHAR(20) NOT NULL DEFAULT '*',
            command    TEXT NOT NULL,
            comment    VARCHAR(255),
            is_active  BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMP NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMP DEFAULT NOW(),
            last_run   TIMESTAMP
        )""",
        "CREATE INDEX IF NOT EXISTS ix_cron_jobs_user_id ON cron_jobs(user_id)",
        "CREATE INDEX IF NOT EXISTS ix_cron_jobs_domain_id ON cron_jobs(domain_id)",
        # Historial de ejecuciones de cron (estado/duración/salida)
        """CREATE TABLE IF NOT EXISTS cron_runs (
            id          SERIAL PRIMARY KEY,
            cron_id     INTEGER NOT NULL REFERENCES cron_jobs(id) ON DELETE CASCADE,
            started_at  TIMESTAMP NOT NULL DEFAULT NOW(),
            finished_at TIMESTAMP,
            duration_ms INTEGER,
            exit_code   INTEGER,
            output      TEXT,
            trigger     VARCHAR(10) NOT NULL DEFAULT 'auto'
        )""",
        "CREATE INDEX IF NOT EXISTS ix_cron_runs_cron_id ON cron_runs(cron_id)",
        # ─────────────────────────────────────────────────────────────────
        # IPs del servidor (gestión de red)
        # ─────────────────────────────────────────────────────────────────
        """CREATE TABLE IF NOT EXISTS server_ips (
            id            SERIAL PRIMARY KEY,
            address       VARCHAR(45)  UNIQUE NOT NULL,
            netmask       VARCHAR(48),
            interface     VARCHAR(20)  NOT NULL DEFAULT 'eth0',
            ip_type       VARCHAR(20)  NOT NULL DEFAULT 'shared',
            is_ipv6       BOOLEAN      NOT NULL DEFAULT FALSE,
            nat_ip        VARCHAR(45),
            owner_user_id INTEGER      REFERENCES users(id) ON DELETE SET NULL,
            is_active     BOOLEAN      NOT NULL DEFAULT TRUE,
            note          VARCHAR(255),
            created_at    TIMESTAMP    NOT NULL DEFAULT NOW(),
            updated_at    TIMESTAMP    DEFAULT NOW()
        )""",
        "CREATE INDEX IF NOT EXISTS ix_server_ips_ip_type ON server_ips(ip_type)",
        # Timezone en settings
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS timezone VARCHAR(64) DEFAULT 'UTC'",
        # ─────────────────────────────────────────────────────────────────
        # Fase 15: Sistema de backups (jobs + historial de ejecuciones)
        # ─────────────────────────────────────────────────────────────────
        """CREATE TABLE IF NOT EXISTS backup_jobs (
            id                SERIAL PRIMARY KEY,
            user_id           INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            domain_id         INTEGER REFERENCES domains(id) ON DELETE SET NULL,
            name              VARCHAR(100) NOT NULL,
            description       VARCHAR(255),
            include_files     BOOLEAN NOT NULL DEFAULT TRUE,
            include_databases BOOLEAN NOT NULL DEFAULT TRUE,
            include_mail      BOOLEAN NOT NULL DEFAULT FALSE,
            backup_type       VARCHAR(20)  NOT NULL DEFAULT 'incremental',
            destination_type  VARCHAR(10)  NOT NULL DEFAULT 'local',
            local_path        VARCHAR(512) NOT NULL DEFAULT '/backups',
            sftp_host         VARCHAR(255),
            sftp_port         INTEGER DEFAULT 22,
            sftp_user         VARCHAR(64),
            sftp_password     VARCHAR(500),
            sftp_path         VARCHAR(512),
            sftp_key_path     VARCHAR(512),
            retention_copies  INTEGER NOT NULL DEFAULT 7,
            is_active         BOOLEAN NOT NULL DEFAULT TRUE,
            created_at        TIMESTAMP NOT NULL DEFAULT NOW(),
            updated_at        TIMESTAMP DEFAULT NOW(),
            last_run          TIMESTAMP
        )""",
        "CREATE INDEX IF NOT EXISTS ix_backup_jobs_user_id   ON backup_jobs(user_id)",
        "CREATE INDEX IF NOT EXISTS ix_backup_jobs_domain_id ON backup_jobs(domain_id)",
        """CREATE TABLE IF NOT EXISTS backup_records (
            id                SERIAL PRIMARY KEY,
            job_id            INTEGER NOT NULL REFERENCES backup_jobs(id) ON DELETE CASCADE,
            user_id           INTEGER REFERENCES users(id) ON DELETE SET NULL,
            status            VARCHAR(20) NOT NULL DEFAULT 'pending',
            is_incremental    BOOLEAN NOT NULL DEFAULT FALSE,
            backup_path       VARCHAR(1024),
            size_bytes        BIGINT DEFAULT 0,
            files_transferred INTEGER DEFAULT 0,
            files_total       INTEGER DEFAULT 0,
            db_count          INTEGER DEFAULT 0,
            log_output        TEXT,
            error_message     TEXT,
            started_at        TIMESTAMP NOT NULL DEFAULT NOW(),
            finished_at       TIMESTAMP
        )""",
        "CREATE INDEX IF NOT EXISTS ix_backup_records_job_id  ON backup_records(job_id)",
        "CREATE INDEX IF NOT EXISTS ix_backup_records_user_id ON backup_records(user_id)",
        # Fase 15.1: restauración — distinguir copia de restauración
        "ALTER TABLE backup_records ADD COLUMN IF NOT EXISTS kind VARCHAR(20) NOT NULL DEFAULT 'backup'",
        # IPv6 dedicada del panel
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS panel_ipv6 VARCHAR(50)",
        # Fase 15.3: programación automática de backups
        # Retención escalonada (abuelo/padre/hijo); 0 = ese nivel no se conserva
        "ALTER TABLE backup_jobs ADD COLUMN IF NOT EXISTS retention_weekly  INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE backup_jobs ADD COLUMN IF NOT EXISTS retention_monthly INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE backup_jobs ADD COLUMN IF NOT EXISTS schedule_enabled BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE backup_jobs ADD COLUMN IF NOT EXISTS schedule_minute  VARCHAR(20) NOT NULL DEFAULT '0'",
        "ALTER TABLE backup_jobs ADD COLUMN IF NOT EXISTS schedule_hour    VARCHAR(20) NOT NULL DEFAULT '2'",
        "ALTER TABLE backup_jobs ADD COLUMN IF NOT EXISTS schedule_day     VARCHAR(20) NOT NULL DEFAULT '*'",
        "ALTER TABLE backup_jobs ADD COLUMN IF NOT EXISTS schedule_weekday VARCHAR(20) NOT NULL DEFAULT '*'",
        # Paralelismo de las copias: cuántos dominios a la vez. NULL/0 = automático
        # según CPU, RAM y carga (scripts/worker_pool.py). Es ajuste del SERVIDOR
        # (Ajustes → Archivos), no de cada job: no tiene sentido por cliente.
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS backup_max_workers INTEGER",
        # Destino S3 / compatible (AWS S3, Backblaze B2, Wasabi, MinIO…)
        "ALTER TABLE backup_jobs ADD COLUMN IF NOT EXISTS s3_endpoint   VARCHAR(255)",
        "ALTER TABLE backup_jobs ADD COLUMN IF NOT EXISTS s3_region     VARCHAR(64)",
        "ALTER TABLE backup_jobs ADD COLUMN IF NOT EXISTS s3_bucket     VARCHAR(255)",
        "ALTER TABLE backup_jobs ADD COLUMN IF NOT EXISTS s3_prefix     VARCHAR(512)",
        "ALTER TABLE backup_jobs ADD COLUMN IF NOT EXISTS s3_access_key VARCHAR(255)",
        "ALTER TABLE backup_jobs ADD COLUMN IF NOT EXISTS s3_secret_key VARCHAR(500)",
        # Motor restic: contraseña de cifrado del repositorio (cifrada con Fernet)
        "ALTER TABLE backup_jobs ADD COLUMN IF NOT EXISTS restic_password VARCHAR(500)",
        # Licencia del panel (estado cacheado para la UI; lo escribe el chequeo periódico)
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS license_valid      BOOLEAN DEFAULT FALSE",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS license_plan       VARCHAR(32)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS license_expires    TIMESTAMP",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS license_checked_at TIMESTAMP",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS license_reason     VARCHAR(48)",
        # Retención (nº de copias) del backup del propio panel
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS panel_backup_retention INTEGER DEFAULT 15",
        # Acceso remoto a MySQL: IPs autorizadas por base de datos
        """CREATE TABLE IF NOT EXISTS db_remote_hosts (
            id          SERIAL PRIMARY KEY,
            database_id INTEGER NOT NULL REFERENCES client_databases(id) ON DELETE CASCADE,
            ip          VARCHAR(45) NOT NULL,
            created_at  TIMESTAMP NOT NULL DEFAULT NOW(),
            UNIQUE (database_id, ip)
        )""",
        # ─────────────────────────────────────────────────────────────────
        # Fase 15.2: Plantillas web (nginx + PHP-FPM presets)
        # ─────────────────────────────────────────────────────────────────
        """CREATE TABLE IF NOT EXISTS web_templates (
            id                    SERIAL PRIMARY KEY,
            name                  VARCHAR(64)  UNIQUE NOT NULL,
            slug                  VARCHAR(64)  UNIQUE NOT NULL,
            description           VARCHAR(255),
            category              VARCHAR(32)  NOT NULL DEFAULT 'cms',
            nginx_extra           TEXT,
            php_ini_overrides     TEXT,
            fastcgi_cache_default BOOLEAN NOT NULL DEFAULT FALSE,
            is_builtin            BOOLEAN NOT NULL DEFAULT FALSE,
            is_active             BOOLEAN NOT NULL DEFAULT TRUE,
            created_at            TIMESTAMP NOT NULL DEFAULT NOW(),
            updated_at            TIMESTAMP DEFAULT NOW()
        )""",
        "CREATE INDEX IF NOT EXISTS ix_web_templates_slug ON web_templates(slug)",
        # Campos en domains para registrar la plantilla aplicada
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS applied_template_id INTEGER REFERENCES web_templates(id) ON DELETE SET NULL",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS applied_template_name VARCHAR(64)",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS template_nginx_extra TEXT",
        # Directivas personalizadas por dominio (nginx/apache extra del cliente)
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS custom_nginx_config TEXT",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS custom_apache_config TEXT",
        # Protección con contraseña (auth básica HTTP)
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS httpauth_enabled BOOLEAN DEFAULT FALSE",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS httpauth_user VARCHAR(64)",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS httpauth_pass_hash VARCHAR(255)",
        # Redirección 301 y docroot personalizado (Fase 16)
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS redirect_to VARCHAR(512)",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS custom_docroot VARCHAR(512)",
        # SSL avanzado (force_https, HSTS)
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS force_https BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS hsts_enabled BOOLEAN NOT NULL DEFAULT FALSE",
        # Dominio canónico (www / non-www / none). Default 'www' por costumbre del cliente.
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS canonical_domain VARCHAR(8) NOT NULL DEFAULT 'www'",
        # Rate limiting anti-abuso (Fase 19)
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS rate_limit_enabled BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS rate_limit_rps INTEGER NOT NULL DEFAULT 10",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS rate_limit_burst INTEGER NOT NULL DEFAULT 20",
        # Hardening PHP relajado por dominio (Fase 20)
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS php_hardening_relaxed BOOLEAN NOT NULL DEFAULT FALSE",
        # Modo solo-lectura HTTP por dominio
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS readonly_mode_enabled BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS allowed_mutation_ips TEXT",
        # Headers HTTP de seguridad por dominio
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS security_headers_enabled BOOLEAN NOT NULL DEFAULT FALSE",
        # HTTP/3 por dominio
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS http3_enabled BOOLEAN NOT NULL DEFAULT FALSE",
        # Bloqueo de XML-RPC de WordPress por dominio (off por defecto)
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS xmlrpc_blocked BOOLEAN NOT NULL DEFAULT FALSE",
        # Rate-limit de wp-login.php por dominio (0 = off, >0 = peticiones/min por IP)
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS wp_login_ratelimit INTEGER NOT NULL DEFAULT 0",
        # Cache del análisis de ataque WP (lo refresca un cron cada ~3h)
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS wp_xmlrpc_hits INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS wp_wplogin_hits INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS wp_attack_checked_at TIMESTAMP",
        # ─────────────────────────────────────────────────────────────────
        # Fase 18: Notificaciones (avisos de cuota disco/tráfico al usuario)
        # ─────────────────────────────────────────────────────────────────
        """CREATE TABLE IF NOT EXISTS notifications (
            id          SERIAL PRIMARY KEY,
            user_id     INTEGER      NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            level       VARCHAR(16)  NOT NULL DEFAULT 'info',
            title       VARCHAR(128) NOT NULL,
            message     TEXT         NOT NULL,
            dedup_key   VARCHAR(64),
            is_read     BOOLEAN      NOT NULL DEFAULT FALSE,
            created_at  TIMESTAMP    NOT NULL DEFAULT NOW(),
            read_at     TIMESTAMP
        )""",
        "CREATE INDEX IF NOT EXISTS ix_notifications_user_id   ON notifications(user_id)",
        "CREATE INDEX IF NOT EXISTS ix_notifications_is_read   ON notifications(is_read)",
        "CREATE INDEX IF NOT EXISTS ix_notifications_dedup     ON notifications(user_id, dedup_key, is_read)",
        # Autoinstalador: subcarpeta docroot por plantilla (ej. 'public' Laravel)
        "ALTER TABLE web_templates ADD COLUMN IF NOT EXISTS docroot_subdir VARCHAR(64)",
        # ─────────────────────────────────────────────────────────────────
        # Fase 21: Cluster DNS (master/slave). Sin nodos => panel sirve DNS.
        # ─────────────────────────────────────────────────────────────────
        """CREATE TABLE IF NOT EXISTS dns_nodes (
            id              SERIAL PRIMARY KEY,
            role            VARCHAR(10)  NOT NULL,
            hostname        VARCHAR(255) NOT NULL,
            ip              VARCHAR(45)  NOT NULL,
            ssh_user        VARCHAR(64)  DEFAULT 'root',
            ssh_port        INTEGER      DEFAULT 22,
            ssh_key_path    VARCHAR(255),
            status          VARCHAR(16)  NOT NULL DEFAULT 'pending',
            tsig_configured BOOLEAN      NOT NULL DEFAULT FALSE,
            last_sync_at    TIMESTAMP,
            last_error      TEXT,
            created_at      TIMESTAMP    NOT NULL DEFAULT NOW(),
            updated_at      TIMESTAMP    DEFAULT NOW()
        )""",
        "CREATE INDEX IF NOT EXISTS ix_dns_nodes_role ON dns_nodes(role)",
        # Clave TSIG compartida del cluster (se guarda en settings, singleton)
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS dns_tsig_name VARCHAR(64)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS dns_tsig_secret VARCHAR(128)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS dns_tsig_algo VARCHAR(32) DEFAULT 'hmac-sha256'",
        # Namespace por panel en los nodos DNS compartidos (varios paneles, mismos ns1/ns2)
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS dns_panel_id VARCHAR(32)",
        # Salud del cluster DNS (la escribe el timer dns-cluster-health)
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS dns_cluster_health_json TEXT",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS dns_cluster_health_at TIMESTAMP",
        # Fase A: nameservers propios del panel
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS dns_ns1 VARCHAR(255)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS dns_ns2 VARCHAR(255)",
        # Auto-respuesta en HTML (multipart/alternative vía Sieve :mime)
        "ALTER TABLE mailboxes ADD COLUMN IF NOT EXISTS autoreply_is_html BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE mailboxes ADD COLUMN IF NOT EXISTS autoreply_body_text TEXT",
        "ALTER TABLE mailboxes ADD COLUMN IF NOT EXISTS autoreply_days INTEGER NOT NULL DEFAULT 1",
        # Vigencia programada de la auto-respuesta (Sieve currentdate)
        "ALTER TABLE mailboxes ADD COLUMN IF NOT EXISTS autoreply_start_date DATE",
        "ALTER TABLE mailboxes ADD COLUMN IF NOT EXISTS autoreply_end_date DATE",
        # Peso en disco del correo cacheado (du es caro: la lista lee de aquí,
        # lo refresca el scheduler cada 12h o el botón de refrescar)
        "ALTER TABLE mail_domains ADD COLUMN IF NOT EXISTS mail_disk_bytes BIGINT",
        "ALTER TABLE mail_domains ADD COLUMN IF NOT EXISTS mail_disk_calculated_at TIMESTAMP",
        # Rate-limit de envío de correo (Rspamd) por buzón y por dominio
        "ALTER TABLE mailboxes ADD COLUMN IF NOT EXISTS send_limit_hour INTEGER NOT NULL DEFAULT 200",
        "ALTER TABLE mail_domains ADD COLUMN IF NOT EXISTS send_limit_hour INTEGER NOT NULL DEFAULT 1000",
        # Preferencia de IP de salida SMTP por dominio (ipv4 / ipv6)
        "ALTER TABLE mail_domains ADD COLUMN IF NOT EXISTS mail_out_ip_pref VARCHAR(8) NOT NULL DEFAULT 'ipv4'",
        # SMTP relay (smarthost) global + override por dominio
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS relay_enabled BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS relay_host VARCHAR(255)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS relay_port INTEGER DEFAULT 587",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS relay_username VARCHAR(255)",
        "ALTER TABLE mail_domains ADD COLUMN IF NOT EXISTS relay_enabled BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE mail_domains ADD COLUMN IF NOT EXISTS relay_host VARCHAR(255)",
        "ALTER TABLE mail_domains ADD COLUMN IF NOT EXISTS relay_port INTEGER DEFAULT 587",
        "ALTER TABLE mail_domains ADD COLUMN IF NOT EXISTS relay_username VARCHAR(255)",
        # TLS por dominio de correo (SNI)
        "ALTER TABLE mail_domains ADD COLUMN IF NOT EXISTS mail_tls_enabled BOOLEAN NOT NULL DEFAULT FALSE",
        # Antivirus ClamAV por dominio de correo
        "ALTER TABLE mail_domains ADD COLUMN IF NOT EXISTS antivirus_enabled BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE mail_domains ADD COLUMN IF NOT EXISTS greylist_enabled BOOLEAN NOT NULL DEFAULT TRUE",
        # Greylisting global del correo (servidor completo). DEFAULT FALSE: apagado
        # de serie desde el update 0146 (no entregaba lo que difería; ver su cabecera).
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS greylisting_enabled BOOLEAN NOT NULL DEFAULT FALSE",
        # Mover spam (X-Spam: Yes) a la carpeta Junk (global + por dominio)
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS spam_to_junk_enabled BOOLEAN NOT NULL DEFAULT TRUE",
        "ALTER TABLE mail_domains ADD COLUMN IF NOT EXISTS spam_to_junk_enabled BOOLEAN NOT NULL DEFAULT TRUE",
        # Enrutado del correo del dominio: local (se entrega aquí) / remote (MX fuera)
        "ALTER TABLE mail_domains ADD COLUMN IF NOT EXISTS mail_routing VARCHAR(8) NOT NULL DEFAULT 'local'",
        # Ajustes antispam del admin (pesos de símbolos + umbrales + reglas)
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS rspamd_overrides TEXT",
        # Umbrales por dominio: NULL = hereda el global del admin. Los que tienen
        # exactamente el default viejo (6/15) nunca se personalizaron → a NULL,
        # para que el ajuste global del admin aplique salvo personalización real.
        "ALTER TABLE mail_domains ALTER COLUMN spam_tag_threshold DROP DEFAULT",
        "ALTER TABLE mail_domains ALTER COLUMN spam_reject_threshold DROP DEFAULT",
        "UPDATE mail_domains SET spam_tag_threshold = NULL WHERE spam_tag_threshold = 6.0",
        "UPDATE mail_domains SET spam_reject_threshold = NULL WHERE spam_reject_threshold = 15.0",
        # ─────────────────────────────────────────────────────────────────
        # Fase 21b: Despliegue Git por dominio (clone + webhook + releases)
        # ─────────────────────────────────────────────────────────────────
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS git_enabled BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS git_repo_url VARCHAR(512)",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS git_branch VARCHAR(255) DEFAULT 'main'",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS git_provider VARCHAR(20) DEFAULT 'github'",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS git_webhook_token VARCHAR(64)",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS git_build_commands TEXT",
        # Carpetas persistentes entre despliegues Git (storage/, subidas, SQLite…)
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS git_shared_paths TEXT",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS git_deploy_key_pub TEXT",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS git_keep_releases INTEGER NOT NULL DEFAULT 5",
        "CREATE INDEX IF NOT EXISTS ix_domains_git_webhook_token ON domains(git_webhook_token)",
        """CREATE TABLE IF NOT EXISTS git_deployments (
            id          SERIAL PRIMARY KEY,
            domain_id   INTEGER NOT NULL REFERENCES domains(id) ON DELETE CASCADE,
            commit_sha  VARCHAR(64),
            commit_msg  VARCHAR(500),
            branch      VARCHAR(255),
            ref         VARCHAR(255),
            release_dir VARCHAR(512),
            status      VARCHAR(20) NOT NULL DEFAULT 'running',
            trigger     VARCHAR(20) NOT NULL DEFAULT 'manual',
            build_log   TEXT,
            created_at  TIMESTAMP NOT NULL DEFAULT NOW()
        )""",
        "CREATE INDEX IF NOT EXISTS ix_git_deployments_domain_id ON git_deployments(domain_id)",
        "CREATE INDEX IF NOT EXISTS ix_git_deployments_created_at ON git_deployments(created_at)",
        # ─────────────────────────────────────────────────────────────────
        # Usuarios adicionales de BD (múltiples usuarios por base de datos)
        # ─────────────────────────────────────────────────────────────────
        """CREATE TABLE IF NOT EXISTS database_users (
            id               SERIAL PRIMARY KEY,
            database_id      INTEGER NOT NULL REFERENCES client_databases(id) ON DELETE CASCADE,
            username         VARCHAR(64)  NOT NULL,
            username_suffix  VARCHAR(48)  NOT NULL,
            permissions      TEXT NOT NULL DEFAULT '["SELECT","INSERT","UPDATE","DELETE"]',
            db_password_hash VARCHAR(255) NOT NULL,
            db_password_enc  VARCHAR(500),
            is_active        BOOLEAN NOT NULL DEFAULT TRUE,
            created_at       TIMESTAMP NOT NULL DEFAULT NOW(),
            updated_at       TIMESTAMP DEFAULT NOW()
        )""",
        "CREATE INDEX IF NOT EXISTS ix_database_users_database_id ON database_users(database_id)",
        # ─────────────────────────────────────────────────────────────────
        # Fase 21 — Tuning de recursos del pool PHP-FPM por dominio
        # ─────────────────────────────────────────────────────────────────
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS fpm_pool_overrides TEXT",
        # ─────────────────────────────────────────────────────────────────
        # API tokens (acceso programático). El token hereda el rol del dueño;
        # solo se guarda el hash. Caducidad y allowlist de IPs opcionales.
        # ─────────────────────────────────────────────────────────────────
        """CREATE TABLE IF NOT EXISTS api_tokens (
            id           SERIAL PRIMARY KEY,
            user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            name         VARCHAR(64)  NOT NULL,
            token_hash   VARCHAR(255) NOT NULL UNIQUE,
            prefix       VARCHAR(16)  NOT NULL,
            allowed_ips  TEXT,
            expires_at   TIMESTAMP,
            last_used_at TIMESTAMP,
            is_revoked   BOOLEAN NOT NULL DEFAULT FALSE,
            created_at   TIMESTAMP NOT NULL DEFAULT NOW()
        )""",
        "CREATE INDEX IF NOT EXISTS ix_api_tokens_user_id ON api_tokens(user_id)",
        "CREATE INDEX IF NOT EXISTS ix_api_tokens_token_hash ON api_tokens(token_hash)",
        # Redis dedicado por dominio (caché de objetos, socket unix en private/)
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS redis_enabled BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS redis_maxmemory_mb INTEGER NOT NULL DEFAULT 64",
        # Staging de WordPress: el subdominio de staging apunta a su dominio live
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS staging_of_domain_id INTEGER REFERENCES domains(id) ON DELETE SET NULL",
        "CREATE INDEX IF NOT EXISTS ix_domains_staging_of_domain_id ON domains(staging_of_domain_id)",
        # Actualizaciones automáticas seguras de WordPress (checkpoint + rollback)
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS wp_auto_update BOOLEAN NOT NULL DEFAULT FALSE",
        # Workers de cola de Laravel (JSON; scripts/laravel_workers.py)
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS laravel_queue TEXT",
        # Dominios de tipo «Aplicación» (JSON; scripts/app_manager.py)
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS app_config TEXT",
        # Acceso por país/IP por dominio (scripts/geo_access.py). NULL = sin reglas
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS access_rules TEXT",
        # Contraseña en carpetas concretas (JSON [{path,user,hash}])
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS httpauth_paths TEXT",
        # Protección contra hotlinking (JSON, scripts/hotlink.py)
        "ALTER TABLE domains ADD COLUMN IF NOT EXISTS hotlink_protection TEXT",
        # Marca blanca (branding): NULL/False en todo = marca SVQPanel por defecto
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS brand_name VARCHAR(64)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS brand_accent_color VARCHAR(9)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS brand_logo TEXT",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS brand_logo_mime VARCHAR(64)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS brand_favicon TEXT",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS brand_favicon_mime VARCHAR(64)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS brand_support_url VARCHAR(255)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS brand_support_email VARCHAR(255)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS brand_hide_powered_by BOOLEAN NOT NULL DEFAULT FALSE",
        # Escaneo de malware (nace apagado; capa ClamAV opcional)
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS malware_scan_enabled BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS malware_scan_clamav BOOLEAN NOT NULL DEFAULT FALSE",
        # Progreso del escaneo de malware (barra en la ficha del dominio)
        "ALTER TABLE malware_scan_runs ADD COLUMN IF NOT EXISTS progress INTEGER DEFAULT 0",
        "ALTER TABLE malware_scan_runs ADD COLUMN IF NOT EXISTS phase VARCHAR(160)",
    ]
    # "ADD COLUMN IF NOT EXISTS" pide un bloqueo EXCLUSIVO de la tabla aunque la
    # columna ya exista: con 170+ sentencias, cada arranque bloqueaba las tablas
    # una a una, y si otra sesión tenía una transacción abierta (un escaneo de
    # malware leyendo `domains`), el panel se quedaba en "Waiting for application
    # startup" indefinidamente (caso real, oct 2026, al actualizar). Ahora: se
    # saltan las columnas que ya existen (sin bloqueo) y el resto espera como
    # mucho 5 s por el bloqueo; si no lo consigue, se intenta en el próximo arranque.
    import re as _re
    _add_col = _re.compile(r"^\s*ALTER\s+TABLE\s+(\w+)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+(\w+)", _re.I)
    with engine.connect() as conn:
        existing = set()
        try:
            existing = {(t, c) for t, c in conn.execute(text(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema()"))}
            conn.commit()
        except Exception as e:
            conn.rollback()
            print(f"⚠ No pude leer las columnas existentes: {e}")
        for sql in migrations:
            m = _add_col.match(sql)
            if m and (m.group(1).lower(), m.group(2).lower()) in existing:
                continue        # ya existe: no hace falta bloquear la tabla
            try:
                conn.execute(text("SET LOCAL lock_timeout = '5s'"))
                conn.execute(text(sql))
                conn.commit()
            except Exception as e:
                conn.rollback()     # si no, las siguientes fallan por "transaction aborted"
                print(f"⚠ Migration skipped: {e}")

    # Sembrar plantillas builtin si la tabla está vacía
    _seed_builtin_templates(engine)

def _seed_builtin_templates(engine):
    """Inserta las plantillas builtin si no existen aún."""
    from scripts.template_manager import BUILTIN_TEMPLATES
    from api.models.database import SessionLocal
    db = SessionLocal()
    try:
        from api.models.models_template import WebTemplate
        for tpl in BUILTIN_TEMPLATES:
            exists = db.query(WebTemplate).filter(WebTemplate.slug == tpl["slug"]).first()
            if not exists:
                obj = WebTemplate(
                    name=tpl["name"],
                    slug=tpl["slug"],
                    description=tpl.get("description"),
                    category=tpl.get("category", "cms"),
                    nginx_extra=tpl.get("nginx_extra"),
                    php_ini_overrides=tpl.get("php_ini_overrides"),
                    fastcgi_cache_default=tpl.get("fastcgi_cache_default", False),
                    docroot_subdir=tpl.get("docroot_subdir"),
                    is_builtin=True,
                    is_active=True,
                )
                db.add(obj)
            elif exists.is_builtin:
                # Refrescar plantillas builtin ya sembradas (correcciones de
                # nginx_extra, docroot_subdir, etc.). No tocamos las del usuario.
                exists.name = tpl["name"]
                exists.description = tpl.get("description")
                exists.category = tpl.get("category", "cms")
                exists.nginx_extra = tpl.get("nginx_extra")
                exists.php_ini_overrides = tpl.get("php_ini_overrides")
                exists.fastcgi_cache_default = tpl.get("fastcgi_cache_default", False)
                exists.docroot_subdir = tpl.get("docroot_subdir")
        db.commit()
        print(f"✓ Plantillas web: {len(BUILTIN_TEMPLATES)} builtin registradas")
    except Exception as e:
        db.rollback()
        print(f"⚠ Error sembrando plantillas: {e}")
    finally:
        db.close()


# Health check
@app.get("/", tags=["Health"])
async def root():
    return {
        "status": "ok",
        "panel": PANEL_NAME,
        "version": PANEL_VERSION,
        "timestamp": datetime.utcnow().isoformat()
    }

@app.get("/api/health", tags=["Health"])
async def health_check(db: Session = Depends(get_db)):
    """Health check con verificación de BD"""
    try:
        from sqlalchemy import text
        # Verificar conexión a BD
        db.execute(text("SELECT 1"))
        return {
            "status": "ok",
            "database": "connected",
            "timestamp": datetime.utcnow().isoformat()
        }
    except Exception as e:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "error", "message": str(e)}
        )

app.include_router(auth.router, prefix="/api", tags=["Authentication"])
app.include_router(users.router, prefix="/api", tags=["Users"])
app.include_router(domains.router, prefix="/api", tags=["Domains"])
app.include_router(php.router, prefix="/api", tags=["PHP"])
app.include_router(ssl.router, prefix="/api", tags=["SSL"])
app.include_router(ipv6.router, prefix="/api", tags=["IPv6"])
app.include_router(domain_aliases.router, prefix="/api", tags=["Domain aliases"])
app.include_router(laravel_routes.router, prefix="/api", tags=["Laravel"])
app.include_router(application_routes.router, prefix="/api", tags=["Applications"])
app.include_router(pg_databases.router, prefix="/api", tags=["PostgreSQL de clientes"])
app.include_router(domain_resources.router, prefix="/api", tags=["Domain resources"])
app.include_router(domain_access.router, prefix="/api", tags=["Domain access"])
app.include_router(malware.router, prefix="/api", tags=["Malware"])
app.include_router(settings.router, prefix="/api", tags=["Settings"])
app.include_router(license.router, prefix="/api", tags=["License"])
app.include_router(dns.router, prefix="/api", tags=["DNS"])
app.include_router(dns_cluster.router, prefix="/api", tags=["DNS Cluster"])
app.include_router(system.router, prefix="/api", tags=["System"])
app.include_router(mail.router,      prefix="/api", tags=["Mail"])
app.include_router(databases.router, prefix="/api", tags=["Databases"])
app.include_router(db_import.router, prefix="/api", tags=["Databases"])
app.include_router(firewall.router,         prefix="/api", tags=["Firewall"])
app.include_router(fail2ban.router,         prefix="/api", tags=["Fail2ban"])
app.include_router(security_monitor.router, prefix="/api", tags=["Security Monitor"])
app.include_router(ip_lists.router,         prefix="/api", tags=["IP Lists"])
app.include_router(crowdsec.router,         prefix="/api", tags=["CrowdSec"])
app.include_router(plans.router,            prefix="/api", tags=["Plans"])
app.include_router(sftp.router,             prefix="/api", tags=["SFTP"])
app.include_router(crons.router,            prefix="/api", tags=["Crons"])
app.include_router(server_ips.router,       prefix="/api", tags=["Server IPs"])
app.include_router(backups.router,          prefix="/api", tags=["Backups"])
app.include_router(terminal.router,         prefix="/api", tags=["Terminal web"])
app.include_router(templates.router,        prefix="/api", tags=["Templates"])
app.include_router(file_manager.router,     prefix="/api", tags=["File Manager"])
app.include_router(notifications.router,     prefix="/api", tags=["Notifications"])
app.include_router(git.router,               prefix="/api", tags=["Git Deploy"])
app.include_router(monitoring.router,        prefix="/api", tags=["Monitoring"])
app.include_router(db_tuner.router,          prefix="/api", tags=["DB Tuner"])
app.include_router(migrations.router,        prefix="/api", tags=["Migrations"])
app.include_router(svq_migrations.router,    prefix="/api", tags=["Migrations"])
app.include_router(migration_sources.router, prefix="/api", tags=["Migration Sources"])
app.include_router(api_tokens.router,        prefix="/api", tags=["API Tokens"])
app.include_router(mail_queue.router,        prefix="/api", tags=["Mail Queue"])
app.include_router(process_manager.router,   prefix="/api", tags=["Processes"])
app.include_router(outbound_mail.router,      prefix="/api", tags=["Outbound Mail"])
app.include_router(antispam.router,           prefix="/api", tags=["Antispam"])
app.include_router(branding.router,           prefix="/api", tags=["Branding"])
# Autoconfig/Autodiscover sin prefijo (clientes de correo los buscan en rutas raíz)
app.include_router(mail.router, prefix="", include_in_schema=False)
# Webhook de despliegue Git. La URL buena es la del PANEL: /api/git/webhook/{token}
# (el vhost del panel solo pasa /api/ al backend). La ruta sin prefijo se conserva
# por compatibilidad, pero NUNCA fue alcanzable: ni el vhost de los dominios ni
# el del panel la enrutan hasta aquí (por eso el auto-deploy no llegaba a dispararse).
app.include_router(git_webhook.router, prefix="/api", include_in_schema=False)
app.include_router(git_webhook.router, prefix="", include_in_schema=False)

# Manejo de errores HTTP 413 (Payload Too Large)
@app.exception_handler(HTTPException)
async def http_exception_handler(request, exc):
    if exc.status_code == 413:
        return JSONResponse(
            status_code=413,
            content={
                "status": "error",
                "message": exc.detail or "El archivo es demasiado grande",
                "code": "PAYLOAD_TOO_LARGE"
            }
        )
    return JSONResponse(
        status_code=exc.status_code,
        content={"status": "error", "message": exc.detail or "Error en la solicitud"}
    )

# Manejo de errores global
@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "status": "error",
            "message": "Error interno del servidor",
            "detail": str(exc) if os.getenv("DEBUG") else None
        }
    )

if __name__ == "__main__":
    import uvicorn
    
    port = int(os.getenv("PANEL_PORT", 8001))
    host = os.getenv("PANEL_HOST", "127.0.0.1")
    
    print(f"\n{'='*50}")
    print(f"  {PANEL_NAME} v{PANEL_VERSION}")
    print(f"{'='*50}")
    print(f"  URL: http://{host}:{port}")
    print(f"  Docs: http://{host}:{port}/docs")
    print(f"{'='*50}\n")
    
    uvicorn.run(
        "api.main:app",
        host=host,
        port=port,
        reload=True,
        log_level="info"
    )
