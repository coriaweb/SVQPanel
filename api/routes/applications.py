"""
Dominios de tipo «Aplicación» (proceso propio del cliente tras nginx).

  GET  /api/domains/{id}/application        → config + estado + preajustes
  PUT  /api/domains/{id}/application        → guardar config / convertir (solo admin)
  POST /api/domains/{id}/application/{op}   → start | stop | restart
  GET  /api/domains/{id}/application/log    → salida del programa o de un proceso extra (?process=)
  GET  /api/domains/{id}/application/env    → .env de la aplicación
  PUT  /api/domains/{id}/application/env    → guardar .env (validado, con copia)

Convertir es reversible: con enabled=false el dominio vuelve a ser PHP (se
quita el servicio y el vhost se regenera en su modo normal).

Quién puede configurar: el admin siempre. Un cliente (o su reseller) solo si el
interruptor global está encendido (Ajustes → apps_enabled) y el plan del DUEÑO
del dominio incluye aplicaciones (apps_limit > 0), dentro de su número máximo y
de su memoria total (app_memory_mb). El dueño ve siempre el estado de las suyas
y puede arrancar, parar y reiniciar.

Endpoints `def` (no async): systemctl y el arranque de la app bloquean unos
segundos y el panel tiene un solo worker.
"""
import json
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from api.dependencies import require_auth
from api.models.database import get_db
from api.models.models_user import User
from scripts.utils import get_domain_root

router = APIRouter()


class ProcessConfig(BaseModel):
    name:    str = Field(..., max_length=20)
    type:    str = "service"            # service (permanente) | timer (cada cierto tiempo)
    command: str = Field(..., max_length=500)
    every:   Optional[str] = "1m"
    memory:  int = 256


class ApplicationConfig(BaseModel):
    enabled:    bool = False
    dir:        str = Field("public_html", max_length=200)
    command:    str = Field("", max_length=500)
    static_dir: Optional[str] = Field("", max_length=200)
    memory:     int = 512
    processes:  List[ProcessConfig] = Field(default_factory=list, max_length=8)


def _ctx(domain_id: int, db: Session, user: User):
    from api.routes.domains import _resolve_docroot_owner
    domain, owner, _docroot = _resolve_docroot_owner(domain_id, db, user)
    if getattr(domain, "mail_dns_only", False):
        raise HTTPException(status_code=409, detail="Este dominio es solo de correo/DNS: no aloja web.")
    return domain, owner


def _owner_user(domain, db: Session) -> Optional[User]:
    return db.query(User).filter(User.id == domain.user_id).first()


def _why_not(domain, current_user: User, db: Session) -> Optional[str]:
    """None si el usuario puede configurar la aplicación; si no, el motivo."""
    if getattr(current_user, "is_admin", False):
        return None
    from api.routes.system import _apps_enabled
    if not _apps_enabled():
        return "Las aplicaciones no están activadas en este servidor."
    owner = _owner_user(domain, db)
    if not owner or int(getattr(owner, "apps_limit", 0) or 0) <= 0:
        return "Tu plan no incluye aplicaciones."
    return None


def _payload(domain, current_user: User, db: Session) -> dict:
    from scripts import app_manager as am
    cfg = am.get_config(domain)
    owner = _owner_user(domain, db)
    usage = am.user_usage(db, domain.user_id) if owner else {"apps": 0, "memory": 0}
    why = _why_not(domain, current_user, db)
    return {
        "config": cfg,
        "is_app": am.is_app(domain),
        "status": am.status(domain.domain_name),
        "can_configure": why is None,
        "cannot_reason": why,
        "is_admin": bool(getattr(current_user, "is_admin", False)),
        "plan": {
            "apps_limit": int(getattr(owner, "apps_limit", 0) or 0) if owner else 0,
            "app_memory_mb": int(getattr(owner, "app_memory_mb", 0) or 0) if owner else 0,
            "apps_used": usage["apps"],
            "memory_used": usage["memory"],
        },
        "presets": am.PRESETS,
        "memory_options": list(am.MEMORY_OPTIONS),
        "every_options": list(am.EVERY.keys()),
        "max_processes": am.MAX_PROCESSES,
        "port_range": [am.PORT_MIN, am.PORT_MAX],
    }


@router.get("/domains/{domain_id}/application")
def application_get(domain_id: int,
                    current_user: User = Depends(require_auth),
                    db: Session = Depends(get_db)):
    domain, _owner = _ctx(domain_id, db, current_user)
    return {"status": "success", "data": _payload(domain, current_user, db)}


@router.put("/domains/{domain_id}/application")
def application_put(domain_id: int, payload: ApplicationConfig, request: Request,
                    current_user: User = Depends(require_auth),
                    db: Session = Depends(get_db)):
    """Guarda la config. enabled=true convierte el dominio en aplicación (asigna
    puerto, crea el servicio, lo arranca y pone el vhost en modo proxy);
    enabled=false lo devuelve a PHP. Si algo falla, se deshace."""
    from scripts import app_manager as am
    from api.routes.domains import _regenerate_from_domain
    from api.utils.security_audit import log_audit

    domain, owner = _ctx(domain_id, db, current_user)
    is_admin = bool(getattr(current_user, "is_admin", False))
    why = _why_not(domain, current_user, db)
    # Devolver el dominio a PHP se permite siempre al que lo gestiona.
    if why and payload.enabled:
        raise HTTPException(status_code=403, detail=why)
    if domain.is_suspended and payload.enabled:
        raise HTTPException(status_code=409, detail="El dominio está suspendido.")
    root = get_domain_root(owner, domain.domain_name)
    prev_raw = domain.app_config
    prev = am.get_config(domain)
    try:
        cfg = am.validate_config(payload.dict(), is_admin=is_admin)
        if cfg["enabled"] and not is_admin:
            am.check_plan(db, _owner_user(domain, db), domain.id, cfg)
        if cfg["enabled"]:
            am.app_dir(root, cfg)        # la carpeta existe y está dentro del dominio
            am.static_root(root, cfg)    # la de estáticos no expone la app
            cfg["port"] = prev.get("port") or am.allocate_port(db, exclude_domain_id=domain.id)
        else:
            cfg["port"] = prev.get("port")   # se conserva por si se vuelve a activar
    except am.AppError as e:
        raise HTTPException(status_code=422, detail=str(e))

    def _apply(raw: Optional[str]):
        domain.app_config = raw
        db.commit()
        am.apply(domain.domain_name, owner, root, am.get_config(domain), start=True)
        _regenerate_from_domain(domain, db)

    warning = None
    try:
        _apply(json.dumps(cfg))
    except Exception as e:
        try:
            _apply(prev_raw)             # volver al estado anterior (servicio + vhost)
        except Exception:
            pass
        log_audit(db, user=current_user, category="application", action="config",
                  target=domain.domain_name, request=request, success=False, error=str(e)[:500])
        if isinstance(e, am.AppError):
            raise HTTPException(status_code=422, detail=str(e))
        raise HTTPException(status_code=500, detail=f"No se pudo aplicar la aplicación: {e}")

    am.apply_firewall(db)    # solo root, nginx y el dueño llegan al puerto de la app
    if cfg["enabled"] and not am.wait_listening(cfg["port"]):
        warning = (f"El servicio está creado, pero la aplicación todavía no responde en el puerto "
                   f"{cfg['port']}. Revisa la salida de abajo: suele ser un comando mal escrito, "
                   f"un binario sin permiso de ejecución o que no escucha en ese puerto.")
    log_audit(db, user=current_user, category="application", action="config",
              target=domain.domain_name,
              after={k: cfg[k] for k in ("enabled", "dir", "command", "static_dir", "port", "memory",
                                         "processes")},
              request=request, success=True)
    data = _payload(domain, current_user, db)
    data["output"] = ("Aplicación activada." if cfg["enabled"] else "El dominio vuelve a ser una web PHP.")
    data["warning"] = warning
    return {"status": "success", "data": data}


@router.post("/domains/{domain_id}/application/{op}")
def application_op(domain_id: int, op: str, request: Request,
                   current_user: User = Depends(require_auth),
                   db: Session = Depends(get_db)):
    from scripts import app_manager as am
    from api.utils.security_audit import log_audit
    domain, _owner = _ctx(domain_id, db, current_user)
    if not am.is_app(domain):
        raise HTTPException(status_code=409, detail="Este dominio no es una aplicación.")
    if domain.is_suspended and op != "stop":
        raise HTTPException(status_code=409, detail="El dominio está suspendido.")
    try:
        out = am.control(domain.domain_name, op)
    except am.AppError as e:
        raise HTTPException(status_code=422, detail=str(e))
    warning = None
    if op != "stop" and not am.wait_listening(am.get_config(domain)["port"]):
        warning = "La aplicación no responde todavía en su puerto; revisa la salida."
    log_audit(db, user=current_user, category="application", action=op,
              target=domain.domain_name, request=request, success=True)
    data = _payload(domain, current_user, db)
    data["output"] = out["output"]
    data["warning"] = warning
    return {"status": "success", "data": data}


@router.get("/domains/{domain_id}/application/log")
def application_log(domain_id: int, lines: int = 200, process: Optional[str] = None,
                    current_user: User = Depends(require_auth),
                    db: Session = Depends(get_db)):
    from scripts import app_manager as am
    domain, _owner = _ctx(domain_id, db, current_user)
    try:
        content = am.logs(domain.domain_name, lines, process or None)
    except am.AppError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return {"status": "success", "data": {"content": content}}


# ── .env de la aplicación ────────────────────────────────────────────────────
# Lo puede editar también el dueño del dominio: es SU configuración (ya puede
# tocarla por SFTP o el gestor de archivos). Se lee y escribe COMO él (un .env
# que fuera un enlace a otro fichero no le da nada que no tuviera).
class EnvRequest(BaseModel):
    content: str = Field(..., max_length=65536)
    restart: bool = False


def _env_ctx(domain_id: int, db: Session, user: User):
    import os
    from scripts import app_manager as am
    domain, owner = _ctx(domain_id, db, user)
    if not am.is_app(domain):
        raise HTTPException(status_code=409, detail="Este dominio no es una aplicación.")
    try:
        workdir = am.app_dir(get_domain_root(owner, domain.domain_name), am.get_config(domain))
    except am.AppError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return domain, owner, os.path.join(workdir, ".env")


@router.get("/domains/{domain_id}/application/env")
def application_env_get(domain_id: int,
                        current_user: User = Depends(require_auth),
                        db: Session = Depends(get_db)):
    from scripts import laravel_manager as lm
    _domain, owner, path = _env_ctx(domain_id, db, current_user)
    text = lm._read(owner, path, 64 * 1024)
    return {"status": "success", "data": {"exists": text is not None, "content": text or ""}}


@router.put("/domains/{domain_id}/application/env")
def application_env_put(domain_id: int, payload: EnvRequest, request: Request,
                        current_user: User = Depends(require_auth),
                        db: Session = Depends(get_db)):
    """Guarda el .env (validado: una línea mal escrita puede impedir el arranque)
    con copia en .env.svqpanel.bak. Con restart=true reinicia la app y sus
    procesos, que es cuando el cambio se aplica (el .env se lee al arrancar)."""
    import os
    from scripts import app_manager as am
    from scripts import laravel_manager as lm
    from scripts.app_installer import _run
    from api.utils.security_audit import log_audit
    domain, owner, path = _env_ctx(domain_id, db, current_user)
    text = payload.content if payload.content.endswith("\n") else payload.content + "\n"
    try:
        lm.validate_env(text)
        if os.path.lexists(path):
            _run(["cp", "-p", path, path + ".svqpanel.bak"], as_user=owner, timeout=30)
        lm._write(owner, path, text)
        _run(["chmod", "600", path], as_user=owner, timeout=30)
    except lm.LaravelError as e:
        raise HTTPException(status_code=422, detail=str(e))
    warning = None
    output = ".env guardado. Se aplicará cuando reinicies la aplicación."
    if payload.restart and not domain.is_suspended:
        try:
            am.control(domain.domain_name, "restart")
            output = ".env guardado y aplicación reiniciada."
            if not am.wait_listening(am.get_config(domain)["port"]):
                warning = ("La aplicación no responde tras reiniciar: revisa la salida. La copia "
                           "anterior está en .env.svqpanel.bak.")
        except am.AppError as e:
            warning = f".env guardado, pero el reinicio falló: {e}"
    # Sin el contenido en el audit: lleva contraseñas.
    log_audit(db, user=current_user, category="application", action="env-save",
              target=domain.domain_name, request=request, success=True)
    data = _payload(domain, current_user, db)
    data["output"] = output
    data["warning"] = warning
    return {"status": "success", "data": data}
