"""
Dominios de tipo «Aplicación» (proceso propio del cliente tras nginx).

  GET  /api/domains/{id}/application        → config + estado + preajustes
  PUT  /api/domains/{id}/application        → guardar config / convertir (solo admin)
  POST /api/domains/{id}/application/{op}   → start | stop | restart
  GET  /api/domains/{id}/application/log    → salida del proceso (journal)

Convertir es reversible: con enabled=false el dominio vuelve a ser PHP (se
quita el servicio y el vhost se regenera en su modo normal).

FASE 1: cambiar la configuración es SOLO de admin. El dueño del dominio ve el
estado y puede arrancar, parar y reiniciar. Abrirlo a clientes necesita antes
los límites por plan (nº de aplicaciones y memoria), que son de la fase 3.

Endpoints `def` (no async): systemctl y el arranque de la app bloquean unos
segundos y el panel tiene un solo worker.
"""
import json
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from api.dependencies import require_auth
from api.models.database import get_db
from api.models.models_user import User
from scripts.utils import get_domain_root

router = APIRouter()


class ApplicationConfig(BaseModel):
    enabled:    bool = False
    dir:        str = Field("public_html", max_length=200)
    command:    str = Field("", max_length=500)
    static_dir: Optional[str] = Field("", max_length=200)
    memory:     int = 512


def _ctx(domain_id: int, db: Session, user: User):
    from api.routes.domains import _resolve_docroot_owner
    domain, owner, _docroot = _resolve_docroot_owner(domain_id, db, user)
    if getattr(domain, "mail_dns_only", False):
        raise HTTPException(status_code=409, detail="Este dominio es solo de correo/DNS: no aloja web.")
    return domain, owner


def _payload(domain, current_user: User) -> dict:
    from scripts import app_manager as am
    cfg = am.get_config(domain)
    return {
        "config": cfg,
        "is_app": am.is_app(domain),
        "status": am.status(domain.domain_name),
        "can_configure": bool(getattr(current_user, "is_admin", False)),
        "presets": am.PRESETS,
        "memory_options": list(am.MEMORY_OPTIONS),
        "port_range": [am.PORT_MIN, am.PORT_MAX],
    }


@router.get("/domains/{domain_id}/application")
def application_get(domain_id: int,
                    current_user: User = Depends(require_auth),
                    db: Session = Depends(get_db)):
    domain, _owner = _ctx(domain_id, db, current_user)
    return {"status": "success", "data": _payload(domain, current_user)}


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

    if not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=403,
                            detail="Solo el administrador puede configurar aplicaciones por ahora.")
    domain, owner = _ctx(domain_id, db, current_user)
    if domain.is_suspended and payload.enabled:
        raise HTTPException(status_code=409, detail="El dominio está suspendido.")
    root = get_domain_root(owner, domain.domain_name)
    prev_raw = domain.app_config
    prev = am.get_config(domain)
    try:
        cfg = am.validate_config(payload.dict(), is_admin=True)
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

    if cfg["enabled"] and not am.wait_listening(cfg["port"]):
        warning = (f"El servicio está creado, pero la aplicación todavía no responde en el puerto "
                   f"{cfg['port']}. Revisa la salida de abajo: suele ser un comando mal escrito, "
                   f"un binario sin permiso de ejecución o que no escucha en ese puerto.")
    log_audit(db, user=current_user, category="application", action="config",
              target=domain.domain_name,
              after={k: cfg[k] for k in ("enabled", "dir", "command", "static_dir", "port", "memory")},
              request=request, success=True)
    data = _payload(domain, current_user)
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
    data = _payload(domain, current_user)
    data["output"] = out["output"]
    data["warning"] = warning
    return {"status": "success", "data": data}


@router.get("/domains/{domain_id}/application/log")
def application_log(domain_id: int, lines: int = 200,
                    current_user: User = Depends(require_auth),
                    db: Session = Depends(get_db)):
    from scripts import app_manager as am
    domain, _owner = _ctx(domain_id, db, current_user)
    return {"status": "success", "data": {"content": am.logs(domain.domain_name, lines)}}
