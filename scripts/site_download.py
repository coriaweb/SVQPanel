"""
«Descargar sitio» en segundo plano.

Antes el endpoint generaba el .tar.gz dentro de la petición (async def +
tarfile síncrono): con una web de varios GB bloqueaba el event loop del único
worker de uvicorn durante minutos (el panel entero dejaba de responder), nginx
cortaba la petición por timeout y el navegador recibía el archivo entero como
blob en memoria.

Ahora:
  1. start()   lanza un hilo que escribe el .tar.gz en SITE_DL_DIR y devuelve
               un id de trabajo.
  2. status()  informa del progreso (bytes leídos / escritos) para el polling.
  3. Al terminar, el trabajo tiene un token de un solo propósito (no el JWT) con
     el que el navegador descarga el archivo directamente a disco por una URL.
     El archivo caduca a la hora (TTL) y se borra en el siguiente barrido.

Estado en memoria: el panel corre con un solo worker. Si se reinicia, los
trabajos se pierden y sweep() borra sus archivos en la siguiente llamada.
"""

import logging
import os
import secrets
import shutil
import tarfile
import threading
import time
from typing import Dict, Optional

logger = logging.getLogger(__name__)

SITE_DL_DIR = "/var/lib/svqpanel/site-downloads"
TTL_SECONDS = 3600           # el archivo listo se puede bajar durante 1 hora
FREE_MARGIN_BYTES = 1 << 30  # dejar al menos 1 GB libre tras el archivo

_lock = threading.Lock()
_jobs: Dict[str, dict] = {}


class SiteDownloadError(RuntimeError):
    """Error legible para el usuario (el endpoint lo devuelve como 4xx)."""


def _ensure_dir():
    os.makedirs(SITE_DL_DIR, mode=0o700, exist_ok=True)
    os.chmod(SITE_DL_DIR, 0o700)


def _remove(path: Optional[str]):
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def sweep():
    """Olvida los trabajos caducados y borra los archivos que no sean de un
    trabajo vivo (caducados o restos de antes de un reinicio)."""
    now = time.time()
    with _lock:
        for jid, j in list(_jobs.items()):
            done_at = j.get("finished_at")
            if done_at and now - done_at > TTL_SECONDS:
                _remove(j.get("path"))
                _jobs.pop(jid, None)
        live = {j.get("path") for j in _jobs.values()}
    if os.path.isdir(SITE_DL_DIR):
        for name in os.listdir(SITE_DL_DIR):
            p = os.path.join(SITE_DL_DIR, name)
            if p not in live:
                _remove(p)


def _dir_size(path: str) -> int:
    total = 0
    for root, dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def _worker(job: dict, domain_root: str):
    try:
        size = _dir_size(domain_root)
        job["total_bytes"] = size
        free = shutil.disk_usage(SITE_DL_DIR).free
        # Peor caso: sin compresión (fotos/vídeos ya comprimidos).
        if size + FREE_MARGIN_BYTES > free:
            raise SiteDownloadError(
                f"No hay espacio libre suficiente en el servidor para preparar la descarga "
                f"({size // (1 << 20)} MB de web, {free // (1 << 20)} MB libres). "
                f"Descárgala por SFTP.")

        arcname = os.path.basename(domain_root)
        done = 0

        def _count(ti: tarfile.TarInfo):
            nonlocal done
            if ti.isfile():
                done += ti.size
                job["done_bytes"] = done
            return ti

        # compresslevel=1: casi todo el peso de una web son imágenes/vídeos que
        # no comprimen; un nivel alto solo multiplica el tiempo de CPU.
        with tarfile.open(job["path"], "w:gz", compresslevel=1) as tar:
            tar.add(domain_root, arcname=arcname, filter=_count)
        job["file_bytes"] = os.path.getsize(job["path"])
        job["token"] = secrets.token_urlsafe(32)
        job["state"] = "ready"
    except SiteDownloadError as e:
        job["state"], job["error"] = "error", str(e)
        _remove(job["path"])
    except Exception as e:  # noqa: BLE001
        logger.exception("Descargar sitio %s falló", job.get("domain"))
        job["state"], job["error"] = "error", f"No se pudo generar el archivo: {e}"
        _remove(job["path"])
    finally:
        job["finished_at"] = time.time()


def start(domain_id: int, domain_name: str, domain_root: str, user_id: int) -> dict:
    """Lanza la preparación. Si ya hay una en curso para el dominio, la reutiliza."""
    if not os.path.isdir(domain_root):
        raise SiteDownloadError("No se encontraron archivos del dominio en disco")
    sweep()
    _ensure_dir()
    with _lock:
        for j in _jobs.values():
            if j["domain_id"] == domain_id and j["state"] == "running":
                return public(j)
        jid = secrets.token_hex(8)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        job = {
            "id": jid, "domain_id": domain_id, "domain": domain_name, "user_id": user_id,
            "state": "running", "error": None,
            "filename": f"{domain_name}_{stamp}.tar.gz",
            "path": os.path.join(SITE_DL_DIR, f"{jid}.tar.gz"),
            "total_bytes": None, "done_bytes": 0, "file_bytes": None,
            "token": None, "started_at": time.time(), "finished_at": None,
        }
        _jobs[jid] = job
    threading.Thread(target=_worker, args=(job, domain_root),
                     name=f"site-dl-{domain_name}", daemon=True).start()
    return public(job)


def get(job_id: str, domain_id: int) -> Optional[dict]:
    sweep()
    j = _jobs.get(job_id)
    return j if j and j["domain_id"] == domain_id else None


def public(job: dict) -> dict:
    """Lo que ve la UI (sin la ruta en disco)."""
    out = {k: job[k] for k in ("id", "state", "error", "filename",
                               "total_bytes", "done_bytes", "file_bytes")}
    if job["state"] == "ready":
        out["token"] = job["token"]
        out["expires_in"] = max(0, int(TTL_SECONDS - (time.time() - job["finished_at"])))
    return out


def by_token(job_id: str, token: str) -> Optional[dict]:
    """Trabajo listo cuyo token coincide (comparación en tiempo constante)."""
    sweep()
    j = _jobs.get(job_id)
    if not j or j["state"] != "ready" or not j.get("token") or not token:
        return None
    if not secrets.compare_digest(j["token"], token):
        return None
    if not os.path.isfile(j["path"]):
        return None
    return j
