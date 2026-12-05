"""
Gestión de suspensión/reactivación individual de dominios.
"""

import logging
import os
from pathlib import Path
from .base import SystemManager
from .utils import get_nginx_config_path, reload_nginx

logger = logging.getLogger(__name__)

SITES_ENABLED   = "/etc/nginx/sites-enabled"
SITES_AVAILABLE = "/etc/nginx/sites-available"
SUSPENDED_DIR   = "/var/www/svqpanel-suspended"

_SUSPENDED_HTML = '''<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Sitio suspendido</title>
  <style>
    *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: #0f1117;
      color: #e2e8f0;
      display: flex;
      align-items: center;
      justify-content: center;
      min-height: 100vh;
      padding: 1.5rem;
    }
    .card {
      background: #1a1d27;
      border: 1px solid #2d3148;
      border-radius: 16px;
      padding: 3rem 2.5rem;
      max-width: 480px;
      width: 100%;
      text-align: center;
      box-shadow: 0 20px 60px rgba(0,0,0,.5);
    }
    .icon {
      width: 64px; height: 64px;
      background: rgba(239,68,68,.12);
      border: 1px solid rgba(239,68,68,.25);
      border-radius: 50%;
      display: flex; align-items: center; justify-content: center;
      margin: 0 auto 1.5rem;
      font-size: 1.75rem;
    }
    h1 {
      font-size: 1.5rem;
      font-weight: 600;
      color: #f1f5f9;
      margin-bottom: .5rem;
    }
    p {
      font-size: .95rem;
      color: #94a3b8;
      line-height: 1.6;
      margin-bottom: 1.75rem;
    }
    .badge {
      display: inline-block;
      background: rgba(239,68,68,.1);
      border: 1px solid rgba(239,68,68,.2);
      color: #f87171;
      font-size: .75rem;
      font-weight: 600;
      letter-spacing: .05em;
      text-transform: uppercase;
      padding: .3rem .8rem;
      border-radius: 999px;
      margin-bottom: 1.5rem;
    }
    .divider {
      border: none;
      border-top: 1px solid #2d3148;
      margin: 1.5rem 0;
    }
    .contact {
      font-size: .82rem;
      color: #64748b;
    }
  </style>
</head>
<body>
  <div class="card">
    <div class="icon">&#128683;</div>
    <span class="badge">Suspendido</span>
    <h1>Este sitio ha sido suspendido</h1>
    <p>El dominio ha sido suspendido temporalmente por el administrador del servidor.</p>
    <hr class="divider">
    <p class="contact">Si eres el propietario, contacta con el soporte para reactivarlo.</p>
  </div>
</body>
</html>'''


def _server_block(domain: str, listen: str, ssl_lines: str = "") -> str:
    # Escuchar en IPv4 E IPv6: si el dominio tiene AAAA, el navegador entra por
    # IPv6 y, sin el listen [::], nginx cae al server por defecto y presenta un
    # cert ajeno → ERR_CERT_COMMON_NAME_INVALID en la página de suspensión.
    return (
        f"server {{\n"
        f"    listen {listen};\n"
        f"    listen [::]:{listen};\n"
        f"{ssl_lines}"
        f"    server_name {domain} www.{domain};\n"
        f"    error_page 503 /suspended.html;\n"
        f"    location = /suspended.html {{\n"
        f"        root {SUSPENDED_DIR};\n"
        f"        internal;\n"
        f"    }}\n"
        f"    location / {{ return 503; }}\n"
        f"}}\n"
    )


SUSPENDED_MARK = "# SVQPanel — Dominio suspendido:"


def is_suspended_config(text: str) -> bool:
    return SUSPENDED_MARK in (text or "")


def suspended_config(domain: str) -> str:
    """vhost nginx que solo sirve la página de 'sitio suspendido' (503)."""
    from scripts.ssl_paths import cert_paths
    ssl_cert, ssl_key = cert_paths(domain)   # propio, Let's Encrypt o wildcard heredado
    conf = f"{SUSPENDED_MARK} {domain}\n"
    conf += _server_block(domain, "80")
    if os.path.exists(ssl_cert):
        ssl_lines = (
            f"    ssl_certificate     {ssl_cert};\n"
            f"    ssl_certificate_key {ssl_key};\n"
            f"    http2 on;\n"
        )
        conf += _server_block(domain, "443 ssl", ssl_lines)
    return conf


def write_nginx_vhost(config_path: str, content: str, domain: str, suspended: bool) -> None:
    """Escribe el vhost nginx del dominio respetando la suspensión: si está
    suspendido, el vhost bueno (al día) va a .active y en su sitio queda la página
    de suspendido. Antes cualquier regeneración (updates, SSL, cambio de PHP…)
    pisaba la suspensión en silencio y la web volvía a servirse."""
    if suspended:
        Path(SUSPENDED_DIR).mkdir(parents=True, exist_ok=True)
        page = Path(SUSPENDED_DIR) / "suspended.html"
        if not page.exists():
            page.write_text(_SUSPENDED_HTML)
        with open(f"{config_path}.active", "w") as f:
            f.write(content)
        with open(config_path, "w") as f:
            f.write(suspended_config(domain))
    else:
        with open(config_path, "w") as f:
            f.write(content)


class DomainSuspendManager(SystemManager):
    def __init__(self):
        super().__init__(require_root=True)

    def _ensure_suspended_page(self):
        html_dir = Path(SUSPENDED_DIR)
        html_dir.mkdir(parents=True, exist_ok=True)
        (html_dir / "suspended.html").write_text(_SUSPENDED_HTML)

    def suspend_domain(self, domain: str) -> dict:
        self._ensure_suspended_page()
        # Un dominio suspendido tampoco procesa su cola de Laravel.
        try:
            from scripts.laravel_workers import stop_domain
            stop_domain(domain)
        except Exception:
            pass
        try:   # …ni mantiene en marcha su aplicación (dominios de tipo Aplicación)
            from scripts.app_manager import stop_domain as _stop_app
            _stop_app(domain)
        except Exception:
            pass

        available    = Path(SITES_AVAILABLE) / domain
        active_backup = Path(SITES_AVAILABLE) / f"{domain}.active"
        enabled_link = Path(SITES_ENABLED) / domain

        # Guardar el vhost bueno solo si el que hay NO es ya el de suspendido
        if available.exists() and not is_suspended_config(available.read_text(errors="replace")):
            self.execute_command(["cp", str(available), str(active_backup)], check=False)

        available.write_text(suspended_config(domain))

        if not enabled_link.exists():
            self.execute_command(["ln", "-sf", str(available), str(enabled_link)], check=False)

        reload_nginx()
        return {"success": True, "message": f"Dominio {domain} suspendido"}

    def unsuspend_domain(self, domain: str) -> dict:
        """Vuelve a poner el vhost bueno. OJO: quien llama debe además REGENERAR el
        vhost (domains._regenerate_from_domain) con el flag ya a False: la copia
        .active es de cuando se suspendió y puede estar vieja (PHP, SSL…)."""
        available     = Path(SITES_AVAILABLE) / domain
        active_backup = Path(SITES_AVAILABLE) / f"{domain}.active"
        enabled_link  = Path(SITES_ENABLED) / domain

        try:   # vuelve a levantar sus workers de Laravel (si tiene)
            from scripts.laravel_workers import start_domain
            start_domain(domain)
        except Exception:
            pass
        try:
            from scripts.app_manager import start_domain as _start_app
            _start_app(domain)
        except Exception:
            pass

        if active_backup.exists():
            self.execute_command(["cp", str(active_backup), str(available)], check=False)
            active_backup.unlink(missing_ok=True)
        else:
            return {
                "success": False,
                "message": f"No se encontró el config original para {domain}."
            }

        if not enabled_link.exists():
            self.execute_command(["ln", "-sf", str(available), str(enabled_link)], check=False)

        reload_nginx()
        return {"success": True, "message": f"Dominio {domain} reactivado"}
