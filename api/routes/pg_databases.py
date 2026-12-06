"""
Bases de datos PostgreSQL de clientes (instancia aparte: scripts/pg_clients.py).

  GET    /api/pg-databases/info            → ¿activado? versión, puerto, conexiones
  POST   /api/pg-databases/install         → activar el componente (solo admin)
  GET    /api/pg-databases                 → listar (según rol, como MariaDB)
  POST   /api/pg-databases                 → crear base + usuario
  PUT    /api/pg-databases/{id}/password   → cambiar la contraseña
  GET    /api/pg-databases/{id}/export     → volcado .sql.gz (streaming)
  POST   /api/pg-databases/{id}/import     → sustituir el contenido por un volcado subido
  GET    /api/pg-databases/{id}/remote-hosts        → IPs autorizadas + datos de conexión
  POST   /api/pg-databases/{id}/remote-hosts        → autorizar una IP
  DELETE /api/pg-databases/{id}/remote-hosts/{ip}   → revocarla
  GET    /api/pg-databases/{id}/tables            → tablas y vistas (explorador)
  GET    /api/pg-databases/{id}/tables/rows       → filas de una tabla (paginado)
  POST   /api/pg-databases/{id}/query             → ejecutar SQL como el dueño de la base
  POST   /api/pg-databases/{id}/suspend    → cortar el acceso (admin/reseller)
  POST   /api/pg-databases/{id}/unsuspend
  DELETE /api/pg-databases/{id}            → borrar base y usuario

Mismas reglas que las bases MariaDB: nombre real {usuario}_{sufijo}, toda base
pertenece a un cliente concreto y cuenta para el MISMO límite del plan
(databases_limit suma MariaDB + PostgreSQL).

Endpoints `def` (no async): psql/pg_dump bloquean y el panel tiene un worker.
"""
import logging
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from api.dependencies import get_current_user
from api.models.database import get_db
from api.models.models_client_pg import ClientPgDatabase, ClientPgRemoteHost
from api.models.models_domain import Domain
from api.models.models_user import User

logger = logging.getLogger(__name__)
router = APIRouter()


class PgDatabaseCreate(BaseModel):
    db_name_suffix: str = Field(..., max_length=32)
    db_user_suffix: str = Field(..., max_length=32)
    db_password: str = Field(..., max_length=128)
    user_id: Optional[int] = None       # obligatorio para admin/reseller
    domain_id: Optional[int] = None

    @field_validator("db_name_suffix", "db_user_suffix")
    @classmethod
    def _suffix(cls, v):
        from api.schemas.database_schemas import _validate_db_name
        return _validate_db_name(v, "nombre")


class PgPasswordChange(BaseModel):
    new_password: str = Field(..., max_length=128)


def _require_enabled():
    from scripts import pg_clients
    if not pg_clients.enabled():
        raise HTTPException(status_code=503,
                            detail="PostgreSQL para clientes no está activado en este servidor.")


def _row(r: ClientPgDatabase, owner_username: Optional[str] = None) -> dict:
    from scripts import pg_clients
    return {
        "id": r.id, "user_id": r.user_id, "owner_username": owner_username, "domain_id": r.domain_id,
        "db_name": r.db_name, "db_user": r.db_user, "host": "127.0.0.1", "port": pg_clients.port(),
        "conn_limit": r.conn_limit, "size_mb": r.size_mb or 0, "is_suspended": bool(r.is_suspended),
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


def _get_managed(db_id: int, db: Session, user: User) -> ClientPgDatabase:
    from api.utils.scope import can_manage_owner
    r = db.query(ClientPgDatabase).filter(ClientPgDatabase.id == db_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="Base de datos no encontrada")
    if r.user_id != user.id and not can_manage_owner(db, user, r.user_id):
        raise HTTPException(status_code=403, detail="Sin permisos sobre esta base de datos")
    return r


def total_databases(db: Session, user_id: int) -> int:
    """Bases del usuario contando los DOS motores (para el límite del plan)."""
    from api.models.models_client_db import ClientDatabase
    return (db.query(ClientDatabase).filter(ClientDatabase.user_id == user_id).count()
            + db.query(ClientPgDatabase).filter(ClientPgDatabase.user_id == user_id).count())


# ── Componente ───────────────────────────────────────────────────────────────
@router.get("/pg-databases/info")
def pg_info(current_user: User = Depends(get_current_user)):
    from scripts import pg_clients
    info = pg_clients.status()
    if not current_user.is_admin:      # a un cliente le basta saber dónde conectar
        info = {k: info.get(k) for k in ("enabled", "host", "port", "full_version", "version", "running")}
    info["can_install"] = bool(current_user.is_admin)
    return {"status": "success", "data": info}


@router.post("/pg-databases/install")
def pg_install(request: Request, current_user: User = Depends(get_current_user),
               db: Session = Depends(get_db)):
    """Crea la instancia PostgreSQL de clientes (segundo clúster, otro puerto).
    Idempotente: si ya existe, revisa su configuración."""
    from scripts import pg_clients
    from api.utils.security_audit import log_audit
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Solo el administrador puede activarlo.")
    try:
        res = pg_clients.install()
    except pg_clients.PgError as e:
        log_audit(db, user=current_user, category="pgsql", action="install",
                  request=request, success=False, error=str(e)[:500])
        raise HTTPException(status_code=500, detail=str(e))
    log_audit(db, user=current_user, category="pgsql", action="install", after=res,
              request=request, success=True)
    return {"status": "success", "data": pg_clients.status(),
            "message": "PostgreSQL para clientes activado." if res["created"]
                       else "La instancia ya existía; configuración revisada."}


# ── Bases ────────────────────────────────────────────────────────────────────
@router.get("/pg-databases")
def pg_list(user_id: Optional[int] = None, db: Session = Depends(get_db),
            current_user: User = Depends(get_current_user)):
    from scripts import pg_clients
    q = db.query(ClientPgDatabase)
    if current_user.role == "admin":
        if user_id is not None:
            q = q.filter(ClientPgDatabase.user_id == user_id)
    elif current_user.role == "reseller":
        ids = [u.id for u in db.query(User).filter(User.parent_id == current_user.id).all()]
        ids.append(current_user.id)
        if user_id is not None and user_id not in ids:
            raise HTTPException(status_code=403, detail="Sin permisos para ver ese usuario")
        q = q.filter(ClientPgDatabase.user_id.in_([user_id] if user_id is not None else ids))
    else:
        q = q.filter(ClientPgDatabase.user_id == current_user.id)
    rows = q.order_by(ClientPgDatabase.db_name).all()
    # Tamaños al día (una sola consulta a PostgreSQL para todas).
    if rows and pg_clients.enabled():
        try:
            sizes = pg_clients.sizes()
            dirty = False
            for r in rows:
                mb = sizes.get(r.db_name)
                if mb is not None and mb != (r.size_mb or 0):
                    r.size_mb, dirty = mb, True
            if dirty:
                db.commit()
        except pg_clients.PgError:
            pass
    names = {u.id: u.username for u in db.query(User).filter(User.id.in_({r.user_id for r in rows})).all()} \
        if rows else {}
    return {"status": "success", "data": [_row(r, names.get(r.user_id)) for r in rows]}


@router.post("/pg-databases", status_code=201)
def pg_create(data: PgDatabaseCreate, request: Request, db: Session = Depends(get_db),
              current_user: User = Depends(get_current_user)):
    from scripts import pg_clients
    from scripts.password_policy import enforce_or_400
    from api.routes.databases import _make_db_name, _make_db_user, _encrypt_password
    from api.utils.validators import validate_owner_assignment, OwnerAssignmentError
    from api.utils.security_audit import log_audit
    _require_enabled()

    # Dueño: misma política que MariaDB (una base es SIEMPRE de un cliente).
    requested = db.query(User).filter(User.id == data.user_id).first() if data.user_id else None
    try:
        owner_id = validate_owner_assignment(
            actor_role=getattr(current_user, "role", None), actor_id=current_user.id,
            actor_is_admin=bool(current_user.is_admin), requested_user_id=data.user_id,
            owner_exists=requested is not None,
            owner_is_admin=bool(requested.is_admin) if requested else False,
            owner_parent_id=getattr(requested, "parent_id", None) if requested else None,
            resource_label="la base de datos")
    except OwnerAssignmentError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    owner = current_user if owner_id == current_user.id else requested

    limit = owner.databases_limit or 0
    if limit > 0 and total_databases(db, owner.id) >= limit:
        raise HTTPException(status_code=400,
                            detail=f"Límite de bases de datos alcanzado ({limit}). Cuenta MariaDB y PostgreSQL.")

    db_name = _make_db_name(owner.username, data.db_name_suffix)[:63]
    db_user = _make_db_user(owner.username, data.db_user_suffix)[:63]
    if db.query(ClientPgDatabase).filter(ClientPgDatabase.db_name == db_name).first():
        raise HTTPException(status_code=409, detail=f"La base de datos «{db_name}» ya existe")
    if db.query(ClientPgDatabase).filter(ClientPgDatabase.db_user == db_user).first():
        raise HTTPException(status_code=409, detail=f"El usuario «{db_user}» ya existe")

    if data.domain_id:
        from api.utils.scope import can_manage_owner
        dom = db.query(Domain).filter(Domain.id == data.domain_id).first()
        if not dom:
            raise HTTPException(status_code=404, detail="Dominio no encontrado")
        if dom.user_id != owner.id and not can_manage_owner(db, current_user, dom.user_id):
            raise HTTPException(status_code=403, detail="Sin permisos para ese dominio")

    enforce_or_400(data.db_password, db)
    try:
        pg_clients.create_database(db_name, db_user, data.db_password)
    except pg_clients.PgError as e:
        raise HTTPException(status_code=422, detail=str(e))
    try:
        row = ClientPgDatabase(user_id=owner.id, domain_id=data.domain_id, db_name=db_name,
                               db_name_suffix=data.db_name_suffix, db_user=db_user,
                               db_user_suffix=data.db_user_suffix,
                               db_password_enc=_encrypt_password(data.db_password),
                               conn_limit=pg_clients.DEFAULT_CONN_LIMIT)
        db.add(row)
        db.commit()
        db.refresh(row)
    except Exception as e:
        db.rollback()
        try:
            pg_clients.drop_database(db_name, db_user)    # no dejar una base sin dueño en el panel
        except pg_clients.PgError:
            pass
        raise HTTPException(status_code=500, detail=f"No se pudo registrar la base en el panel: {e}")
    log_audit(db, user=current_user, category="pgsql", action="create", target=db_name,
              request=request, success=True)
    out = _row(row, owner.username)
    out["db_password"] = data.db_password
    return {"status": "success", "data": out,
            "message": "Base de datos creada. Guarda la contraseña ahora."}


@router.put("/pg-databases/{db_id}/password")
def pg_password(db_id: int, data: PgPasswordChange, request: Request, db: Session = Depends(get_db),
                current_user: User = Depends(get_current_user)):
    from scripts import pg_clients
    from scripts.password_policy import enforce_or_400
    from api.routes.databases import _encrypt_password
    from api.utils.security_audit import log_audit
    _require_enabled()
    r = _get_managed(db_id, db, current_user)
    enforce_or_400(data.new_password, db)
    try:
        pg_clients.set_password(r.db_user, data.new_password)
    except pg_clients.PgError as e:
        raise HTTPException(status_code=500, detail=str(e))
    r.db_password_enc = _encrypt_password(data.new_password)
    db.commit()
    log_audit(db, user=current_user, category="pgsql", action="password", target=r.db_name,
              request=request, success=True)
    return {"status": "success", "message": "Contraseña actualizada."}


@router.get("/pg-databases/{db_id}/export")
def pg_export(db_id: int, db: Session = Depends(get_db),
              current_user: User = Depends(get_current_user)):
    from scripts import pg_clients
    _require_enabled()
    r = _get_managed(db_id, db, current_user)
    return StreamingResponse(
        pg_clients.dump_stream(r.db_name), media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{r.db_name}.sql.gz"'})


IMPORT_MAX_BYTES = 1024 * 1024 * 1024      # 1 GB por volcado subido desde el navegador


@router.post("/pg-databases/{db_id}/import")
def pg_import(db_id: int, request: Request, file: UploadFile = File(...),
              db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Sustituye el contenido de la base por un volcado SQL (.sql, .sql.gz o
    .sql.zst). Se carga en una base temporal y conectado como el dueño; si el
    volcado falla, la base actual queda intacta (pg_clients.restore_from_argv)."""
    import os
    import tempfile
    from scripts import pg_clients
    from api.utils.security_audit import log_audit
    _require_enabled()
    r = _get_managed(db_id, db, current_user)
    name = (file.filename or "").lower()
    if name.endswith(".sql.zst"):
        suffix, decomp = ".sql.zst", ["zstd", "-dc"]
    elif name.endswith(".sql.gz"):
        suffix, decomp = ".sql.gz", ["gzip", "-dc"]
    elif name.endswith(".sql"):
        suffix, decomp = ".sql", ["cat"]
    else:
        raise HTTPException(status_code=400, detail="El archivo debe ser .sql, .sql.gz o .sql.zst")
    try:
        from api.utils.upload_tmp import UPLOAD_TMP_DIR
        tmp_dir = UPLOAD_TMP_DIR if os.path.isdir(UPLOAD_TMP_DIR) else None
    except Exception:
        tmp_dir = None
    fd, path = tempfile.mkstemp(prefix="pgimport-", suffix=suffix, dir=tmp_dir)
    try:
        size = 0
        with os.fdopen(fd, "wb") as out:
            while True:
                chunk = file.file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > IMPORT_MAX_BYTES:
                    raise HTTPException(status_code=413, detail="El volcado supera 1 GB.")
                out.write(chunk)
        if size == 0:
            raise HTTPException(status_code=400, detail="El archivo está vacío.")
        try:
            pg_clients.restore_from_argv(r.db_name, decomp + [path])
        except pg_clients.PgError as e:
            log_audit(db, user=current_user, category="pgsql", action="import", target=r.db_name,
                      request=request, success=False, error=str(e)[:500])
            raise HTTPException(status_code=422, detail=str(e))
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    log_audit(db, user=current_user, category="pgsql", action="import", target=r.db_name,
              after={"file": file.filename, "bytes": size}, request=request, success=True)
    return {"status": "success", "message": f"Volcado importado en {r.db_name}."}


def _set_suspended(db_id: int, suspended: bool, request: Request, db: Session, user: User):
    from scripts import pg_clients
    from api.utils.security_audit import log_audit
    _require_enabled()
    r = _get_managed(db_id, db, user)
    # Suspender es una medida del admin/reseller sobre el cliente, no del cliente.
    if r.user_id == user.id and not user.is_admin:
        raise HTTPException(status_code=403, detail="No puedes suspender tu propia base de datos.")
    try:
        pg_clients.set_login(r.db_user, not suspended)
    except pg_clients.PgError as e:
        raise HTTPException(status_code=500, detail=str(e))
    r.is_suspended = suspended
    db.commit()
    log_audit(db, user=user, category="pgsql", action="suspend" if suspended else "unsuspend",
              target=r.db_name, request=request, success=True)
    return {"status": "success", "data": _row(r)}


@router.post("/pg-databases/{db_id}/suspend")
def pg_suspend(db_id: int, request: Request, db: Session = Depends(get_db),
               current_user: User = Depends(get_current_user)):
    return _set_suspended(db_id, True, request, db, current_user)


@router.post("/pg-databases/{db_id}/unsuspend")
def pg_unsuspend(db_id: int, request: Request, db: Session = Depends(get_db),
                 current_user: User = Depends(get_current_user)):
    return _set_suspended(db_id, False, request, db, current_user)


@router.delete("/pg-databases/{db_id}")
def pg_delete(db_id: int, request: Request, db: Session = Depends(get_db),
              current_user: User = Depends(get_current_user)):
    from scripts import pg_clients
    from api.utils.security_audit import log_audit
    _require_enabled()
    r = _get_managed(db_id, db, current_user)
    name = r.db_name
    had_remote = db.query(ClientPgRemoteHost).filter(ClientPgRemoteHost.database_id == r.id).count() > 0
    try:
        pg_clients.drop_database(r.db_name, r.db_user)
    except pg_clients.PgError as e:
        raise HTTPException(status_code=500, detail=f"No se pudo borrar en PostgreSQL: {e}")
    db.query(ClientPgRemoteHost).filter(ClientPgRemoteHost.database_id == r.id).delete()
    db.delete(r)
    db.commit()
    if had_remote:      # cerrar su acceso remoto (pg_hba + cortafuegos)
        try:
            pg_clients.sync_remote()
        except pg_clients.PgError as e:
            logger.warning(f"Acceso remoto tras borrar {name}: {e}")
    log_audit(db, user=current_user, category="pgsql", action="delete", target=name,
              request=request, success=True)
    return {"status": "success", "message": f"Base de datos {name} eliminada."}


# ── Acceso remoto (lista de IPs por base) ────────────────────────────────────
class PgRemoteHostIn(BaseModel):
    ip: str = Field(..., max_length=45)


def _public_ip(db: Session) -> Optional[str]:
    try:
        from api.routes.dns import _get_server_ipv4
        return _get_server_ipv4(db)
    except Exception:
        return None


@router.get("/pg-databases/{db_id}/remote-hosts")
def pg_remote_list(db_id: int, db: Session = Depends(get_db),
                   current_user: User = Depends(get_current_user)):
    from scripts import pg_clients
    _require_enabled()
    r = _get_managed(db_id, db, current_user)
    hosts = (db.query(ClientPgRemoteHost).filter(ClientPgRemoteHost.database_id == r.id)
               .order_by(ClientPgRemoteHost.ip).all())
    return {"status": "success", "data": {
        "hosts": [{"ip": h.ip, "created_at": h.created_at.isoformat() if h.created_at else None} for h in hosts],
        "connection": {"host": _public_ip(db), "port": pg_clients.port(), "database": r.db_name,
                       "user": r.db_user, "sslmode": "require"},
    }}


@router.post("/pg-databases/{db_id}/remote-hosts")
def pg_remote_add(db_id: int, payload: PgRemoteHostIn, request: Request, db: Session = Depends(get_db),
                  current_user: User = Depends(get_current_user)):
    """Autoriza una IP concreta a conectar desde fuera a ESTA base con SU
    usuario, siempre cifrado. Doble capa: pg_hba (base + rol + IP) y cortafuegos.
    Si algo falla al aplicarlo, se deshace."""
    from scripts import pg_clients
    from api.routes.databases import _validate_remote_ip
    from api.utils.security_audit import log_audit
    _require_enabled()
    r = _get_managed(db_id, db, current_user)
    ip = _validate_remote_ip(payload.ip)       # una IPv4 concreta: ni rangos ni «todas»
    if db.query(ClientPgRemoteHost).filter(ClientPgRemoteHost.database_id == r.id,
                                           ClientPgRemoteHost.ip == ip).first():
        raise HTTPException(status_code=409, detail="Esa IP ya está autorizada.")
    if db.query(ClientPgRemoteHost).filter(ClientPgRemoteHost.database_id == r.id).count() >= 10:
        raise HTTPException(status_code=400, detail="Máximo 10 IPs por base de datos.")
    row = ClientPgRemoteHost(database_id=r.id, ip=ip)
    db.add(row)
    db.commit()
    try:
        pg_clients.sync_remote()
    except Exception as e:
        db.delete(row)
        db.commit()
        try:
            pg_clients.sync_remote()
        except Exception:
            pass
        log_audit(db, user=current_user, category="pgsql", action="remote-add", target=f"{r.db_name} {ip}",
                  request=request, success=False, error=str(e)[:500])
        raise HTTPException(status_code=500, detail=f"No se pudo activar el acceso remoto: {e}")
    log_audit(db, user=current_user, category="pgsql", action="remote-add", target=f"{r.db_name} {ip}",
              request=request, success=True)
    return {"status": "success", "message": f"IP {ip} autorizada para {r.db_name}."}


@router.delete("/pg-databases/{db_id}/remote-hosts/{ip}")
def pg_remote_remove(db_id: int, ip: str, request: Request, db: Session = Depends(get_db),
                     current_user: User = Depends(get_current_user)):
    from scripts import pg_clients
    from api.utils.security_audit import log_audit
    _require_enabled()
    r = _get_managed(db_id, db, current_user)
    row = db.query(ClientPgRemoteHost).filter(ClientPgRemoteHost.database_id == r.id,
                                              ClientPgRemoteHost.ip == ip).first()
    if not row:
        raise HTTPException(status_code=404, detail="Esa IP no estaba autorizada.")
    db.delete(row)
    db.commit()
    try:
        pg_clients.sync_remote()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"IP quitada del panel, pero falló al aplicarlo: {e}")
    log_audit(db, user=current_user, category="pgsql", action="remote-remove", target=f"{r.db_name} {ip}",
              request=request, success=True)
    return {"status": "success", "message": f"IP {ip} revocada."}


# ── Explorador: ver tablas y ejecutar consultas ──────────────────────────────
# Sustituye a una herramienta web tipo phpMyAdmin sin instalar nada: todo pasa
# por la sesión del panel y se ejecuta como el rol dueño (pg_clients.run_query).
class PgQueryIn(BaseModel):
    sql: str = Field(..., max_length=100_000)


def _explorer_ctx(db_id: int, db: Session, user: User) -> ClientPgDatabase:
    _require_enabled()
    return _get_managed(db_id, db, user)


@router.get("/pg-databases/{db_id}/tables")
def pg_tables(db_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    from scripts import pg_clients
    r = _explorer_ctx(db_id, db, current_user)
    try:
        return {"status": "success", "data": pg_clients.list_tables(r.db_name, r.db_user)}
    except pg_clients.PgError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.get("/pg-databases/{db_id}/tables/rows")
def pg_table_rows(db_id: int, table: str, schema: str = "public", offset: int = 0, limit: int = 100,
                  db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    from scripts import pg_clients
    r = _explorer_ctx(db_id, db, current_user)
    try:
        return {"status": "success", "data": pg_clients.table_rows(r.db_name, r.db_user, schema, table, offset, limit)}
    except pg_clients.PgError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.post("/pg-databases/{db_id}/query")
def pg_query(db_id: int, payload: PgQueryIn, request: Request, db: Session = Depends(get_db),
             current_user: User = Depends(get_current_user)):
    """Ejecuta SQL en la base como su usuario dueño. Los cambios son reales."""
    from scripts import pg_clients
    from api.utils.security_audit import log_audit
    r = _explorer_ctx(db_id, db, current_user)
    try:
        res = pg_clients.run_query(r.db_name, r.db_user, payload.sql)
    except pg_clients.PgError as e:
        raise HTTPException(status_code=422, detail=str(e))
    # Rastro de lo ejecutado (sin resultados). Una orden con contraseña no se guarda.
    low = payload.sql.lower()
    shown = "[consulta con contraseña omitida]" if "password" in low else " ".join(payload.sql.split())[:400]
    log_audit(db, user=current_user, category="pgsql-sql", action="query", target=r.db_name,
              after={"sql": shown, "status": res.get("status"), "rows": res.get("row_count")},
              request=request, success=not res.get("error"), error=(res.get("error") or None))
    return {"status": "success", "data": res}
