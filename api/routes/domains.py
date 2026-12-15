"""
Rutas API para gestión de dominios
"""

import json
import os
import socket
from typing import Optional, List
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, status, Query, Request, BackgroundTasks
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field as _Field
from starlette.background import BackgroundTask
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from api.models.database import get_db
from api.models.models_user import User
from api.models.models_domain import Domain
from api.schemas.domain_schemas import DomainCreate, DomainUpdate, DomainResponse
from api.dependencies import require_admin, require_auth
from api.utils.scope import managed_user_ids, can_manage_owner
from scripts.domain_manager import DomainManager
from scripts.domain_suspend_manager import DomainSuspendManager
from scripts.utils import get_domain_root

router = APIRouter()


def _get_owned_domain(domain_id: int, db: Session, current_user: User) -> Domain:
    """
    Carga un dominio verificando que el usuario actual tiene acceso a él.
    Evita IDOR: admin ve todos; reseller ve los de sus clientes (parent_id);
    usuario normal solo los suyos. Devuelve 404 si no existe o no es accesible
    (404, no 403, para no revelar la existencia de dominios ajenos).
    """
    _dom = db.query(Domain).filter(Domain.id == domain_id).first()
    if not _dom:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Dominio no encontrado")

    if can_manage_owner(db, current_user, _dom.user_id):
        return _dom

    # No accesible → 404 (no filtramos existencia de dominios de otros)
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Dominio no encontrado")


def _fpm_tuning_of(domain) -> dict:
    """Parsea el JSON de tuning FPM de un dominio. {} si no tiene (= preset medium)."""
    import json
    raw = getattr(domain, "fpm_pool_overrides", None)
    if not raw:
        return {}
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else {}
    except (ValueError, TypeError):
        return {}


def _apply_builtin_template(domain, slug: str, owner, db: Session):
    """Aplica una plantilla web builtin (por slug) a un dominio y commitea."""
    from api.models.models_template import WebTemplate
    from scripts.template_manager import TemplateManager

    tpl = db.query(WebTemplate).filter(WebTemplate.slug == slug).first()
    if not tpl:
        raise RuntimeError(f"Plantilla '{slug}' no encontrada")
    res = TemplateManager().apply_template(
        domain_row=domain, template_row=tpl, username=owner.username,
    )
    if res.get("status") != "success":
        raise RuntimeError(res.get("error") or "fallo aplicando plantilla")
    db.commit()
    return res


def _get_reserved_domains():
    """Dominios reservados que no se pueden registrar como dominios web"""
    reserved = {"localhost", "localhost.localdomain"}
    try:
        fqdn = socket.getfqdn()
        hostname = socket.gethostname()
        if fqdn:
            reserved.add(fqdn.lower())
        if hostname:
            reserved.add(hostname.lower())
    except Exception:
        pass
    return reserved


@router.post("/domains", response_model=DomainResponse, status_code=status.HTTP_201_CREATED)
def create_domain(
    domain: DomainCreate,
    current_user: User = Depends(require_auth),
    db: Session = Depends(get_db)
):
    """Crear un nuevo dominio"""
    domain_manager = DomainManager()

    # Protección: no permitir el hostname del servidor como dominio web
    reserved = _get_reserved_domains()
    if domain.domain_name.lower() in reserved:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"'{domain.domain_name}' es el hostname del servidor y no puede usarse como dominio web"
        )

    try:
        # Seguridad: el propietario lo resuelve la política común (como BD y
        # correo). Antes se cogía domain.user_id del body SIN mirar quién pedía:
        # cualquier cliente podía crear dominios en la cuenta de otro cliente.
        #   - usuario normal → siempre él mismo (se ignora el user_id del body);
        #   - reseller → él o sus clientes; admin → cualquier cliente.
        from api.utils.validators import validate_owner_assignment, OwnerAssignmentError
        requested = db.query(User).filter(User.id == domain.user_id).first() if domain.user_id else None
        try:
            owner_id = validate_owner_assignment(
                actor_role=getattr(current_user, "role", None),
                actor_id=current_user.id,
                actor_is_admin=bool(current_user.is_admin),
                requested_user_id=domain.user_id,
                owner_exists=requested is not None,
                owner_is_admin=bool(requested.is_admin) if requested else False,
                owner_parent_id=getattr(requested, "parent_id", None) if requested else None,
                resource_label="el dominio",
            )
        except OwnerAssignmentError as e:
            raise HTTPException(status_code=e.status_code, detail=str(e))
        user = current_user if owner_id == current_user.id else requested
        domain.user_id = owner_id

        # Seguridad: separación administración / hosting. Un administrador NO
        # puede ser propietario de dominios — su cuenta corre como root del
        # sistema y alojar sitios (PHP, CMS, plugins) bajo ella ampliaría la
        # superficie de ataque. Los dominios deben pertenecer a cuentas cliente.
        if user.role == "admin" or user.is_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "Un administrador no puede ser propietario de dominios. "
                    "Asigna el dominio a una cuenta de cliente."
                ),
            )

        # Validar límite de dominios del usuario (0 = sin límite)
        if user.domains_limit and user.domains_limit > 0:
            current_count = db.query(Domain).filter(Domain.user_id == user.id).count()
            if current_count >= user.domains_limit:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=(
                        f"Límite de dominios alcanzado ({current_count}/{user.domains_limit}). "
                        f"Elimina un dominio o sube el plan del usuario."
                    ),
                )

        # Dominio "solo correo/DNS": NO se crea hosting web (vhost, pool PHP,
        # estructura de directorios). Su registro A apunta a otro servidor; aquí
        # solo se aloja correo y/o zona DNS. Para el resto del flujo se comporta
        # como un dominio normal, pero sin tocar el webserver.
        mail_dns_only = bool(getattr(domain, "mail_dns_only", False))

        # IPv6 elegida en el alta: validar ANTES de crear nada (rango del
        # servidor, no la principal, libre). Se pone en la interfaz tras el alta.
        new_ipv6 = getattr(domain, "ipv6", None) or None
        if new_ipv6 and not mail_dns_only:
            from api.routes.ipv6 import _validate_assignable
            _validate_assignable(db, Domain(id=-1, domain_name=domain.domain_name), new_ipv6)

        # Create domain in system (Nginx, directories, etc) — salvo solo-correo/DNS
        if not mail_dns_only:
            domain_manager.create_domain(
                user.username,
                domain.domain_name,
                domain.php_version or "8.2"
            )

        # Autorellenar IPv4 con la IP principal del servidor si no se especificó
        ipv4_assigned = getattr(domain, 'ipv4', None)
        if not ipv4_assigned:
            try:
                from api.models.models_settings import Settings as _Settings
                _s = db.query(_Settings).filter(_Settings.id == 1).first()
                ipv4_assigned = (_s.server_ipv4 or None) if _s else None
            except Exception:
                ipv4_assigned = None

        # ¿Es en realidad un SUBDOMINIO? Lo es si su zona padre ya está en el
        # panel (gestion.zococoria.es y existe la zona zococoria.es). Se puede
        # forzar con domain.is_subdomain, pero por defecto se autodetecta.
        from api.routes.dns import find_parent_zone
        parent_zone = find_parent_zone(db, domain.domain_name)
        is_subdomain = bool(getattr(domain, "is_subdomain", False)) or parent_zone is not None
        parent_name = parent_zone.domain_name if parent_zone else None

        db_domain = Domain(
            user_id=domain.user_id,
            domain_name=domain.domain_name,
            php_version=domain.php_version or "8.2",
            # Un dominio solo-correo/DNS no tiene web → public_html vacío.
            public_html=("" if mail_dns_only
                         else f"/home/{user.username}/web/{domain.domain_name}/public_html"),
            ipv4=ipv4_assigned,
            ipv6=getattr(domain, 'ipv6', None) or None,
            is_subdomain=is_subdomain,
            parent_domain=parent_name,
            mail_dns_only=mail_dns_only,
            # Un subdominio no tiene variante www → sin redirección canónica.
            canonical_domain="none" if is_subdomain else "www",
        )
        db.add(db_domain)
        db.commit()
        db.refresh(db_domain)

        # IPv6 del alta: ponerla en la interfaz (antes solo se guardaba en BD y se
        # publicaba el AAAA, pero la IP no existía en el servidor → el dominio no
        # respondía por IPv6). Mismo camino que al editar.
        if db_domain.ipv6 and not mail_dns_only:
            try:
                from scripts.ipv6_manager import IPv6Manager as _IPv6Mgr
                from api.models.models_settings import Settings as _Settings
                _s = db.query(_Settings).filter(_Settings.id == 1).first()
                _iface = (_s.network_interface or "eth0") if _s else "eth0"
                _prefix = _s.ipv6_range.split("/")[1] if _s and _s.ipv6_range and "/" in _s.ipv6_range else "64"
                _IPv6Mgr().assign_ipv6(_iface, f"{db_domain.ipv6}/{_prefix}")
            except Exception as _e:
                import logging as _logging
                _logging.getLogger(__name__).warning(
                    f"{db_domain.domain_name}: no se pudo poner la IPv6 {db_domain.ipv6} en la interfaz: {_e}")

        # Crear zona DNS automáticamente si se solicitó
        if domain.dns_enabled:
            try:
                from api.models.models_dns import DnsZone, DnsRecord
                from api.models.models_settings import Settings
                from api.routes.dns import (_build_template_records, _get_server_ipv4,
                                            apply_subdomain_dns)
                from scripts.dns_manager import DNSManager, get_panel_nameservers

                # Subdominio con padre en el panel → registro A/AAAA en la zona
                # padre (no zona separada). Si apply devuelve 'own', no había
                # padre gestionada y caemos a crear zona propia (como un dominio).
                handled_as_sub = False
                if is_subdomain and parent_name:
                    res = apply_subdomain_dns(db, domain.domain_name,
                                              ipv4=ipv4_assigned,
                                              ipv6=getattr(domain, "ipv6", None) or None)
                    handled_as_sub = (res == "parent")
                    if not handled_as_sub:
                        # La padre dejó de estar gestionada entre medias: lo
                        # tratamos como dominio normal (zona propia).
                        db_domain.is_subdomain = False
                        db_domain.parent_domain = None
                        db.commit()

                existing_zone = db.query(DnsZone).filter(
                    DnsZone.domain_name == domain.domain_name
                ).first()

                if not handled_as_sub and not existing_zone:
                    ipv4 = _get_server_ipv4(db)
                    # Nameservers reales del panel (settings → cluster → placeholder).
                    # Sin esto la zona nace con el placeholder ns1/ns2.svqpanel.local
                    # y NO propaga: el registrador delega en los NS de verdad pero la
                    # zona se declara autoritativa para un TLD .local inexistente.
                    ns1, ns2 = get_panel_nameservers(db)
                    try:
                        dns_mgr = DNSManager()
                        serial = dns_mgr.create_zone(domain.domain_name, ipv4=ipv4, ns1=ns1)
                    except PermissionError:
                        from scripts.dns_manager import next_serial
                        serial = next_serial()

                    # ip_address: necesario para que la lista de zonas muestre la
                    # IP (si no, sale "—"). Coherente con el endpoint create_zone.
                    zone = DnsZone(domain_name=domain.domain_name, serial=serial,
                                   ip_address=ipv4, soa_ns=ns1)
                    db.add(zone)
                    db.commit()
                    db.refresh(zone)

                    default_records = _build_template_records(domain.domain_name, ipv4,
                                                             ns1=ns1, ns2=ns2)
                    for r in default_records:
                        db.add(DnsRecord(zone_id=zone.id, **r))
                    db.commit()

                    # Publicar la zona: al CLUSTER si lo hay (ns1 → ns2), si no
                    # al BIND local. Antes aquí solo se recargaba el BIND local,
                    # así que con cluster la zona nunca llegaba a los NS
                    # públicos y el dominio no resolvía (REFUSED en nssvq1/2,
                    # SERVFAIL en los resolvers: liberadictsevilla.es, .223).
                    from api.routes.dns import _sync_zone_to_bind
                    try:
                        _sync_zone_to_bind(zone, db)
                    except PermissionError:
                        pass
            except Exception as e:
                # DNS no bloquea la creación del dominio, pero que quede rastro:
                # un fallo aquí deja el dominio sin resolver.
                import logging as _logging
                _logging.getLogger(__name__).error(
                    f"{domain.domain_name}: no se pudo crear/publicar su zona DNS: {e}")

        # Crear dominio de correo si se solicitó y el módulo está activo
        if domain.mail_enabled:
            import os
            if os.getenv("MAIL_ENABLED", "false").lower() == "true":
                try:
                    from api.models.models_mail import MailDomain
                    from scripts.mail_manager import MailManager
                    existing_mail = db.query(MailDomain).filter(
                        MailDomain.domain_name == domain.domain_name
                    ).first()
                    if not existing_mail:
                        mail_domain = MailDomain(
                            user_id=domain.user_id,
                            domain_id=db_domain.id,
                            domain_name=domain.domain_name,
                        )
                        db.add(mail_domain)
                        db.commit()
                        try:
                            MailManager().create_mail_domain(domain.domain_name, user.username)
                        except PermissionError:
                            pass
                except Exception:
                    pass  # Correo no bloquea la creación del dominio

        # Aplicar el límite de correo NO autenticado (PHP/web) al usuario del
        # nuevo dominio: así un sitio hackeado no puede enviar sin tope aunque el
        # dominio no tenga correo configurado. Tolerante a fallos (dev/sin root).
        try:
            from api.routes.mail import _rebuild_rspamd
            _rebuild_rspamd(db)
        except Exception:
            pass

        # Subdominio de un dominio con certificado wildcard: nace ya con HTTPS
        # (lo cubre *.dominio, no hay nada que emitir). Si no valida, sigue en HTTP.
        if db_domain.is_subdomain and not mail_dns_only:
            try:
                from scripts.ssl_paths import inherited_from
                if inherited_from(db_domain.domain_name):
                    db_domain.ssl_enabled = True
                    db_domain.force_https = True
                    db.commit()
                    try:
                        _regenerate_from_domain(db_domain, db)
                    except Exception:
                        db_domain.ssl_enabled = False
                        db_domain.force_https = False
                        db.commit()
                        _regenerate_from_domain(db_domain, db)
            except Exception as _e:
                import logging as _logging
                _logging.getLogger(__name__).warning(
                    f"{db_domain.domain_name}: no se pudo activar el HTTPS heredado del wildcard: {_e}")

        # Liberar memoria de subprocesos (nginx, PHP-FPM, chown...) retenida
        # temporalmente por Python. Sin esto, el spike de ~800MB al crear un
        # dominio puede persistir hasta el siguiente GC automático.
        import gc; gc.collect()
        return db_domain
    except HTTPException:
        raise
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="El dominio ya existe"
        )
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al crear dominio: {str(e)}"
        )


@router.get("/domains", response_model=list[DomainResponse])
def list_domains(
    user_id: int = Query(None),
    skip: int = 0,
    limit: int = 1000,
    current_user: User = Depends(require_auth),
    db: Session = Depends(get_db)
):
    """Listar dominios según el rol del usuario"""
    try:
        query = db.query(Domain)

        # Filtrar según el rol (alcance común: admin todo; reseller él + sus
        # clientes; usuario solo lo suyo). ?user_id= acota a una cuenta concreta,
        # siempre dentro de ese alcance.
        ids = managed_user_ids(db, current_user)
        if ids is not None:
            query = query.filter(Domain.user_id.in_(ids))
        if user_id is not None:
            if ids is not None and user_id not in ids:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                                    detail="Usuario no encontrado")
            if not db.query(User.id).filter(User.id == user_id).first():
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                                    detail="Usuario no encontrado")
            query = query.filter(Domain.user_id == user_id)

        domains = query.order_by(Domain.domain_name).offset(skip).limit(limit).all()
        return domains
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e)
        )


@router.get("/domains/wp-protection-overview")
def get_wp_protection_overview(
    current_user: User = Depends(require_admin),
    db:           Session = Depends(get_db),
):
    """
    Vista admin: TODOS los dominios del servidor con su estado de protección
    WordPress + los hits de ataque CACHEADOS en BD (los refresca un cron cada 3h,
    ventana 24h). Lee solo de BD → instantáneo, no escanea los access.log en vivo.
    Solo admin.
    """
    from scripts.wp_attack_detector import DEFAULT_THRESHOLD

    domains = db.query(Domain).filter(Domain.is_active == True).all()  # noqa: E712
    user_ids = {d.user_id for d in domains}
    users = {u.id: u.username for u in db.query(User).filter(User.id.in_(user_ids)).all()} if user_ids else {}

    rows = []
    last_check = None
    for d in domains:
        xh = int(d.wp_xmlrpc_hits or 0)
        wh = int(d.wp_wplogin_hits or 0)
        # "bajo ataque" = supera el umbral en un vector que NO está ya mitigado.
        sx = (xh >= DEFAULT_THRESHOLD) and not d.xmlrpc_blocked
        sl = (wh >= DEFAULT_THRESHOLD) and (d.wp_login_ratelimit or 0) == 0
        targets = (["xmlrpc"] if sx else []) + (["wp-login"] if sl else [])
        if d.wp_attack_checked_at and (last_check is None or d.wp_attack_checked_at > last_check):
            last_check = d.wp_attack_checked_at
        rows.append({
            "domain_id":          d.id,
            "domain":             d.domain_name,
            "owner":              users.get(d.user_id, ""),
            "xmlrpc_blocked":     bool(d.xmlrpc_blocked),
            "wp_login_ratelimit": int(d.wp_login_ratelimit or 0),
            "xmlrpc_hits":        xh,
            "wplogin_hits":       wh,
            "under_attack":       bool(sx or sl),
            "targets":            targets,
        })
    rows.sort(key=lambda r: (not r["under_attack"],
                             -(r["xmlrpc_hits"] + r["wplogin_hits"]),
                             r["domain"]))  # ataques arriba, luego más hits
    return {
        "domains":    rows,
        "threshold":  DEFAULT_THRESHOLD,
        "checked_at": last_check.isoformat() if last_check else None,
    }


@router.get("/domains/wp-attack-alerts")
def get_wp_attack_alerts(
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """
    Avisos para el dashboard: dominios del usuario que están recibiendo un ataque
    de fuerza bruta a WordPress (xmlrpc/wp-login) y NO tienen aún la protección
    activada. El frontend muestra un banner con botón para activarla.

    Solo reporta dominios DESPROTEGIDOS bajo ataque (los ya protegidos no generan
    aviso, aunque sigan recibiendo el ataque: ya está mitigado).

    OJO: este endpoint debe declararse ANTES de GET /domains/{domain_id}, o
    FastAPI intentaría parsear "wp-attack-alerts" como domain_id (int) → 422.
    """
    from concurrent.futures import ThreadPoolExecutor
    from scripts.wp_attack_detector import analyze_domain

    # Dominios accesibles según rol (mismo criterio que list_domains).
    q = db.query(Domain).filter(Domain.is_active == True)  # noqa: E712
    _ids = managed_user_ids(db, current_user)
    if _ids is not None:
        q = q.filter(Domain.user_id.in_(_ids))
    domains = q.all()

    # Mapa user_id → username (una consulta) para construir la ruta del log.
    user_ids = {d.user_id for d in domains}
    users = {u.id: u.username for u in db.query(User).filter(User.id.in_(user_ids)).all()} if user_ids else {}

    # Solo analizamos los que aún NO están totalmente protegidos (si ya bloqueó
    # xmlrpc y tiene rate-limit, no hay nada que avisar).
    candidates = [
        d for d in domains
        if not (d.xmlrpc_blocked and (d.wp_login_ratelimit or 0) > 0)
        and users.get(d.user_id)
    ]

    def _check(d):
        res = analyze_domain(users[d.user_id], d.domain_name)
        if not res["under_attack"]:
            return None
        # No avisar de un vector que ya está mitigado en este dominio.
        targets = []
        if "xmlrpc" in res["attack_targets"] and not d.xmlrpc_blocked:
            targets.append("xmlrpc")
        if "wp-login" in res["attack_targets"] and (d.wp_login_ratelimit or 0) == 0:
            targets.append("wp-login")
        if not targets:
            return None
        return {
            "domain_id":   d.id,
            "domain":      d.domain_name,
            "xmlrpc_hits": res["xmlrpc_hits"],
            "wplogin_hits": res["wplogin_hits"],
            "window_min":  res["window_min"],
            "targets":     targets,
        }

    alerts = []
    if candidates:
        with ThreadPoolExecutor(max_workers=min(8, len(candidates))) as ex:
            for r in ex.map(_check, candidates):
                if r:
                    alerts.append(r)

    return {"alerts": alerts}


@router.get("/domains/{domain_id}", response_model=DomainResponse)
def get_domain(
    domain_id: int,
    current_user: User = Depends(require_auth),
    db: Session = Depends(get_db)
):
    """Obtener un dominio por ID"""
    try:
        domain = _get_owned_domain(domain_id, db, current_user)
        if not domain:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Dominio no encontrado"
            )
        # IP compartida del servidor, para que la ficha muestre la IP real por la
        # que responde un dominio sin IPv4 dedicada (ipv4 NULL). No se persiste.
        if not domain.ipv4:
            try:
                from api.routes.dns import _get_server_ipv4
                domain.server_ipv4 = _get_server_ipv4(db) or None
            except Exception:
                domain.server_ipv4 = None
        return domain
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e)
        )


@router.put("/domains/{domain_id}", response_model=DomainResponse)
def update_domain(
    domain_id: int,
    domain_update: DomainUpdate,
    current_user: User = Depends(require_auth),
    db: Session = Depends(get_db)
):
    """Actualizar un dominio"""
    domain_manager = DomainManager()

    try:
        db_domain = _get_owned_domain(domain_id, db, current_user)
        if not db_domain:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Dominio no encontrado"
            )

        # Un dominio solo-correo/DNS no tiene web → no se le cambia PHP/vhost.
        if getattr(db_domain, "mail_dns_only", False) and domain_update.php_version is not None \
                and domain_update.php_version != db_domain.php_version:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Este dominio es solo correo/DNS (sin web): no tiene PHP que cambiar.",
            )

        php_changed = False
        if domain_update.php_version is not None and domain_update.php_version != db_domain.php_version:
            # Change PHP version in system
            domain_manager.change_php_version(db_domain.domain_name, domain_update.php_version)
            db_domain.php_version = domain_update.php_version
            php_changed = True

            # Recrear SIEMPRE el pool dedicado en la nueva versión (todos los
            # dominios tienen pool con el bloque de seguridad). write_pool hace
            # remove_pool(except_version) → migra de versión. El socket no cambia
            # de ruta, así que el vhost no necesita tocarse para el socket.
            import json
            from scripts import php_ini_manager as phpini
            owner = db.query(User).filter(User.id == db_domain.user_id).first()
            try:
                overrides = json.loads(db_domain.php_ini_overrides) if db_domain.php_ini_overrides else {}
            except (ValueError, TypeError):
                overrides = {}
            if owner:
                phpini.write_pool(db_domain.domain_name, db_domain.php_version,
                                  owner.username, overrides,
                                  relax_hardening=db_domain.php_hardening_relaxed or False,
                                  fpm_tuning=_fpm_tuning_of(db_domain))

        if domain_update.is_active is not None:
            db_domain.is_active = domain_update.is_active

        ipv4_changed = False
        old_ipv4 = db_domain.ipv4
        if 'ipv4' in domain_update.model_fields_set:
            new_ipv4 = domain_update.ipv4 or None
            if new_ipv4 != db_domain.ipv4:
                db_domain.ipv4 = new_ipv4
                ipv4_changed = True

        ipv6_changed = False
        if 'ipv6' in domain_update.model_fields_set:
            new_ipv6 = domain_update.ipv6 or None
            if new_ipv6 != db_domain.ipv6:
                if new_ipv6:
                    # Mismo control que POST /domains/{id}/ipv6: del rango del
                    # servidor, no la principal y libre (se pone en la interfaz).
                    from api.routes.ipv6 import _validate_assignable
                    _validate_assignable(db, db_domain, new_ipv6)
                db_domain.ipv6 = new_ipv6
                ipv6_changed = True

        # Redirección y docroot personalizado (Fase 16)
        # Se aceptan strings vacíos para "borrar" el valor
        redir_changed   = False
        docroot_changed = False
        if 'redirect_to' in domain_update.model_fields_set:
            new_redir = domain_update.redirect_to or None
            if new_redir != db_domain.redirect_to:
                db_domain.redirect_to = new_redir
                redir_changed = True
        if 'custom_docroot' in domain_update.model_fields_set:
            new_docroot = domain_update.custom_docroot or None
            if new_docroot:
                # Solo dentro de /home/<DUEÑO del dominio>/web/ (ruta real, sin
                # symlinks que salgan). Antes valía cualquier ruta absoluta: un
                # cliente podía servir la carpeta de otro cliente o /etc vía nginx.
                from scripts.utils import validate_custom_docroot
                _owner = db.query(User).filter(User.id == db_domain.user_id).first()
                if not _owner:
                    raise HTTPException(status_code=409, detail="El dominio no tiene propietario")
                try:
                    new_docroot = validate_custom_docroot(new_docroot, _owner.username)
                except ValueError as e:
                    raise HTTPException(status_code=400, detail=str(e))
            if new_docroot != db_domain.custom_docroot:
                db_domain.custom_docroot = new_docroot
                docroot_changed = True

        # Modo solo-lectura HTTP
        readonly_changed = False
        if domain_update.readonly_mode_enabled is not None:
            if domain_update.readonly_mode_enabled != db_domain.readonly_mode_enabled:
                db_domain.readonly_mode_enabled = domain_update.readonly_mode_enabled
                readonly_changed = True
        if 'allowed_mutation_ips' in domain_update.model_fields_set:
            new_ips = domain_update.allowed_mutation_ips or None
            if new_ips != db_domain.allowed_mutation_ips:
                db_domain.allowed_mutation_ips = new_ips
                readonly_changed = True

        # Headers de seguridad HTTP
        sec_headers_changed = False
        if domain_update.security_headers_enabled is not None:
            if domain_update.security_headers_enabled != db_domain.security_headers_enabled:
                db_domain.security_headers_enabled = domain_update.security_headers_enabled
                sec_headers_changed = True

        # HTTP/3 (QUIC)
        http3_changed = False
        if domain_update.http3_enabled is not None:
            if domain_update.http3_enabled != db_domain.http3_enabled:
                db_domain.http3_enabled = domain_update.http3_enabled
                http3_changed = True

        db.commit()
        db.refresh(db_domain)

        # El open_basedir del pool incluye el custom_docroot (write_pool lo lee de
        # la BD, ya commiteada): sin reescribirlo, PHP no podría abrir la carpeta
        # nueva. Va DESPUÉS del commit aunque el cambio de PHP ya lo reescribiera
        # (ese write_pool corrió antes del commit y leyó el docroot viejo).
        if docroot_changed and not getattr(db_domain, "mail_dns_only", False):
            import json as _json
            from scripts import php_ini_manager as _phpini
            _own = db.query(User).filter(User.id == db_domain.user_id).first()
            try:
                _ovr = _json.loads(db_domain.php_ini_overrides) if db_domain.php_ini_overrides else {}
            except (ValueError, TypeError):
                _ovr = {}
            if _own and _phpini.has_pool(db_domain.domain_name):
                _phpini.write_pool(db_domain.domain_name, db_domain.php_version or "8.2",
                                   _own.username, _ovr,
                                   relax_hardening=db_domain.php_hardening_relaxed or False,
                                   fpm_tuning=_fpm_tuning_of(db_domain))

        # Si cambió el PHP y el dominio tiene el wp-cron optimizado, su CronJob
        # sigue con la versión vieja: si esa ya no cumple el mínimo de WordPress,
        # el wp-cron deja de ejecutarse EN SILENCIO (con DISABLE_WP_CRON=true
        # tampoco dispara por visitas).
        if php_changed:
            from scripts import wp_manager as _wpm
            _wpm.sync_wp_cron_php(db_domain, db)
            from scripts import laravel_manager as _lm
            _lm.sync_cron_php(db_domain, db)

        # Regenerar vhost si cambió algún parámetro que afecta a nginx. Los
        # dominios solo correo/DNS no tienen vhost → nunca se regenera.
        if (not getattr(db_domain, "mail_dns_only", False)) and \
           (redir_changed or docroot_changed or ipv4_changed or ipv6_changed or readonly_changed or sec_headers_changed or http3_changed):
            owner = db.query(User).filter(User.id == db_domain.user_id).first()
            if owner:
                try:
                    from scripts import php_ini_manager as phpini
                    # Todos los dominios tienen pool dedicado → usar su socket
                    php_sock = (phpini.pool_socket_path(db_domain.domain_name)
                                if phpini.has_pool(db_domain.domain_name) else None)
                    domain_manager.regenerate_vhost(
                        username=owner.username,
                        domain_name=db_domain.domain_name,
                        php_version=db_domain.php_version or "8.2",
                        ssl_enabled=db_domain.ssl_enabled or False,
                        ipv6=db_domain.ipv6,
                        fastcgi_cache_enabled=db_domain.fastcgi_cache_enabled or False,
                        fastcgi_cache_ttl_minutes=db_domain.fastcgi_cache_ttl_minutes or 60,
                        php_socket_override=php_sock,
                        template_nginx_extra=db_domain.template_nginx_extra,
                        custom_nginx_config=db_domain.custom_nginx_config,
                        custom_apache_config=db_domain.custom_apache_config,
                        redirect_to=db_domain.redirect_to,
                        custom_docroot=db_domain.custom_docroot,
                        ipv4=db_domain.ipv4,
                        force_https=db_domain.force_https or False,
                        hsts=db_domain.hsts_enabled or False,
                        rate_limit_enabled=db_domain.rate_limit_enabled or False,
                        rate_limit_rps=db_domain.rate_limit_rps or 10,
                        rate_limit_burst=db_domain.rate_limit_burst or 20,
                        readonly_mode_enabled=db_domain.readonly_mode_enabled or False,
                        allowed_mutation_ips=db_domain.allowed_mutation_ips,
                        blocked_user_agents=__import__('json').loads(db_domain.blocked_user_agents) if db_domain.blocked_user_agents else [],
                        security_headers_enabled=db_domain.security_headers_enabled or False,
                        http3_enabled=db_domain.http3_enabled or False,
                        canonical_domain=db_domain.canonical_domain or "www",
                    )
                except Exception as vhost_err:
                    import logging
                    logging.getLogger(__name__).warning(
                        f"regenerate_vhost falló para {db_domain.domain_name}: {vhost_err}"
                    )

        # Levantar/bajar la IPv6 en la interfaz de red cuando cambia
        if ipv6_changed:
            try:
                from scripts.ipv6_manager import IPv6Manager as _IPv6Mgr
                from api.models.models_settings import Settings as _Settings
                _s = db.query(_Settings).filter(_Settings.id == 1).first()
                _iface = (_s.network_interface or "eth0") if _s else "eth0"
                _mgr = _IPv6Mgr()
                if db_domain.ipv6:
                    # Añadir la nueva IP a la interfaz (idempotente si ya existe)
                    _prefix = _s.ipv6_range.split("/")[1] if _s and _s.ipv6_range and "/" in _s.ipv6_range else "64"
                    _mgr.assign_ipv6(_iface, f"{db_domain.ipv6}/{_prefix}")
                # Si la IP anterior existía y es distinta, quitarla
                # (no guardamos la anterior, así que solo quitamos si new=None)
                # La IP anterior ya no está en db_domain — la lógica de remove
                # queda en manos del usuario desde la pestaña IPv6 si lo necesita
            except Exception as _ipv6_err:
                import logging
                logging.getLogger(__name__).warning(
                    f"No se pudo configurar IPv6 en interfaz para {db_domain.domain_name}: {_ipv6_err}"
                )

        # Sincronizar la zona DNS al cambiar la IPv4 del dominio: los registros
        # A que apuntaban a la IP ANTIGUA pasan a la nueva (misma regla que el
        # importador: cualquier OTRA IP —correo externo, sip, oficina…— no se
        # toca). Con el vhost (arriba) y la IP de salida SMTP (abajo), el cambio
        # de IP queda automatizado de punta a punta (caso típico: asignar una
        # IP dedicada a un dominio ya creado).
        if ipv4_changed and old_ipv4 and db_domain.ipv4:
            try:
                from api.models.models_dns import DnsZone, DnsRecord
                from api.routes.dns import _sync_zone_to_bind, _bump_serial
                zone = db.query(DnsZone).filter(
                    DnsZone.domain_name == db_domain.domain_name).first()
                name_filter = None
                if not zone and getattr(db_domain, "parent_domain", None):
                    # Subdominio: sus A viven en la zona PADRE. Restringir por
                    # nombre para no tocar a los hermanos que compartan IP.
                    parent = db_domain.parent_domain
                    zone = db.query(DnsZone).filter(
                        DnsZone.domain_name == parent).first()
                    sub = db_domain.domain_name[: -(len(parent) + 1)]
                    name_filter = [sub, f"www.{sub}"]
                if zone:
                    q = db.query(DnsRecord).filter(
                        DnsRecord.zone_id == zone.id,
                        DnsRecord.record_type == "A",
                        DnsRecord.content == old_ipv4)
                    if name_filter:
                        q = q.filter(DnsRecord.name.in_(name_filter))
                    changed = q.update({DnsRecord.content: db_domain.ipv4},
                                       synchronize_session=False)
                    # SPF: el TXT v=spf1 lleva la IP incrustada (ip4:X.X.X.X) y
                    # este mismo cambio reconfigura la salida SMTP del dominio →
                    # el token con la IP antigua también se reescribe. (Solo en
                    # la zona propia; el SPF de un subdominio es de la padre.)
                    spf_changed = 0
                    if not name_filter:
                        token_old = f"ip4:{old_ipv4}"
                        token_new = f"ip4:{db_domain.ipv4}"
                        # LIKE en cualquier posición: los TXT importados de
                        # Hestia llevan las comillas DENTRO del contenido
                        # ("v=spf1 …"), así que un prefijo estricto no casa.
                        for rec in (db.query(DnsRecord)
                                    .filter(DnsRecord.zone_id == zone.id,
                                            DnsRecord.record_type == "TXT",
                                            DnsRecord.content.like("%v=spf1%"))
                                    .all()):
                            if token_old in rec.content:
                                rec.content = rec.content.replace(token_old, token_new)
                                spf_changed += 1
                    if changed or spf_changed:
                        if zone.ip_address == old_ipv4 and not name_filter:
                            zone.ip_address = db_domain.ipv4
                        zone.serial = _bump_serial(zone.serial)
                        db.commit()
                        _sync_zone_to_bind(zone, db)
            except Exception as dns_err:
                import logging
                logging.getLogger(__name__).warning(
                    f"sync DNS tras cambio de IPv4 de {db_domain.domain_name}: {dns_err}")

        # Actualizar IP de salida SMTP en Postfix si cambió la IPv4. Reaplicamos
        # según la preferencia del dominio (ipv4/ipv6), leyendo su MailDomain.
        if ipv4_changed:
            try:
                from scripts import mail_manager as mail_mod
                mm = mail_mod.MailManager()
                if mm.mail_available():
                    if db_domain.ipv4:
                        from api.models.models_mail import MailDomain
                        _md = db.query(MailDomain).filter(
                            MailDomain.domain_name == db_domain.domain_name).first()
                        if _md:
                            from api.routes.mail import _apply_domain_sender_ip
                            _apply_domain_sender_ip(_md, db)
                        else:
                            mm.set_domain_sender_ip(db_domain.domain_name, db_domain.ipv4)
                    else:
                        mm.remove_domain_sender_ip(db_domain.domain_name)
            except Exception as mail_err:
                import logging
                logging.getLogger(__name__).warning(
                    f"set_domain_sender_ip falló para {db_domain.domain_name}: {mail_err}"
                )

        return db_domain
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al actualizar dominio: {str(e)}"
        )


@router.delete("/domains/{domain_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_domain(
    domain_id: int,
    current_user: User = Depends(require_auth),
    db: Session = Depends(get_db)
):
    """Eliminar un dominio"""
    domain_manager = DomainManager()

    try:
        db_domain = _get_owned_domain(domain_id, db, current_user)
        if not db_domain:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Dominio no encontrado"
            )

        # Obtener username del propietario para borrar el directorio
        owner = db.query(User).filter(User.id == db_domain.user_id).first()
        username = owner.username if owner else None

        # Si tiene IPv6, quitarla de la interfaz de red antes de borrar, salvo
        # que la use otro dominio (un subdominio comparte la de su padre)
        if db_domain.ipv6:
            try:
                from scripts.ipv6_manager import release_ipv6_if_unused
                from api.models.models_settings import Settings
                settings = db.query(Settings).filter(Settings.id == 1).first()
                interface = (settings.network_interface if settings and settings.network_interface else "eth0")
                release_ipv6_if_unused(db, interface, db_domain.ipv6,
                                       exclude_domain_ids=[db_domain.id])
            except Exception as e:
                # No bloqueamos el borrado si falla quitar la IPv6
                print(f"Warning: no se pudo quitar IPv6 {db_domain.ipv6} de la interfaz: {e}")

        # Delete domain from system (nginx config + directorios) — salvo los
        # dominios solo-correo/DNS, que nunca tuvieron web (vhost/pool/dirs).
        if not getattr(db_domain, "mail_dns_only", False):
            domain_manager.delete_domain(db_domain.domain_name, username=username)
            # Limpiar pool PHP dedicado y zona de cache si existían
            try:
                from scripts import php_ini_manager as phpini
                from scripts.utils import remove_fastcgi_cache_zone
                phpini.remove_pool(db_domain.domain_name)
                remove_fastcgi_cache_zone(db_domain.domain_name)
            except Exception as e:
                print(f"Warning: limpieza pool/cache de {db_domain.domain_name}: {e}")
            # Checkpoints de safe-update y backups pre-push del staging
            try:
                from scripts.wp_safe_update import remove_domain_checkpoints
                remove_domain_checkpoints(db_domain.domain_name)
            except Exception as e:
                print(f"Warning: limpieza checkpoints de {db_domain.domain_name}: {e}")

        # Deshacer el resto de lo que crea el alta: zona DNS y dominio de correo
        # del MISMO nombre. Reutiliza los helpers del orquestador de borrado
        # (misma lógica que la cascada al borrar usuario y que DELETE /dns,/mail).
        dns_warnings = []
        try:
            from scripts.user_purge import purge_dns_zones, purge_mail_domains, alias_names_of
            # Las zonas de sus alias también (sin el dominio quedarían huérfanas)
            alias_zone_names = alias_names_of(db, [db_domain.id])
            if alias_zone_names:
                purge_dns_zones(db, alias_zone_names, dns_warnings)
            from api.models.models_mail import MailDomain
            mail_domains = (db.query(MailDomain)
                            .filter(MailDomain.domain_name == db_domain.domain_name)
                            .all())
            purge_mail_domains(db, mail_domains, username, dns_warnings)
            # Si es subdominio, quitar su A/AAAA de la zona padre (no tiene zona
            # propia que purgar). Si no, purgar su zona como un dominio normal.
            if getattr(db_domain, "is_subdomain", False):
                try:
                    from api.routes.dns import remove_subdomain_dns
                    remove_subdomain_dns(db, db_domain.domain_name)
                except Exception as e:
                    dns_warnings.append(f"subdominio DNS: {e}")
            else:
                purge_dns_zones(db, {db_domain.domain_name}, dns_warnings)
            # Por si hubo webmail sin fila MailDomain (o quedó de antes):
            try:
                from scripts.webmail_manager import WebmailManager
                WebmailManager().destroy(db_domain.domain_name)
            except Exception:
                pass
        except Exception as e:
            print(f"Warning: limpieza DNS/correo de {db_domain.domain_name}: {e}")
        if dns_warnings:
            print(f"Warning: avisos limpieza DNS/correo: {dns_warnings}")

        db.delete(db_domain)
        db.commit()
        return None
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al eliminar dominio: {str(e)}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# Logs y disco por dominio (Fase 13.3)
# ─────────────────────────────────────────────────────────────────────────────
def _domain_owner_dir(domain: Domain, db: Session) -> str:
    """Devuelve /home/{owner}/web/{dominio}"""
    owner = db.query(User).filter(User.id == domain.user_id).first()
    if not owner:
        raise HTTPException(status_code=404, detail="Propietario del dominio no encontrado")
    return f"/home/{owner.username}/web/{domain.domain_name}"


def _check_access(current_user: User, domain: Domain, db: Session) -> None:
    if can_manage_owner(db, current_user, domain.user_id):
        return
    raise HTTPException(status_code=403, detail="No tienes acceso a este dominio")


@router.get("/domains/{domain_id}/logs")
def get_domain_logs(
    domain_id:   int,
    log_type:    str = Query("access", pattern="^(access|error)$", alias="type"),
    lines:       int = Query(200, ge=1, le=5000),
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """
    Devuelve las últimas N líneas del log (access o error) del dominio.
    En modo Apache+Nginx, los errores PHP (500, fatal de WordPress…) van al log de
    APACHE, no al de nginx. Por eso combinamos AMBOS logs si existen: nginx.{type}
    + apache.{type}. Path: /home/{user}/web/{dominio}/logs/{nginx,apache}.{type}.log
    """
    import os
    from collections import deque

    domain = _get_owned_domain(domain_id, db, current_user)
    if not domain:
        raise HTTPException(status_code=404, detail="Dominio no encontrado")
    _check_access(current_user, domain, db)

    base = _domain_owner_dir(domain, db)
    logs_dir = os.path.join(base, "logs")
    candidates = [
        ("nginx",  os.path.join(logs_dir, f"nginx.{log_type}.log")),
        ("apache", os.path.join(logs_dir, f"apache.{log_type}.log")),
    ]
    existing = [(src, p) for src, p in candidates if os.path.isfile(p)]

    if not existing:
        return {
            "domain":   domain.domain_name,
            "type":     log_type,
            "path":     candidates[0][1],
            "exists":   False,
            "lines":    [],
            "message":  "El archivo de log aún no existe (sin tráfico todavía)",
        }

    try:
        merged = []
        for src, p in existing:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                # Prefijar con el origen solo cuando hay más de un log (modo dual),
                # para que se distinga de dónde viene cada línea.
                prefix = f"[{src}] " if len(existing) > 1 else ""
                for line in deque(f, maxlen=lines):
                    merged.append(prefix + line.rstrip("\n"))
        # Quedarnos con las últimas N del conjunto combinado.
        tail = merged[-lines:]
        return {
            "domain":   domain.domain_name,
            "type":     log_type,
            "path":     ", ".join(p for _, p in existing),
            "exists":   True,
            "lines":    tail,
            "count":    len(tail),
        }
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Error leyendo log: {e}")


@router.put("/domains/{domain_id}/cache")
def set_domain_cache(
    domain_id:   int,
    payload:     dict,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """
    Activa/desactiva FastCGI cache para un dominio.
    Body: {"enabled": bool, "ttl_minutes": int}
    """
    enabled = bool(payload.get("enabled", False))
    ttl_minutes = int(payload.get("ttl_minutes") or 60)
    if ttl_minutes < 1 or ttl_minutes > 1440:
        raise HTTPException(status_code=400, detail="ttl_minutes fuera de rango (1-1440)")

    domain = _get_owned_domain(domain_id, db, current_user)
    if not domain:
        raise HTTPException(status_code=404, detail="Dominio no encontrado")
    _check_access(current_user, domain, db)

    owner = db.query(User).filter(User.id == domain.user_id).first()
    if not owner:
        raise HTTPException(status_code=500, detail="Propietario del dominio no encontrado")

    # Si el dominio tiene php.ini propio, preservar su socket dedicado
    from scripts import php_ini_manager as phpini
    php_socket = phpini.pool_socket_path(domain.domain_name) if phpini.has_pool(domain.domain_name) else None

    try:
        DomainManager().set_fastcgi_cache(
            username=owner.username,
            domain_name=domain.domain_name,
            php_version=domain.php_version,
            enabled=enabled,
            ttl_minutes=ttl_minutes,
            ssl_enabled=domain.ssl_enabled,
            ipv6=domain.ipv6,
            php_socket_override=php_socket,
            ipv4=domain.ipv4,
            force_https=domain.force_https or False,
            hsts=domain.hsts_enabled or False,
            rate_limit_enabled=domain.rate_limit_enabled or False,
            rate_limit_rps=domain.rate_limit_rps or 10,
            rate_limit_burst=domain.rate_limit_burst or 20,
            security_headers_enabled=domain.security_headers_enabled or False,
            http3_enabled=domain.http3_enabled or False,
            canonical_domain=domain.canonical_domain or "www",
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error aplicando cache: {e}")

    domain.fastcgi_cache_enabled = enabled
    domain.fastcgi_cache_ttl_minutes = ttl_minutes
    db.commit()
    db.refresh(domain)
    return {
        "status": "ok",
        "domain": domain.domain_name,
        "fastcgi_cache_enabled": domain.fastcgi_cache_enabled,
        "fastcgi_cache_ttl_minutes": domain.fastcgi_cache_ttl_minutes,
    }


@router.put("/domains/{domain_id}/rate-limit")
def set_domain_rate_limit(
    domain_id:    int,
    payload:      dict,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """
    Activa/desactiva el rate limiting (anti-abuso) de un dominio.
    Body: {"enabled": bool, "rps": int, "burst": int}. Al superar el límite,
    nginx responde 429.
    """
    enabled = bool(payload.get("enabled", False))
    rps   = int(payload.get("rps")   or 10)
    burst = int(payload.get("burst") or 20)
    if rps < 1 or rps > 1000:
        raise HTTPException(status_code=400, detail="rps fuera de rango (1-1000)")
    if burst < 0 or burst > 1000:
        raise HTTPException(status_code=400, detail="burst fuera de rango (0-1000)")

    domain = _get_owned_domain(domain_id, db, current_user)
    if not domain:
        raise HTTPException(status_code=404, detail="Dominio no encontrado")
    _check_access(current_user, domain, db)

    owner = db.query(User).filter(User.id == domain.user_id).first()
    if not owner:
        raise HTTPException(status_code=500, detail="Propietario del dominio no encontrado")

    from scripts import php_ini_manager as phpini
    php_socket = phpini.pool_socket_path(domain.domain_name) if phpini.has_pool(domain.domain_name) else None

    try:
        DomainManager().regenerate_vhost(
            username=owner.username,
            domain_name=domain.domain_name,
            php_version=domain.php_version,
            ssl_enabled=domain.ssl_enabled,
            ipv6=domain.ipv6,
            fastcgi_cache_enabled=domain.fastcgi_cache_enabled,
            fastcgi_cache_ttl_minutes=domain.fastcgi_cache_ttl_minutes,
            php_socket_override=php_socket,
            template_nginx_extra=domain.template_nginx_extra,
            custom_nginx_config=domain.custom_nginx_config,
            custom_apache_config=domain.custom_apache_config,
            redirect_to=domain.redirect_to,
            custom_docroot=domain.custom_docroot,
            ipv4=domain.ipv4,
            force_https=domain.force_https or False,
            hsts=domain.hsts_enabled or False,
            rate_limit_enabled=enabled,
            rate_limit_rps=rps,
            rate_limit_burst=burst,
            security_headers_enabled=domain.security_headers_enabled or False,
            http3_enabled=domain.http3_enabled or False,
            canonical_domain=domain.canonical_domain or "www",
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error aplicando rate limit: {e}")

    domain.rate_limit_enabled = enabled
    domain.rate_limit_rps     = rps
    domain.rate_limit_burst   = burst
    db.commit()
    db.refresh(domain)
    return {
        "status": "ok",
        "domain": domain.domain_name,
        "rate_limit_enabled": domain.rate_limit_enabled,
        "rate_limit_rps":     domain.rate_limit_rps,
        "rate_limit_burst":   domain.rate_limit_burst,
    }


@router.put("/domains/{domain_id}/bad-bots")
def set_domain_bad_bots(
    domain_id:    int,
    payload:      dict,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """
    Actualiza los user-agents bloqueados a nivel de dominio.
    Body: {"patterns": ["zgrab", "nikto", ...]}
    Los patrones se inyectan como bloques `if` en el vhost nginx del dominio.
    """
    import json
    patterns = payload.get("patterns", [])
    if not isinstance(patterns, list):
        raise HTTPException(status_code=400, detail="patterns debe ser una lista")
    patterns = [str(p).strip() for p in patterns if str(p).strip()]
    from scripts.utils import is_safe_ua_pattern
    bad = [p for p in patterns if not is_safe_ua_pattern(p)]
    if bad:
        raise HTTPException(status_code=400, detail=(
            f"Patrón no válido: {bad[0][:60]!r}. No se admiten saltos de línea, "
            "; { } \", ni acabar en \\ (y máximo 200 caracteres)."))

    domain = _get_owned_domain(domain_id, db, current_user)
    if not domain:
        raise HTTPException(status_code=404, detail="Dominio no encontrado")
    _check_access(current_user, domain, db)

    owner = db.query(User).filter(User.id == domain.user_id).first()
    if not owner:
        raise HTTPException(status_code=500, detail="Propietario del dominio no encontrado")

    from scripts import php_ini_manager as phpini
    php_socket = phpini.pool_socket_path(domain.domain_name) if phpini.has_pool(domain.domain_name) else None

    try:
        DomainManager().regenerate_vhost(
            username=owner.username,
            domain_name=domain.domain_name,
            php_version=domain.php_version,
            ssl_enabled=domain.ssl_enabled,
            ipv6=domain.ipv6,
            fastcgi_cache_enabled=domain.fastcgi_cache_enabled,
            fastcgi_cache_ttl_minutes=domain.fastcgi_cache_ttl_minutes,
            php_socket_override=php_socket,
            template_nginx_extra=domain.template_nginx_extra,
            custom_nginx_config=domain.custom_nginx_config,
            custom_apache_config=domain.custom_apache_config,
            redirect_to=domain.redirect_to,
            custom_docroot=domain.custom_docroot,
            ipv4=domain.ipv4,
            force_https=domain.force_https or False,
            hsts=domain.hsts_enabled or False,
            rate_limit_enabled=domain.rate_limit_enabled or False,
            rate_limit_rps=domain.rate_limit_rps or 10,
            rate_limit_burst=domain.rate_limit_burst or 20,
            readonly_mode_enabled=domain.readonly_mode_enabled or False,
            allowed_mutation_ips=domain.allowed_mutation_ips,
            blocked_user_agents=patterns,
            security_headers_enabled=domain.security_headers_enabled or False,
            http3_enabled=domain.http3_enabled or False,
            canonical_domain=domain.canonical_domain or "www",
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error aplicando bloqueo de bots: {e}")

    domain.blocked_user_agents = json.dumps(patterns) if patterns else None
    db.commit()
    return {
        "status": "ok",
        "domain": domain.domain_name,
        "blocked_patterns": patterns,
    }


def _regenerate_from_domain(domain: Domain, db: Session) -> None:
    """Regenera el vhost de un dominio con TODO su estado actual de la BD.
    regenerate_vhost lee xmlrpc_blocked/wp_login_ratelimit de la BD, así que basta
    con haber hecho commit del cambio antes de llamar aquí."""
    owner = db.query(User).filter(User.id == domain.user_id).first()
    if not owner:
        raise HTTPException(status_code=500, detail="Propietario del dominio no encontrado")
    from scripts import php_ini_manager as phpini
    php_socket = phpini.pool_socket_path(domain.domain_name) if phpini.has_pool(domain.domain_name) else None
    DomainManager().regenerate_vhost(
        username=owner.username,
        domain_name=domain.domain_name,
        php_version=domain.php_version,
        ssl_enabled=domain.ssl_enabled,
        ipv6=domain.ipv6,
        fastcgi_cache_enabled=domain.fastcgi_cache_enabled,
        fastcgi_cache_ttl_minutes=domain.fastcgi_cache_ttl_minutes,
        php_socket_override=php_socket,
        template_nginx_extra=domain.template_nginx_extra,
        custom_nginx_config=domain.custom_nginx_config,
        custom_apache_config=domain.custom_apache_config,
        redirect_to=domain.redirect_to,
        custom_docroot=domain.custom_docroot,
        ipv4=domain.ipv4,
        force_https=domain.force_https or False,
        hsts=domain.hsts_enabled or False,
        rate_limit_enabled=domain.rate_limit_enabled or False,
        rate_limit_rps=domain.rate_limit_rps or 10,
        rate_limit_burst=domain.rate_limit_burst or 20,
        readonly_mode_enabled=domain.readonly_mode_enabled or False,
        allowed_mutation_ips=domain.allowed_mutation_ips,
        blocked_user_agents=json.loads(domain.blocked_user_agents) if domain.blocked_user_agents else [],
        security_headers_enabled=domain.security_headers_enabled or False,
        http3_enabled=domain.http3_enabled or False,
        canonical_domain=domain.canonical_domain or "www",
        # xmlrpc_blocked y wp_login_ratelimit se leen de la BD dentro de regenerate_vhost
    )


@router.get("/domains/{domain_id}/wp-protection")
def get_domain_wp_protection(
    domain_id:    int,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """
    Estado de protección WordPress del dominio + análisis de ataque en curso.
    Lo consume el pane "Seguridad" del gestor WordPress en la ficha del dominio.
    """
    domain = _get_owned_domain(domain_id, db, current_user)
    if not domain:
        raise HTTPException(status_code=404, detail="Dominio no encontrado")
    _check_access(current_user, domain, db)

    # Lee los hits CACHEADOS en BD (los refresca el cron cada 3h, ventana 24h).
    # NO analiza el log en vivo → el pane carga instantáneo (antes escaneaba hasta
    # 20 MB de access.log en cada apertura y hacía lento el pane de Seguridad).
    from scripts.wp_attack_detector import DEFAULT_THRESHOLD
    xh = int(domain.wp_xmlrpc_hits or 0)
    wh = int(domain.wp_wplogin_hits or 0)
    still_xmlrpc = (xh >= DEFAULT_THRESHOLD) and not domain.xmlrpc_blocked
    still_login  = (wh >= DEFAULT_THRESHOLD) and (domain.wp_login_ratelimit or 0) == 0
    attack = {
        "under_attack":   bool(still_xmlrpc or still_login),
        "xmlrpc_hits":    xh,
        "wplogin_hits":   wh,
        "threshold":      DEFAULT_THRESHOLD,
        "attack_targets": (["xmlrpc"] if still_xmlrpc else []) + (["wp-login"] if still_login else []),
        "checked_at":     domain.wp_attack_checked_at.isoformat() if domain.wp_attack_checked_at else None,
    }

    return {
        "xmlrpc_blocked":     bool(domain.xmlrpc_blocked),
        "wp_login_ratelimit": int(domain.wp_login_ratelimit or 0),
        "attack":             attack,
    }


@router.put("/domains/{domain_id}/wp-protection")
def set_domain_wp_protection(
    domain_id:    int,
    payload:      dict,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """
    Protección anti fuerza bruta de WordPress por dominio. El cliente (dueño) o el
    admin lo activan, típicamente tras el aviso de ataque en su dashboard.
    Body: {"xmlrpc_blocked": bool, "wp_login_ratelimit": int}  (ambos opcionales)
      - xmlrpc_blocked: True → nginx devuelve 444 a /xmlrpc.php (corta amplificación).
      - wp_login_ratelimit: peticiones/min por IP a /wp-login.php (0 = sin límite).
        Recomendado 3 (una persona necesita 1-2; un bot mete miles).
    """
    domain = _get_owned_domain(domain_id, db, current_user)
    if not domain:
        raise HTTPException(status_code=404, detail="Dominio no encontrado")
    _check_access(current_user, domain, db)

    changed = False
    if "xmlrpc_blocked" in payload:
        domain.xmlrpc_blocked = bool(payload["xmlrpc_blocked"])
        changed = True
    if "wp_login_ratelimit" in payload:
        try:
            rl = int(payload["wp_login_ratelimit"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="wp_login_ratelimit debe ser un entero")
        if rl < 0 or rl > 600:
            raise HTTPException(status_code=400, detail="wp_login_ratelimit fuera de rango (0-600)")
        domain.wp_login_ratelimit = rl
        changed = True

    if not changed:
        raise HTTPException(status_code=400, detail="Nada que cambiar")

    db.commit()  # commit ANTES de regenerar: regenerate_vhost lee estos campos de la BD
    try:
        _regenerate_from_domain(domain, db)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error aplicando protección WordPress: {e}")

    return {
        "status": "ok",
        "domain": domain.domain_name,
        "xmlrpc_blocked": domain.xmlrpc_blocked,
        "wp_login_ratelimit": domain.wp_login_ratelimit,
    }


@router.post("/domains/{domain_id}/cache/purge")
def purge_domain_cache(
    domain_id:   int,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """Vacía el directorio de cache FastCGI del dominio."""
    from scripts.utils import purge_fastcgi_cache

    domain = _get_owned_domain(domain_id, db, current_user)
    if not domain:
        raise HTTPException(status_code=404, detail="Dominio no encontrado")
    _check_access(current_user, domain, db)

    freed = purge_fastcgi_cache(domain.domain_name)
    return {
        "status":      "purged",
        "domain":      domain.domain_name,
        "freed_bytes": freed,
        "freed_mb":    freed // (1024 * 1024),
    }


@router.get("/domains/{domain_id}/php-config")
def get_domain_php_config(
    domain_id:   int,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """
    Devuelve los overrides php.ini actuales del dominio, los valores por
    defecto del servidor y el catálogo de directivas editables.
    """
    import json
    from scripts import php_ini_manager as phpini

    domain = _get_owned_domain(domain_id, db, current_user)
    if not domain:
        raise HTTPException(status_code=404, detail="Dominio no encontrado")
    _check_access(current_user, domain, db)

    overrides = {}
    if domain.php_ini_overrides:
        try:
            overrides = json.loads(domain.php_ini_overrides)
        except (ValueError, TypeError):
            overrides = {}

    return {
        "domain":        domain.domain_name,
        "php_version":   domain.php_version,
        "overrides":     overrides,
        "server_defaults": phpini.server_defaults(domain.php_version),
        "directives":    phpini.PHP_INI_DIRECTIVES,
        "has_pool":      phpini.has_pool(domain.domain_name) is not None,
    }


@router.put("/domains/{domain_id}/php-config")
def set_domain_php_config(
    domain_id:   int,
    payload:     dict,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """
    Aplica overrides php.ini para el dominio. Body: {"overrides": {...}}.
    Lista vacía = pool solo con el bloque de seguridad (el pool dedicado es
    permanente; nunca se borra aquí, solo en delete_domain).
    """
    import json
    from scripts import php_ini_manager as phpini
    from scripts.utils import upload_mb_from_php

    overrides = payload.get("overrides") or {}
    if not isinstance(overrides, dict):
        raise HTTPException(status_code=400, detail="overrides debe ser un objeto")

    domain = _get_owned_domain(domain_id, db, current_user)
    if not domain:
        raise HTTPException(status_code=404, detail="Dominio no encontrado")
    _check_access(current_user, domain, db)

    owner = db.query(User).filter(User.id == domain.user_id).first()
    if not owner:
        raise HTTPException(status_code=500, detail="Propietario no encontrado")

    # Filtrar vacíos
    overrides = {k: str(v).strip() for k, v in overrides.items() if str(v).strip() != ""}

    if overrides:
        ok, errors = phpini.validate_overrides(domain.php_version, overrides)
        if not ok:
            raise HTTPException(status_code=400, detail="; ".join(errors))

    # Reescribir SIEMPRE el pool (con o sin overrides; el bloque de seguridad
    # y el socket dedicado se mantienen). El pool solo se borra en delete_domain.
    ok, msg = phpini.write_pool(
        domain.domain_name, domain.php_version, owner.username, overrides,
        relax_hardening=domain.php_hardening_relaxed or False,
        fpm_tuning=_fpm_tuning_of(domain),
    )
    if not ok:
        raise HTTPException(status_code=500, detail=f"Error escribiendo pool PHP: {msg}")
    php_socket = phpini.pool_socket_path(domain.domain_name)

    # Regenerar vhost preservando TODO el estado del dominio
    try:
        DomainManager().regenerate_vhost(
            username=owner.username,
            domain_name=domain.domain_name,
            php_version=domain.php_version,
            ssl_enabled=domain.ssl_enabled,
            ipv6=domain.ipv6,
            fastcgi_cache_enabled=domain.fastcgi_cache_enabled,
            fastcgi_cache_ttl_minutes=domain.fastcgi_cache_ttl_minutes,
            php_socket_override=php_socket,
            template_nginx_extra=domain.template_nginx_extra,
            custom_nginx_config=domain.custom_nginx_config,
            custom_apache_config=domain.custom_apache_config,
            redirect_to=domain.redirect_to,
            custom_docroot=domain.custom_docroot,
            ipv4=domain.ipv4,
            force_https=domain.force_https or False,
            hsts=domain.hsts_enabled or False,
            rate_limit_enabled=domain.rate_limit_enabled or False,
            rate_limit_rps=domain.rate_limit_rps or 10,
            rate_limit_burst=domain.rate_limit_burst or 20,
            security_headers_enabled=domain.security_headers_enabled or False,
            http3_enabled=domain.http3_enabled or False,
            canonical_domain=domain.canonical_domain or "www",
            # Los overrides nuevos aún no están en BD: el límite de subida de nginx
            # se calcula de ellos (si no, iría un cambio por detrás).
            upload_max_mb=upload_mb_from_php(json.dumps(overrides) if overrides else None,
                                             php_version=domain.php_version),
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error regenerando vhost: {e}")

    domain.php_ini_overrides = json.dumps(overrides) if overrides else None
    db.commit()

    return {
        "status":    "ok",
        "domain":    domain.domain_name,
        "overrides": overrides,
        "dedicated_pool": True,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Tuning de recursos del pool PHP-FPM por dominio (Fase 21)
# ─────────────────────────────────────────────────────────────────────────────
@router.get("/domains/{domain_id}/fpm-config")
def get_domain_fpm_config(
    domain_id:    int,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """
    Devuelve el tuning FPM actual del dominio, los presets disponibles, los caps
    del servidor y las directivas pm.* efectivas que se aplicarían.
    """
    from scripts import php_ini_manager as phpini

    domain = _get_owned_domain(domain_id, db, current_user)
    if not domain:
        raise HTTPException(status_code=404, detail="Dominio no encontrado")
    _check_access(current_user, domain, db)

    tuning = _fpm_tuning_of(domain)
    return {
        "domain":     domain.domain_name,
        "tuning":     tuning,                          # {"preset":..,"manual":{..}} o {}
        "effective":  phpini.resolve_fpm_tuning(tuning),  # directivas pm.* resultantes
        "presets":    phpini.FPM_PRESETS,
        "default_preset": phpini.FPM_DEFAULT_PRESET,
        "caps": {
            "pm.max_children": phpini.FPM_MAX_CHILDREN_CAP,
            "pm.max_requests": phpini.FPM_MAX_REQUESTS_CAP,
        },
    }


@router.put("/domains/{domain_id}/fpm-config")
def set_domain_fpm_config(
    domain_id:    int,
    payload:      dict,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """
    Aplica el tuning de recursos del pool FPM del dominio.
    Body: {"preset":"low|medium|high", "manual":{"pm.max_children":12,...}}.
    Body vacío / {"preset":"medium"} → valores por defecto. Reescribe el pool.
    """
    import json
    from scripts import php_ini_manager as phpini

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="payload debe ser un objeto")

    # Normalizar el tuning de entrada: solo preset + manual con claves conocidas.
    tuning = {}
    if payload.get("preset"):
        tuning["preset"] = payload["preset"]
    manual = payload.get("manual") or {}
    if manual:
        tuning["manual"] = {k: v for k, v in manual.items() if k in phpini._FPM_TUNABLE}

    ok, errors = phpini.validate_fpm_tuning(tuning)
    if not ok:
        raise HTTPException(status_code=400, detail="; ".join(errors))

    domain = _get_owned_domain(domain_id, db, current_user)
    if not domain:
        raise HTTPException(status_code=404, detail="Dominio no encontrado")
    _check_access(current_user, domain, db)

    owner = db.query(User).filter(User.id == domain.user_id).first()
    if not owner:
        raise HTTPException(status_code=500, detail="Propietario no encontrado")

    try:
        overrides = json.loads(domain.php_ini_overrides) if domain.php_ini_overrides else {}
    except (ValueError, TypeError):
        overrides = {}

    # Reescribir el pool con el nuevo tuning (preserva php.ini overrides + hardening).
    ok, msg = phpini.write_pool(
        domain.domain_name, domain.php_version, owner.username, overrides,
        relax_hardening=domain.php_hardening_relaxed or False,
        fpm_tuning=tuning or None,
    )
    if not ok:
        raise HTTPException(status_code=500, detail=f"Error escribiendo pool PHP: {msg}")

    # Persistir. Guardamos {} → NULL (= preset medium por defecto).
    domain.fpm_pool_overrides = json.dumps(tuning) if tuning else None
    db.commit()

    return {
        "status":    "ok",
        "domain":    domain.domain_name,
        "tuning":    tuning,
        "effective": phpini.resolve_fpm_tuning(tuning),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Redis dedicado por dominio (caché de objetos)
# ─────────────────────────────────────────────────────────────────────────────
@router.get("/domains/{domain_id}/redis")
def get_domain_redis(
    domain_id:    int,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """Estado de la instancia Redis dedicada del dominio (para la UI)."""
    from scripts import redis_manager

    domain = _get_owned_domain(domain_id, db, current_user)
    if not domain:
        raise HTTPException(status_code=404, detail="Dominio no encontrado")
    _check_access(current_user, domain, db)

    owner = db.query(User).filter(User.id == domain.user_id).first()
    if not owner:
        raise HTTPException(status_code=500, detail="Propietario no encontrado")

    status = redis_manager.instance_status(owner.username, domain.domain_name)
    status["domain"] = domain.domain_name
    # La verdad operativa es el sistema; la BD puede ir por detrás si algo
    # falló a medias. Devolvemos también lo que cree la BD para diagnosticar.
    status["db_enabled"] = domain.redis_enabled or False
    status["db_maxmemory_mb"] = domain.redis_maxmemory_mb or 64
    return status


@router.put("/domains/{domain_id}/redis")
def set_domain_redis(
    domain_id:    int,
    payload:      dict,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """
    Activa/desactiva la instancia Redis dedicada del dominio.
    Body: {"enabled": bool, "maxmemory_mb": 64}. La instancia corre como el
    usuario del dominio, con socket unix en private/ (solo su PHP puede
    conectar) y maxmemory acotado por el techo del servidor.
    """
    from scripts import redis_manager

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="payload debe ser un objeto")
    enabled = bool(payload.get("enabled", False))
    maxmemory = redis_manager.clamp_maxmemory(
        payload.get("maxmemory_mb", redis_manager.DEFAULT_MAXMEMORY_MB))

    domain = _get_owned_domain(domain_id, db, current_user)
    if not domain:
        raise HTTPException(status_code=404, detail="Dominio no encontrado")
    _check_access(current_user, domain, db)
    if domain.mail_dns_only:
        raise HTTPException(status_code=422,
                            detail="Dominio solo correo/DNS: no tiene hosting web")

    owner = db.query(User).filter(User.id == domain.user_id).first()
    if not owner:
        raise HTTPException(status_code=500, detail="Propietario no encontrado")

    if enabled and not redis_manager.redis_available():
        raise HTTPException(
            status_code=422,
            detail="redis-server no está instalado en el servidor")

    try:
        if enabled:
            status = redis_manager.enable_instance(
                owner.username, domain.domain_name, maxmemory)
        else:
            status = redis_manager.disable_instance(
                owner.username, domain.domain_name)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error aplicando Redis: {e}")

    domain.redis_enabled = enabled
    domain.redis_maxmemory_mb = maxmemory
    db.commit()

    status["domain"] = domain.domain_name
    status["db_enabled"] = enabled
    status["db_maxmemory_mb"] = maxmemory
    return status


@router.put("/domains/{domain_id}/php-hardening")
def set_domain_php_hardening(
    domain_id:    int,
    payload:      dict,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """
    Relaja o restaura el hardening PHP de un dominio. Body: {"relaxed": bool}.
    relaxed=True permite exec/system/shell_exec/... SOLO en este dominio (su
    pool aislado); open_basedir y el resto del hardening se mantienen.
    Es seguro para el sistema (solo afecta a este pool), así que lo pueden
    activar admin y propietario.
    """
    from scripts import php_ini_manager as phpini
    import json

    relaxed = bool(payload.get("relaxed", False))

    domain = _get_owned_domain(domain_id, db, current_user)
    if not domain:
        raise HTTPException(status_code=404, detail="Dominio no encontrado")
    _check_access(current_user, domain, db)

    owner = db.query(User).filter(User.id == domain.user_id).first()
    if not owner:
        raise HTTPException(status_code=500, detail="Propietario no encontrado")

    try:
        overrides = json.loads(domain.php_ini_overrides) if domain.php_ini_overrides else {}
    except (ValueError, TypeError):
        overrides = {}

    # Reescribir el pool con el nuevo nivel de hardening
    ok, msg = phpini.write_pool(
        domain.domain_name, domain.php_version, owner.username, overrides,
        relax_hardening=relaxed,
        fpm_tuning=_fpm_tuning_of(domain),
    )
    if not ok:
        raise HTTPException(status_code=500, detail=f"Error escribiendo pool PHP: {msg}")

    # Regenerar vhost (socket dedicado) preservando estado
    try:
        DomainManager().regenerate_vhost(
            username=owner.username,
            domain_name=domain.domain_name,
            php_version=domain.php_version,
            ssl_enabled=domain.ssl_enabled,
            ipv6=domain.ipv6,
            fastcgi_cache_enabled=domain.fastcgi_cache_enabled,
            fastcgi_cache_ttl_minutes=domain.fastcgi_cache_ttl_minutes,
            php_socket_override=phpini.pool_socket_path(domain.domain_name),
            template_nginx_extra=domain.template_nginx_extra,
            custom_nginx_config=domain.custom_nginx_config,
            custom_apache_config=domain.custom_apache_config,
            redirect_to=domain.redirect_to,
            custom_docroot=domain.custom_docroot,
            ipv4=domain.ipv4,
            force_https=domain.force_https or False,
            hsts=domain.hsts_enabled or False,
            rate_limit_enabled=domain.rate_limit_enabled or False,
            rate_limit_rps=domain.rate_limit_rps or 10,
            rate_limit_burst=domain.rate_limit_burst or 20,
            security_headers_enabled=domain.security_headers_enabled or False,
            http3_enabled=domain.http3_enabled or False,
            canonical_domain=domain.canonical_domain or "www",
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error regenerando vhost: {e}")

    domain.php_hardening_relaxed = relaxed
    db.commit()
    db.refresh(domain)
    return {
        "status": "ok",
        "domain": domain.domain_name,
        "php_hardening_relaxed": domain.php_hardening_relaxed,
    }


def _regenerate_domain_vhost(domain, owner):
    """Regenera el vhost del dominio preservando TODO su estado actual.

    Punto único para reconstruir el vhost desde el objeto Domain (incluye las
    directivas personalizadas). Lanza la excepción de regenerate_vhost si falla
    la validación (nginx -t / apache configtest), para que el endpoint pueda
    revertir.
    """
    import json as _json
    from scripts import php_ini_manager as _phpini
    _mgr = DomainManager()
    _httpauth = None
    if getattr(domain, "httpauth_enabled", False) and domain.httpauth_user:
        _httpauth = {
            "user": domain.httpauth_user,
            "realm": "Zona restringida",
            "file": _mgr.htpasswd_path(owner.username, domain.domain_name),
        }
    return _mgr.regenerate_vhost(
        username=owner.username,
        domain_name=domain.domain_name,
        php_version=domain.php_version or "8.2",
        ssl_enabled=domain.ssl_enabled or False,
        ipv6=domain.ipv6,
        fastcgi_cache_enabled=domain.fastcgi_cache_enabled or False,
        fastcgi_cache_ttl_minutes=domain.fastcgi_cache_ttl_minutes or 60,
        php_socket_override=_phpini.pool_socket_path(domain.domain_name),
        template_nginx_extra=domain.template_nginx_extra,
        custom_nginx_config=domain.custom_nginx_config,
        custom_apache_config=domain.custom_apache_config,
        redirect_to=domain.redirect_to,
        custom_docroot=domain.custom_docroot,
        ipv4=domain.ipv4,
        force_https=domain.force_https or False,
        hsts=domain.hsts_enabled or False,
        rate_limit_enabled=domain.rate_limit_enabled or False,
        rate_limit_rps=domain.rate_limit_rps or 10,
        rate_limit_burst=domain.rate_limit_burst or 20,
        readonly_mode_enabled=domain.readonly_mode_enabled or False,
        allowed_mutation_ips=domain.allowed_mutation_ips,
        blocked_user_agents=_json.loads(domain.blocked_user_agents) if domain.blocked_user_agents else [],
        security_headers_enabled=domain.security_headers_enabled or False,
        http3_enabled=domain.http3_enabled or False,
        httpauth=_httpauth,
        canonical_domain=domain.canonical_domain or "www",
    )


class CustomConfigRequest(BaseModel):
    custom_nginx_config:  Optional[str] = _Field(None, max_length=20000)
    custom_apache_config: Optional[str] = _Field(None, max_length=20000)


_CANONICAL_CHOICES = ("www", "non-www", "none")


class CanonicalRequest(BaseModel):
    # www → fuerza www.dominio | non-www → fuerza dominio sin www | none → sin redirección
    canonical_domain: str = _Field(..., pattern="^(www|non-www|none)$")


@router.put("/domains/{domain_id}/canonical")
def update_canonical_domain(
    domain_id:    int,
    payload:      CanonicalRequest,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """Define el dominio canónico (www / non-www / none) y regenera el vhost con
    la redirección 301 correspondiente. Si la validación del vhost falla, revierte
    al valor anterior y devuelve 422."""
    domain = _get_owned_domain(domain_id, db, current_user)
    owner = db.query(User).filter(User.id == domain.user_id).first()
    if not owner:
        raise HTTPException(status_code=409, detail="El dominio no tiene propietario")

    if payload.canonical_domain not in _CANONICAL_CHOICES:
        raise HTTPException(status_code=400, detail="Valor de canonical_domain no válido")

    prev = domain.canonical_domain
    domain.canonical_domain = payload.canonical_domain
    db.commit()
    db.refresh(domain)

    try:
        _regenerate_domain_vhost(domain, owner)
    except Exception as e:
        domain.canonical_domain = prev
        db.commit()
        try:
            _regenerate_domain_vhost(domain, owner)
        except Exception:
            pass
        raise HTTPException(status_code=422, detail=f"No se pudo aplicar el dominio canónico: {e}")

    return {"status": "success", "canonical_domain": domain.canonical_domain}


# Tokens que delatan que el usuario pegó un vhost completo (no un fragmento):
# nuestras directivas se inyectan DENTRO del server{}/VirtualHost.
_FORBIDDEN_NGINX = ("server ", "server{", "http ", "http{")
_FORBIDDEN_APACHE = ("<virtualhost", "</virtualhost")


@router.put("/domains/{domain_id}/custom-config")
def update_custom_config(
    domain_id:    int,
    payload:      CustomConfigRequest,
    current_user: User = Depends(require_admin),
    db:           Session = Depends(get_db),
):
    """Guarda directivas nginx/apache personalizadas del dominio y regenera el
    vhost. Valida (nginx -t / apache configtest vía regenerate_vhost); si falla,
    revierte al valor anterior y devuelve 422 con el error.

    SOLO ADMIN: son directivas libres dentro del server{}/VirtualHost. Un cliente
    podía servir carpetas de otros (`alias /home/otro/…`) o, en Apache, ejecutar
    comandos como root (`CustomLog "|cmd"`, los logs a programa los lanza el
    proceso padre). Filtrar directivas una a una no es fiable → solo el admin."""
    domain = _get_owned_domain(domain_id, db, current_user)
    owner = db.query(User).filter(User.id == domain.user_id).first()
    if not owner:
        raise HTTPException(status_code=409, detail="El dominio no tiene propietario")

    nginx_cfg = (payload.custom_nginx_config or "").strip() or None
    apache_cfg = (payload.custom_apache_config or "").strip() or None

    # Sanitización: no permitir pegar un vhost completo (solo fragmentos).
    if nginx_cfg:
        low = nginx_cfg.lower()
        if any(tok in low for tok in _FORBIDDEN_NGINX):
            raise HTTPException(status_code=400, detail=(
                "No incluyas bloques 'server {' ni 'http {': pega solo directivas "
                "(p. ej. location, add_header…), se inyectan dentro del server del dominio."))
    if apache_cfg:
        low = apache_cfg.lower()
        if any(tok in low for tok in _FORBIDDEN_APACHE):
            raise HTTPException(status_code=400, detail=(
                "No incluyas <VirtualHost>: pega solo directivas, se inyectan dentro "
                "del VirtualHost del dominio."))

    # Guardar valores anteriores para poder revertir si la validación falla.
    prev_nginx = domain.custom_nginx_config
    prev_apache = domain.custom_apache_config

    domain.custom_nginx_config = nginx_cfg
    domain.custom_apache_config = apache_cfg
    db.commit()
    db.refresh(domain)

    try:
        _regenerate_domain_vhost(domain, owner)
    except Exception as e:
        # Revertir: restaurar los valores anteriores y regenerar con ellos.
        domain.custom_nginx_config = prev_nginx
        domain.custom_apache_config = prev_apache
        db.commit()
        try:
            _regenerate_domain_vhost(domain, owner)
        except Exception:
            pass
        raise HTTPException(status_code=422, detail=(
            f"La configuración no es válida y se ha descartado: {e}"))

    return {"status": "success", "data": {
        "custom_nginx_config": domain.custom_nginx_config,
        "custom_apache_config": domain.custom_apache_config,
    }}


class HttpauthFolder(BaseModel):
    path:     str = _Field(..., max_length=200)
    user:     str = _Field(..., max_length=64)
    password: Optional[str] = _Field(None, max_length=128)   # vacío = conservar la actual


class HttpauthRequest(BaseModel):
    # "off" | "site" (toda la web) | "folders" (solo algunas carpetas).
    # Sin mode se usa `enabled` (compatibilidad con la UI y la API anteriores).
    mode:     Optional[str] = _Field(None, pattern="^(off|site|folders)$")
    enabled:  bool = False
    user:     Optional[str] = _Field(None, max_length=64)
    password: Optional[str] = _Field(None, max_length=128)
    folders:  List[HttpauthFolder] = _Field(default_factory=list, max_length=50)


_HTTPAUTH_USER_RE = r"^[A-Za-z0-9._-]{2,64}$"
_HTTPAUTH_PATH_RE = r"^/[A-Za-z0-9._~\-/]+$"


def _norm_auth_path(raw: str) -> str:
    import re as _re
    p = "/" + (raw or "").strip().strip("/")
    p = _re.sub(r"/{2,}", "/", p)
    if p == "/" or not _re.match(_HTTPAUTH_PATH_RE, p) or "/../" in p + "/" or "/./" in p + "/":
        raise HTTPException(status_code=400, detail=(
            f"Carpeta no válida: {raw!r}. Usa una ruta como /admin o /privado/docs "
            "(letras, números, . _ - ~ /). Para proteger toda la web elige «Toda la web»."))
    return p


@router.put("/domains/{domain_id}/httpauth")
def update_httpauth(
    domain_id:    int,
    payload:      HttpauthRequest,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """Protección con contraseña (auth básica): toda la web o solo algunas carpetas.

    Gestiona los .htpasswd y regenera el vhost (valida y revierte si falla).
    """
    import re as _re
    domain = _get_owned_domain(domain_id, db, current_user)
    owner = db.query(User).filter(User.id == domain.user_id).first()
    if not owner:
        raise HTTPException(status_code=409, detail="El dominio no tiene propietario")

    mode = payload.mode or ("site" if payload.enabled else "off")
    mgr = DomainManager()
    prev = {
        "enabled": domain.httpauth_enabled,
        "user": domain.httpauth_user,
        "hash": domain.httpauth_pass_hash,
        "paths": domain.httpauth_paths,
    }
    old_folders = {f["path"]: f for f in json.loads(domain.httpauth_paths or "[]")}

    if mode == "site":
        user = (payload.user or "").strip()
        if not _re.match(_HTTPAUTH_USER_RE, user):
            raise HTTPException(status_code=400,
                detail="Usuario no válido (2-64 caracteres: letras, números, . _ -).")
        if payload.password:
            if len(payload.password) < 4:
                raise HTTPException(status_code=400,
                    detail="La contraseña debe tener al menos 4 caracteres.")
            try:
                pass_hash = mgr.write_htpasswd(owner.username, domain.domain_name, user, payload.password)
            except Exception as e:
                raise HTTPException(status_code=500, detail=f"No pude crear el .htpasswd: {e}")
        else:
            # Sin password nuevo: conservar el hash existente (cambio de usuario o
            # re-activación). Si no hay hash previo, es obligatorio.
            if not domain.httpauth_pass_hash:
                raise HTTPException(status_code=400, detail="Indica una contraseña.")
            pass_hash = domain.httpauth_pass_hash
            try:
                mgr.write_htpasswd_hash(owner.username, domain.domain_name, user, pass_hash)
            except Exception as e:
                raise HTTPException(status_code=500, detail=f"No pude actualizar el .htpasswd: {e}")
        domain.httpauth_enabled = True
        domain.httpauth_user = user
        domain.httpauth_pass_hash = pass_hash
    else:
        domain.httpauth_enabled = False
        mgr.remove_htpasswd(owner.username, domain.domain_name)
        # Conservamos user/hash en BD por si reactiva (no recordar la pass otra vez).

    if mode == "folders":
        if not payload.folders:
            raise HTTPException(status_code=400, detail="Añade al menos una carpeta.")
        folders, seen = [], set()
        for f in payload.folders:
            path = _norm_auth_path(f.path)
            if path in seen:
                raise HTTPException(status_code=400, detail=f"La carpeta {path} está repetida.")
            seen.add(path)
            user = (f.user or "").strip()
            if not _re.match(_HTTPAUTH_USER_RE, user):
                raise HTTPException(status_code=400,
                    detail=f"{path}: usuario no válido (2-64 caracteres: letras, números, . _ -).")
            if f.password:
                if len(f.password) < 4:
                    raise HTTPException(status_code=400,
                        detail=f"{path}: la contraseña debe tener al menos 4 caracteres.")
                pass_hash = mgr.hash_password(f.password)
            elif path in old_folders:
                pass_hash = old_folders[path]["hash"]   # sin contraseña nueva: la de antes
            else:
                raise HTTPException(status_code=400, detail=f"{path}: indica una contraseña.")
            folders.append({"path": path, "user": user, "hash": pass_hash})
        domain.httpauth_paths = json.dumps(folders)
    else:
        folders = []
        domain.httpauth_paths = None if mode == "off" else domain.httpauth_paths

    try:
        mgr.write_folder_htpasswds(owner.username, domain.domain_name,
                                   folders if mode == "folders" else [])
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"No pude crear los .htpasswd de las carpetas: {e}")

    db.commit()
    db.refresh(domain)

    try:
        _regenerate_domain_vhost(domain, owner)
    except Exception as e:
        # Revertir estado, ficheros y vhost.
        domain.httpauth_enabled = prev["enabled"]
        domain.httpauth_user = prev["user"]
        domain.httpauth_pass_hash = prev["hash"]
        domain.httpauth_paths = prev["paths"]
        if prev["enabled"] and prev["hash"] and prev["user"]:
            mgr.write_htpasswd_hash(owner.username, domain.domain_name, prev["user"], prev["hash"])
        else:
            mgr.remove_htpasswd(owner.username, domain.domain_name)
        try:
            mgr.write_folder_htpasswds(owner.username, domain.domain_name,
                                       [] if prev["enabled"] else list(old_folders.values()))
        except Exception:
            pass
        db.commit()
        try:
            _regenerate_domain_vhost(domain, owner)
        except Exception:
            pass
        raise HTTPException(status_code=422, detail=f"No se pudo aplicar la protección: {e}")

    return {"status": "success", "data": {
        "httpauth_enabled": domain.httpauth_enabled,
        "httpauth_user": domain.httpauth_user,
        "httpauth_folders": domain.httpauth_folders,
    }}


def _disk_payload(domain) -> dict:
    """Construye la respuesta de peso a partir de los bytes cacheados en BD."""
    public_bytes = domain.disk_public_html_bytes or 0
    logs_bytes   = domain.disk_logs_bytes or 0
    total_bytes  = domain.disk_total_bytes or 0
    return {
        "domain":            domain.domain_name,
        "public_html_mb":    public_bytes // (1024 * 1024),
        "public_html_bytes": public_bytes,
        "logs_mb":           logs_bytes // (1024 * 1024),
        "logs_bytes":        logs_bytes,
        "total_mb":          total_bytes // (1024 * 1024),
        "total_bytes":       total_bytes,
        "calculated_at":     domain.disk_calculated_at.isoformat() if domain.disk_calculated_at else None,
    }


def compute_domain_disk(domain, db: Session) -> dict:
    """
    Calcula el peso real en disco (du -sb) del dominio y lo PERSISTE en BD.
    Caro (recorre todo el árbol): se llama desde el cron 2/día o bajo demanda
    (botón refrescar), NO en cada carga de la lista de dominios.
    """
    import os
    import subprocess
    from datetime import datetime

    base = _domain_owner_dir(domain, db)

    def _du_bytes(path: str) -> int:
        if not os.path.isdir(path):
            return 0
        try:
            r = subprocess.run(
                ["/usr/bin/du", "-sb", "--apparent-size", path],
                capture_output=True, text=True, timeout=120,
            )
            if r.returncode != 0:
                return 0
            return int(r.stdout.split()[0])
        except (subprocess.TimeoutExpired, ValueError, IndexError, FileNotFoundError):
            return 0

    public_bytes = _du_bytes(os.path.join(base, "public_html"))
    total_bytes  = _du_bytes(base)
    logs_bytes   = _du_bytes(os.path.join(base, "logs"))

    domain.disk_public_html_bytes = public_bytes
    domain.disk_logs_bytes        = logs_bytes
    domain.disk_total_bytes       = total_bytes
    domain.disk_calculated_at     = datetime.utcnow()
    db.commit()
    db.refresh(domain)
    return _disk_payload(domain)


@router.get("/domains/{domain_id}/disk")
def get_domain_disk(
    domain_id:   int,
    refresh:     bool = False,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """
    Peso en disco del dominio (public_html / logs / total).

    Por defecto devuelve el valor CACHEADO en BD (instantáneo). Con ?refresh=true
    recalcula con du (caro) y persiste el nuevo valor — para el botón "refrescar"
    de un dominio concreto. Los dominios solo-correo/DNS no tienen web → 0.
    """
    domain = _get_owned_domain(domain_id, db, current_user)
    if not domain:
        raise HTTPException(status_code=404, detail="Dominio no encontrado")
    _check_access(current_user, domain, db)

    if getattr(domain, "mail_dns_only", False):
        return _disk_payload(domain)   # sin web: ceros (o lo último cacheado)

    if refresh:
        return compute_domain_disk(domain, db)
    return _disk_payload(domain)


# ─────────────────────────────────────────────────────────────────────────────
# Suspensión individual de dominio
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/domains/{domain_id}/stats")
def domain_stats(
    domain_id:    int,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """Informe de visitas (GoAccess) del dominio, generado bajo demanda.

    Devuelve un HTML autocontenido (el frontend lo embebe en un iframe). El
    temporal se borra tras el envío.

    `def` y no `async def` a propósito: GoAccess tarda hasta 60 s con logs
    grandes y, dentro de una corrutina, bloqueaba el event loop del único
    worker (el panel entero sin responder). Como `def`, FastAPI lo ejecuta en
    su pool de hilos.
    """
    domain = _get_owned_domain(domain_id, db, current_user)
    if not domain:
        raise HTTPException(status_code=404, detail="Dominio no encontrado")
    _check_access(current_user, domain, db)
    owner = db.query(User).filter(User.id == domain.user_id).first()
    if not owner:
        raise HTTPException(status_code=404, detail="Propietario del dominio no encontrado")

    from scripts.web_stats import generate_goaccess_report, WebStatsError
    try:
        html_path = generate_goaccess_report(owner.username, domain.domain_name)
    except WebStatsError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error generando estadísticas: {e}")

    return FileResponse(
        html_path,
        media_type="text/html",
        background=BackgroundTask(lambda: os.path.exists(html_path) and os.remove(html_path)),
    )


# «Descargar sitio» en segundo plano (scripts/site_download.py): antes el
# .tar.gz se generaba dentro de la petición y una web de varios GB dejaba el
# panel entero sin responder (un solo worker) y acababa cortada por nginx.
@router.post("/domains/{domain_id}/download")
def start_domain_site_download(
    domain_id:    int,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """Empieza a preparar el .tar.gz del dominio (public_html, private, logs)."""
    from scripts import site_download
    domain = _get_owned_domain(domain_id, db, current_user)
    _check_access(current_user, domain, db)
    owner = db.query(User).filter(User.id == domain.user_id).first()
    if not owner:
        raise HTTPException(status_code=404, detail="Propietario del dominio no encontrado")
    try:
        job = site_download.start(domain.id, domain.domain_name,
                                  get_domain_root(owner.username, domain.domain_name),
                                  current_user.id)
    except site_download.SiteDownloadError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"status": "success", "data": job}


@router.get("/domains/{domain_id}/download/{job_id}")
def domain_site_download_status(
    domain_id:    int,
    job_id:       str,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """Progreso de la preparación; al terminar incluye el token de descarga."""
    from scripts import site_download
    domain = _get_owned_domain(domain_id, db, current_user)
    _check_access(current_user, domain, db)
    job = site_download.get(job_id, domain.id)
    if not job:
        raise HTTPException(status_code=404, detail="La descarga ya no existe o ha caducado")
    return {"status": "success", "data": site_download.public(job)}


@router.get("/site-downloads/{job_id}/{token}")
def domain_site_download_file(job_id: str, token: str):
    """Entrega el archivo. Sin JWT: el navegador lo pide con una navegación
    normal (así lo escribe directo a disco, sin cargarlo en memoria) y la
    autorización es el token aleatorio que solo recibe quien lanzó el trabajo
    por el endpoint autenticado. Vale hasta que caduca (1 hora)."""
    from scripts import site_download
    job = site_download.by_token(job_id, token)
    if not job:
        raise HTTPException(status_code=404, detail="Enlace de descarga no válido o caducado")
    return FileResponse(job["path"], media_type="application/gzip", filename=job["filename"])


@router.post("/domains/{domain_id}/suspend")
def suspend_domain(
    domain_id:    int,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """Suspende un dominio individualmente (admin o propietario)"""
    domain = _get_owned_domain(domain_id, db, current_user)
    if not domain:
        raise HTTPException(status_code=404, detail="Dominio no encontrado")
    _check_access(current_user, domain, db)

    if domain.is_suspended:
        return {"status": "ok", "message": "El dominio ya estaba suspendido"}

    try:
        from datetime import datetime
        mgr = DomainSuspendManager()
        result = mgr.suspend_domain(domain.domain_name)
        domain.is_suspended = True
        domain.is_active    = False
        db.commit()
        return {"status": "success", "message": result["message"]}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/domains/{domain_id}/unsuspend")
def unsuspend_domain(
    domain_id:    int,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """Reactiva un dominio suspendido (admin o propietario)"""
    domain = _get_owned_domain(domain_id, db, current_user)
    if not domain:
        raise HTTPException(status_code=404, detail="Dominio no encontrado")
    _check_access(current_user, domain, db)

    if not domain.is_suspended:
        return {"status": "ok", "message": "El dominio no estaba suspendido"}

    try:
        mgr = DomainSuspendManager()
        mgr.unsuspend_domain(domain.domain_name)   # quita la página (aunque no haya copia)
        domain.is_suspended = False
        domain.is_active    = True
        db.commit()
        # La copia .active es de cuando se suspendió: el vhost se rehace con el estado actual
        _regenerate_from_domain(domain, db)
        return {"status": "success", "message": f"Dominio {domain.domain_name} reactivado"}
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))


# ─────────────────────────────────────────────────────────────────────────────
# Autoinstalador de aplicaciones (WordPress, …)
# ─────────────────────────────────────────────────────────────────────────────


class AppInstallRequest(BaseModel):
    app: str = _Field(..., description="Slug de la app: wordpress, laravel, nextcloud")
    admin_user: str = _Field("admin", min_length=2, max_length=60)
    # admin_password/email solo son obligatorios para apps con setup de admin
    # (wordpress, nextcloud). Laravel no los usa. Validamos en el endpoint.
    admin_password: Optional[str] = _Field(None, max_length=128)
    admin_email: Optional[str] = _Field(None, max_length=160)
    # Idioma de WordPress (locale wp-cli, p. ej. es_ES). Default español; se
    # valida/normaliza en el instalador. Ignorado por el resto de apps.
    locale: Optional[str] = _Field(None, max_length=10)


@router.get("/apps/wordpress/locales")
def wordpress_locales(current_user: User = Depends(require_auth)):
    """Idiomas disponibles para instalar WordPress (es_ES es el por defecto)."""
    from scripts.app_installer import WP_LOCALES, WP_DEFAULT_LOCALE
    return {
        "default": WP_DEFAULT_LOCALE,
        "locales": [{"code": c, "label": l} for c, l in WP_LOCALES.items()],
    }


@router.post("/domains/{domain_id}/install-app")
def install_app(
    domain_id:    int,
    payload:      AppInstallRequest,
    current_user: User = Depends(require_auth),
    db:           Session = Depends(get_db),
):
    """
    Instala una aplicación web (1 clic) en el docroot del dominio.
    De momento: WordPress. Crea BD MariaDB + descarga + configura + instala.
    """
    domain = _get_owned_domain(domain_id, db, current_user)
    if getattr(domain, "mail_dns_only", False):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Este dominio es solo correo/DNS (sin web): no se pueden instalar aplicaciones.",
        )
    owner = db.query(User).filter(User.id == domain.user_id).first()
    if not owner:
        raise HTTPException(status_code=409, detail="El dominio no tiene propietario")

    app = (payload.app or "").lower().strip()
    from scripts.app_installer import AppInstaller, SUPPORTED_APPS, RequirementsError
    if app not in SUPPORTED_APPS:
        raise HTTPException(status_code=400, detail=f"App no soportada: {app}")

    # Apps con cuenta de administrador requieren contraseña (mín. 8)
    if app in ("wordpress", "nextcloud", "prestashop"):
        if not payload.admin_password or len(payload.admin_password) < 8:
            raise HTTPException(status_code=400,
                                detail="La contraseña de administrador es obligatoria (mínimo 8 caracteres)")
        # WordPress y PrestaShop necesitan email (PrestaShop entra con el email)
        if app in ("wordpress", "prestashop") and not payload.admin_email:
            raise HTTPException(status_code=400,
                                detail=f"El email de administrador es obligatorio para {SUPPORTED_APPS[app]['name']}")

    # Docroot real del dominio
    docroot = domain.custom_docroot or get_domain_root(owner.username, domain.domain_name) + "/public_html"

    # Reutilizar el ejecutor MariaDB del módulo de bases de datos
    from api.routes.databases import _run_mariadb, MARIADB_ENABLED
    if not MARIADB_ENABLED:
        raise HTTPException(status_code=503, detail="MariaDB no está habilitado; es necesario para instalar apps")

    installer = AppInstaller(run_sql=_run_mariadb)

    # La app se instala con la URL que sirve nginx (dominio canónico www /
    # sin www): si no coinciden, app y nginx se redirigen mutuamente en bucle.
    from scripts.app_installer import public_url
    site_url = public_url(domain.domain_name,
                          getattr(domain, "canonical_domain", None) or "www",
                          bool(getattr(domain, "is_subdomain", False)))

    try:
        if app == "wordpress":
            result = installer.install_wordpress(
                domain=domain.domain_name,
                owner=owner.username,
                docroot=docroot,
                admin_user=payload.admin_user,
                admin_pass=payload.admin_password,
                admin_email=payload.admin_email,
                locale=payload.locale or "es_ES",
                url=site_url,
            )
        elif app == "laravel":
            result = installer.install_laravel(
                domain=domain.domain_name,
                owner=owner.username,
                docroot=docroot,
                url=site_url,
            )
            # Laravel sirve desde /public. Lo resuelve la plantilla nginx
            # 'laravel' (docroot_subdir='public'): aplicarla regenera el vhost
            # con el root correcto, sin tocar el custom_docroot del dominio.
            try:
                _apply_builtin_template(domain, "laravel", owner, db)
            except Exception as ve:
                result["warning"] = f"Laravel instalado; aplica la plantilla 'laravel' para servir desde /public: {ve}"
        elif app == "nextcloud":
            result = installer.install_nextcloud(
                domain=domain.domain_name,
                owner=owner.username,
                docroot=docroot,
                admin_user=payload.admin_user,
                admin_pass=payload.admin_password,
                php_version=domain.php_version,
                url=site_url,
            )
            # Nextcloud requiere reglas nginx específicas (bloquear /data, /config,
            # .well-known, front controller). Aplicar la plantilla 'nextcloud'.
            try:
                _apply_builtin_template(domain, "nextcloud", owner, db)
            except Exception as ve:
                result["warning"] = f"Nextcloud instalado; aplica la plantilla 'nextcloud' manualmente: {ve}"
        elif app == "prestashop":
            result = installer.install_prestashop(
                domain=domain.domain_name,
                owner=owner.username,
                docroot=docroot,
                admin_user=payload.admin_user,
                admin_pass=payload.admin_password,
                admin_email=payload.admin_email,
                php_version=domain.php_version,
                url=site_url,
            )
            try:
                _apply_builtin_template(domain, "prestashop", owner, db)
            except Exception as ve:
                result["warning"] = f"PrestaShop instalado; aplica la plantilla 'prestashop' manualmente: {ve}"
        else:
            raise HTTPException(status_code=400, detail=f"Instalador de '{app}' aún no disponible")
    except HTTPException:
        raise
    except RequirementsError as e:
        # Requisitos no cumplidos (versión/extensiones PHP, dominio no vacío…):
        # error de usuario, mensaje legible sin prefijo de fallo interno.
        raise HTTPException(status_code=422, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error instalando {app}: {e}")

    # Registrar la BD creada por el instalador en el panel (client_databases)
    # El instalador devuelve la BD en result["db"] (WordPress/Laravel) o en result directamente
    _db_info = result.get("db") or result
    if _db_info.get("db_name") and _db_info.get("db_user"):
        try:
            from api.models.models_client_db import ClientDatabase
            from api.routes.databases import _hash_password, _encrypt_password
            existing = db.query(ClientDatabase).filter(
                ClientDatabase.db_name == _db_info["db_name"]
            ).first()
            if not existing:
                _pw = _db_info.get("db_pass", "")
                _suffix = _db_info["db_name"].split("_", 1)[-1] if "_" in _db_info["db_name"] else _db_info["db_name"]
                _usuffix = _db_info["db_user"].split("_", 1)[-1] if "_" in _db_info["db_user"] else _db_info["db_user"]
                client_db = ClientDatabase(
                    user_id=owner.id,
                    domain_id=domain.id,
                    db_name=_db_info["db_name"],
                    db_name_suffix=_suffix,
                    db_user=_db_info["db_user"],
                    db_user_suffix=_usuffix,
                    db_password_hash=_hash_password(_pw),
                    db_password_enc=_encrypt_password(_pw),
                    is_active=True,
                )
                db.add(client_db)
                db.commit()
        except Exception as reg_err:
            import logging
            logging.getLogger(__name__).warning(f"No se pudo registrar BD en panel: {reg_err}")

    return {"status": "success", "message": f"{SUPPORTED_APPS[app]['name']} instalado", "data": result}


# ─────────────────────────────────────────────────────────────────────────────
# Gestión de WordPress instalado (estilo WP Toolkit)
# ─────────────────────────────────────────────────────────────────────────────
def _resolve_docroot_owner(domain_id: int, db: Session, current_user: User):
    """Devuelve (domain, owner_username, docroot) validando propiedad."""
    domain = _get_owned_domain(domain_id, db, current_user)
    owner = db.query(User).filter(User.id == domain.user_id).first()
    if not owner:
        raise HTTPException(status_code=409, detail="El dominio no tiene propietario")
    docroot = domain.custom_docroot or get_domain_root(owner.username, domain.domain_name) + "/public_html"
    return domain, owner.username, docroot


def _wp_guard(docroot: str, owner: str):
    """Lanza 409 si en el docroot no hay un WordPress gestionable."""
    from scripts.wp_manager import detect_app
    det = detect_app(docroot, owner)
    if det.get("app") != "wordpress":
        raise HTTPException(status_code=409,
                            detail="Este dominio no tiene una instalación de WordPress.")


def _wp_cron_job(domain, db):
    """El CronJob del panel que gestiona el wp-cron de este dominio (o None)."""
    from api.models.models_cron import CronJob
    from scripts import wp_manager as wpm
    comment = wpm.wp_cron_comment(domain.domain_name)
    return (db.query(CronJob)
              .filter(CronJob.domain_id == domain.id, CronJob.comment == comment)
              .first())


def _wp_cron_status_db(domain, owner, docroot, db):
    """Estado: DISABLE_WP_CRON en wp-config + CronJob del panel activo."""
    from scripts import wp_manager as wpm
    disabled = wpm.wp_config_cron_disabled(docroot, owner)
    job = _wp_cron_job(domain, db)
    has_cron = job is not None and job.is_active
    return {"optimized": bool(disabled and has_cron),
            "disable_wp_cron": disabled, "system_cron": has_cron,
            "cron_id": job.id if job else None}


def _wp_optimize_cron_db(domain, owner, docroot, db, enable=True):
    """Activa/revierte la optimización. El cron de 5 min se crea como CronJob del
    panel (aparece en /crons, etiqueta 'wp-cron: dominio') y CronManager lo
    materializa en el crontab del usuario. Idempotente."""
    from api.models.models_cron import CronJob
    from scripts.cron_manager import CronManager
    from scripts import wp_manager as wpm

    if enable:
        wpm.wp_config_disable_cron(docroot, owner, True)
        wpm.wp_cron_purge_raw_crontab(owner, docroot)
        job = _wp_cron_job(domain, db)
        if job is None:
            # Minuto ESCALONADO por dominio (no '*/5' fijo): evita que los N
            # WordPress arranquen su wp-cron en el mismo minuto y provoquen un
            # pico de load sincronizado. Ver wp_manager.wp_cron_minute_field.
            job = CronJob(
                user_id=domain.user_id, domain_id=domain.id,
                minute=wpm.wp_cron_minute_field(domain.id),
                hour="*", day="*", month="*", weekday="*",
                command=wpm.wp_cron_command(docroot, domain.php_version),
                comment=wpm.wp_cron_comment(domain.domain_name),
                is_active=True,
            )
            db.add(job); db.commit(); db.refresh(job)
            try:
                CronManager().add_cron(
                    username=owner, cron_id=job.id,
                    minute=job.minute, hour=job.hour, day=job.day,
                    month=job.month, weekday=job.weekday,
                    command=job.command, comment=job.comment or "")
            except Exception:
                pass
        return {"ok": True, "optimized": True,
                "message": f"wp-cron optimizado (cada {wpm.WP_CRON_INTERVAL_MIN} min, escalonado, visible en Cron)."}
    else:
        wpm.wp_config_disable_cron(docroot, owner, False)
        job = _wp_cron_job(domain, db)
        if job is not None:
            try:
                CronManager().remove_cron(owner, job.id)
            except Exception:
                pass
            db.delete(job); db.commit()
        return {"ok": True, "optimized": False,
                "message": "wp-cron restaurado al modo por defecto (por visita)."}


class WpActionRequest(BaseModel):
    kind:       Optional[str] = _Field(None, description="plugin|theme")
    name:       Optional[str] = _Field(None, max_length=120)
    activate:   Optional[bool] = None
    enable:     Optional[bool] = None
    user_login: Optional[str] = _Field(None, max_length=120)
    password:   Optional[str] = _Field(None, max_length=128)
    url:        Optional[str] = _Field(None, max_length=200)
    fix_ids:    Optional[List[str]] = None


@router.get("/domains/{domain_id}/app")
def get_domain_app(domain_id: int,
                         current_user: User = Depends(require_auth),
                         db: Session = Depends(get_db)):
    """Detecta qué app hay instalada en el dominio (y si es gestionable)."""
    _domain, owner, docroot = _resolve_docroot_owner(domain_id, db, current_user)
    from scripts.wp_manager import detect_app
    return {"status": "success", "data": detect_app(docroot, owner)}


@router.get("/domains/{domain_id}/wp/info")
def wp_get_info(domain_id: int,
                      updates: bool = False,
                      current_user: User = Depends(require_auth),
                      db: Session = Depends(get_db)):
    """Resumen del WordPress. ?updates=1 incluye el chequeo de actualizaciones
    (consulta a wordpress.org, más lento); por defecto se omite para que la
    carga inicial sea rápida."""
    _domain, owner, docroot = _resolve_docroot_owner(domain_id, db, current_user)
    _wp_guard(docroot, owner)
    from scripts.wp_manager import wp_info, WpError
    try:
        return {"status": "success", "data": wp_info(docroot, owner, with_updates=updates)}
    except WpError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.get("/domains/{domain_id}/wp/updates")
def wp_get_updates(domain_id: int,
                         current_user: User = Depends(require_auth),
                         db: Session = Depends(get_db)):
    """Solo el resumen de actualizaciones pendientes (consulta la red)."""
    _domain, owner, docroot = _resolve_docroot_owner(domain_id, db, current_user)
    _wp_guard(docroot, owner)
    from scripts.wp_manager import wp_updates_summary, WpError
    try:
        return {"status": "success", "data": wp_updates_summary(docroot, owner)}
    except WpError as e:
        raise HTTPException(status_code=422, detail=str(e))


# ─────────────────────────────────────────────────────────────────────────────
# Staging de WordPress (clonar a staging.{dominio} / push to live / eliminar)
# OJO: declaradas ANTES de /wp/{kind}s y de /wp/{action} para que 'staging' no
# caiga en las rutas genéricas (mismo motivo que /wp/cli).
# ─────────────────────────────────────────────────────────────────────────────
@router.get("/domains/{domain_id}/wp/staging")
def wp_staging_status(domain_id: int,
                            current_user: User = Depends(require_auth),
                            db: Session = Depends(get_db)):
    """Estado del staging del dominio: si existe, sus datos y el job en curso."""
    domain, _owner, _docroot = _resolve_docroot_owner(domain_id, db, current_user)
    from scripts import wp_staging as stg
    return {"status": "success", "data": stg.get_status(domain, db)}


@router.post("/domains/{domain_id}/wp/staging/{op}")
def wp_staging_op(domain_id: int, op: str,
                        background_tasks: BackgroundTasks,
                        request: Request,
                        current_user: User = Depends(require_auth),
                        db: Session = Depends(get_db)):
    """
    Lanza una operación de staging en background (create | push | delete).
    El progreso se consulta por polling en GET /wp/staging. Solo puede haber
    una operación en curso por dominio.
    """
    from scripts import wp_staging as stg
    from api.utils.security_audit import log_audit

    if op not in ("create", "push", "delete"):
        raise HTTPException(status_code=400, detail=f"Operación no soportada: {op}")

    domain, owner, docroot = _resolve_docroot_owner(domain_id, db, current_user)
    if getattr(domain, "staging_of_domain_id", None):
        raise HTTPException(status_code=400,
                            detail="Este dominio ya ES un staging; gestiona el "
                                   "staging desde su dominio live.")
    if stg.job_running(domain.id):
        raise HTTPException(status_code=409,
                            detail="Ya hay una operación de staging en curso para este dominio.")

    existing = (db.query(Domain)
                  .filter(Domain.staging_of_domain_id == domain.id).first())

    if op == "create":
        _wp_guard(docroot, owner)
        from api.routes.databases import MARIADB_ENABLED
        if not MARIADB_ENABLED:
            raise HTTPException(status_code=503,
                                detail="MariaDB no está habilitado; es necesario para clonar la BD.")
        if existing:
            raise HTTPException(status_code=409,
                                detail=f"Ya existe un staging: {existing.domain_name}")
        stg_name = stg.staging_name_for(domain.domain_name)
        if db.query(Domain).filter(Domain.domain_name == stg_name).first():
            raise HTTPException(status_code=409,
                                detail=f"Ya existe un dominio «{stg_name}» en el panel.")
        # El staging cuenta como un dominio más del usuario (límite del plan).
        user = db.query(User).filter(User.id == domain.user_id).first()
        if user and user.domains_limit and user.domains_limit > 0:
            count = db.query(Domain).filter(Domain.user_id == user.id).count()
            if count >= user.domains_limit:
                raise HTTPException(status_code=403,
                                    detail=f"Límite de dominios alcanzado ({count}/{user.domains_limit}); "
                                           "el staging cuenta como un dominio.")
        stg._job_init(domain.id, "create", stg.CREATE_STEPS)
        background_tasks.add_task(stg.run_create, domain.id)

    elif op == "push":
        if not existing:
            raise HTTPException(status_code=404,
                                detail="Este dominio no tiene un staging que volcar.")
        _wp_guard(docroot, owner)
        stg._job_init(domain.id, "push", stg.PUSH_STEPS)
        background_tasks.add_task(stg.run_push, domain.id)

    else:  # delete
        if not existing:
            raise HTTPException(status_code=404,
                                detail="Este dominio no tiene un staging que eliminar.")
        stg._job_init(domain.id, "delete", stg.DELETE_STEPS)
        background_tasks.add_task(stg.run_delete, domain.id)

    log_audit(db, user=current_user, category="wp", action=f"staging-{op}",
              target=domain.domain_name, request=request, success=True)
    return {"status": "success", "data": {"op": op, "job": stg.job_status(domain.id)}}


# ─────────────────────────────────────────────────────────────────────────────
# Actualización segura de WordPress (checkpoint + verificación + rollback).
# OJO: declaradas ANTES de /wp/{kind}s y de /wp/{action} (mismo motivo que
# /wp/staging y /wp/cli).
# ─────────────────────────────────────────────────────────────────────────────
@router.get("/domains/{domain_id}/wp/safe-update")
def wp_safe_update_status(domain_id: int,
                                current_user: User = Depends(require_auth),
                                db: Session = Depends(get_db)):
    """Estado: toggle de auto-update, job en curso e historial de ejecuciones."""
    domain, _owner, _docroot = _resolve_docroot_owner(domain_id, db, current_user)
    from scripts import wp_safe_update as swu
    return {"status": "success", "data": swu.get_status(domain, db)}


@router.post("/domains/{domain_id}/wp/safe-update")
def wp_safe_update_run(domain_id: int,
                             background_tasks: BackgroundTasks,
                             request: Request,
                             current_user: User = Depends(require_auth),
                             db: Session = Depends(get_db)):
    """
    Lanza una actualización segura en background: sonda de salud → checkpoint
    (tar + dump) → update core/plugins/temas → verificación → rollback
    automático si el sitio se rompe. Progreso por polling en GET.
    """
    from scripts import wp_safe_update as swu
    from scripts import wp_staging as stg
    from api.utils.security_audit import log_audit

    domain, owner, docroot = _resolve_docroot_owner(domain_id, db, current_user)
    _wp_guard(docroot, owner)
    if swu.job_running(domain.id):
        raise HTTPException(status_code=409,
                            detail="Ya hay una actualización en curso para este dominio.")
    if stg.job_running(domain.id):
        raise HTTPException(status_code=409,
                            detail="Hay una operación de staging en curso; espera a que termine.")
    from api.routes.databases import MARIADB_ENABLED
    if not MARIADB_ENABLED:
        raise HTTPException(status_code=503,
                            detail="MariaDB no está habilitado; es necesario para el checkpoint.")

    swu._job_init(domain.id, swu.STEPS)
    background_tasks.add_task(swu.run_safe_update, domain.id, "manual")
    log_audit(db, user=current_user, category="wp", action="safe-update",
              target=domain.domain_name, request=request, success=True)
    return {"status": "success", "data": {"job": swu.job_status(domain.id)}}


class WpAutoUpdateRequest(BaseModel):
    enable: bool


@router.post("/domains/{domain_id}/wp/safe-update/auto")
def wp_safe_update_auto(domain_id: int,
                              payload: WpAutoUpdateRequest,
                              request: Request,
                              current_user: User = Depends(require_auth),
                              db: Session = Depends(get_db)):
    """Activa/desactiva el auto-update nocturno (pase diario ~04:30 del panel)."""
    from api.utils.security_audit import log_audit
    domain, owner, docroot = _resolve_docroot_owner(domain_id, db, current_user)
    if payload.enable:
        _wp_guard(docroot, owner)
    domain.wp_auto_update = payload.enable
    db.commit()
    log_audit(db, user=current_user, category="wp",
              action=f"auto-update-{'on' if payload.enable else 'off'}",
              target=domain.domain_name, request=request, success=True)
    return {"status": "success",
            "data": {"auto_update": payload.enable},
            "message": ("Actualizaciones automáticas activadas (pase nocturno con "
                        "checkpoint y rollback)." if payload.enable
                        else "Actualizaciones automáticas desactivadas.")}


@router.get("/domains/{domain_id}/wp/{kind}s")
def wp_list_items(domain_id: int, kind: str,
                        current_user: User = Depends(require_auth),
                        db: Session = Depends(get_db)):
    """Lista plugins o temas (kind = 'plugin' | 'theme')."""
    if kind not in ("plugin", "theme"):
        raise HTTPException(status_code=400, detail="kind debe ser plugin o theme")
    _domain, owner, docroot = _resolve_docroot_owner(domain_id, db, current_user)
    _wp_guard(docroot, owner)
    from scripts.wp_manager import wp_list, WpError
    try:
        return {"status": "success", "data": wp_list(docroot, owner, kind)}
    except WpError as e:
        raise HTTPException(status_code=422, detail=str(e))


class WpCliRequest(BaseModel):
    command: str = _Field(..., max_length=2000,
                          description="Comando wp-cli, con o sin el 'wp' inicial")


# OJO: declarado ANTES de /wp/{action} para que 'cli' no caiga en la ruta genérica.
@router.post("/domains/{domain_id}/wp/cli")
def wp_cli_console(domain_id: int,
                         payload: WpCliRequest,
                         request: Request,
                         current_user: User = Depends(require_auth),
                         db: Session = Depends(get_db)):
    """
    Consola WP-CLI del dominio (estilo Plesk). Ejecuta el comando SIEMPRE como
    el usuario del dominio (mismo privilegio que su propio PHP; nunca root).
    Flags que salen del dominio (--path/--ssh/--http/--require/--exec) y
    comandos interactivos están bloqueados. Cada comando queda en el audit log.
    """
    from scripts.wp_manager import wp_cli_run, WpError
    from api.utils.security_audit import log_audit

    domain, owner, docroot = _resolve_docroot_owner(domain_id, db, current_user)
    _wp_guard(docroot, owner)
    try:
        data = wp_cli_run(docroot, owner, payload.command)
    except WpError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error ejecutando wp-cli: {e}")

    log_audit(db, user=current_user, category="wpcli", action="run",
              target=domain.domain_name, after={"command": data["command"],
                                                "rc": data["rc"]},
              request=request, success=data["rc"] == 0,
              error=None if data["rc"] == 0 else (data["stderr"] or "")[:500])
    return {"status": "success", "data": data}


@router.get("/domains/{domain_id}/wp/cli-history")
def wp_cli_history(domain_id: int,
                         limit: int = 30,
                         current_user: User = Depends(require_auth),
                         db: Session = Depends(get_db)):
    """
    Historial de comandos WP-CLI ejecutados en este dominio (del audit log).
    Visible para el dueño del dominio y para admin — el mismo control de acceso
    que la consola: _resolve_docroot_owner ya valida la propiedad.
    """
    import json as _json
    from api.models.models_security import SecurityAuditLog

    domain, _owner, _docroot = _resolve_docroot_owner(domain_id, db, current_user)

    rows = (db.query(SecurityAuditLog)
              .filter(SecurityAuditLog.category == "wpcli",
                      SecurityAuditLog.target == domain.domain_name)
              .order_by(SecurityAuditLog.created_at.desc())
              .limit(min(max(limit, 1), 100)).all())
    history = []
    for r in rows:
        command, rc = None, None
        try:
            payload = _json.loads(r.after) if r.after else {}
            command, rc = payload.get("command"), payload.get("rc")
        except (ValueError, TypeError):
            pass
        history.append({
            "id":         r.id,
            "command":    command,
            "rc":         rc,
            "success":    r.success,
            "user":       r.user_label,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        })
    return {"status": "success", "data": history}


@router.post("/domains/{domain_id}/wp/{action}")
def wp_action(domain_id: int, action: str,
                    payload: WpActionRequest,
                    current_user: User = Depends(require_auth),
                    db: Session = Depends(get_db)):
    """Ejecuta una acción de gestión sobre el WordPress del dominio."""
    _domain, owner, docroot = _resolve_docroot_owner(domain_id, db, current_user)
    _wp_guard(docroot, owner)
    import scripts.wp_manager as wpm
    from scripts.wp_manager import WpError
    try:
        if action == "update-core":
            data = wpm.wp_update_core(docroot, owner)
        elif action == "update-items":
            if payload.kind not in ("plugin", "theme"):
                raise HTTPException(status_code=400, detail="kind debe ser plugin o theme")
            data = wpm.wp_update_items(docroot, owner, payload.kind, payload.name)
        elif action == "toggle-item":
            if payload.kind not in ("plugin", "theme") or not payload.name:
                raise HTTPException(status_code=400, detail="kind y name son obligatorios")
            data = wpm.wp_toggle_item(docroot, owner, payload.kind, payload.name,
                                      bool(payload.activate))
        elif action == "delete-item":
            if payload.kind not in ("plugin", "theme") or not payload.name:
                raise HTTPException(status_code=400, detail="kind y name son obligatorios")
            data = wpm.wp_delete_item(docroot, owner, payload.kind, payload.name)
        elif action == "flush-permalinks":
            data = wpm.wp_flush_permalinks(docroot, owner)
        elif action == "maintenance":
            data = wpm.wp_maintenance(docroot, owner, bool(payload.enable))
        elif action == "regenerate-salts":
            data = wpm.wp_regenerate_salts(docroot, owner)
        elif action == "flush-cache":
            data = wpm.wp_flush_cache(docroot, owner)
        elif action == "cron-status":
            data = _wp_cron_status_db(_domain, owner, docroot, db)
        elif action == "hardening-status":
            data = wpm.wp_hardening_status(docroot, owner)
        elif action == "hardening-apply":
            fix_ids = payload.fix_ids if getattr(payload, "fix_ids", None) else None
            data = wpm.wp_hardening_apply(docroot, owner, fix_ids)
        elif action == "optimize-cron":
            en = True if payload.enable is None else bool(payload.enable)
            data = _wp_optimize_cron_db(_domain, owner, docroot, db, enable=en)
        elif action == "admin-users":
            data = {"users": wpm.wp_admin_users(docroot, owner)}
        elif action == "reset-password":
            if not payload.user_login:
                raise HTTPException(status_code=400, detail="user_login es obligatorio")
            data = wpm.wp_reset_password(docroot, owner, payload.user_login, payload.password)
        elif action == "set-url":
            if not payload.url:
                raise HTTPException(status_code=400, detail="url es obligatoria")
            data = wpm.wp_set_url(docroot, owner, payload.url)
        elif action == "login-link":
            if not payload.user_login:
                raise HTTPException(status_code=400, detail="user_login es obligatorio")
            data = wpm.wp_login_link(docroot, owner, payload.user_login)
        else:
            raise HTTPException(status_code=400, detail=f"Acción no soportada: {action}")
        return {"status": "success", "data": data}
    except HTTPException:
        raise
    except WpError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error en acción WP: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# Composer — dependencias PHP del proyecto del cliente (require/remove/update/…)
# El binario composer es del sistema (solo admin lo actualiza vía self-update);
# aquí SOLO se gestionan las dependencias del docroot, como el usuario del dominio.
# ─────────────────────────────────────────────────────────────────────────────
class ComposerActionRequest(BaseModel):
    package: Optional[str] = _Field(None, max_length=180,
                                    description="vendor/paquete, p. ej. phpmailer/phpmailer")
    dev:     Optional[bool] = False
    dir:     Optional[str] = _Field(None, max_length=300,
                                    description="Carpeta de trabajo relativa a la raíz del "
                                                "dominio (public_html, private, private/api…)")


def _composer_ctx(domain_id: int, rel_dir: Optional[str], db: Session, current_user: User):
    """(owner, carpeta de trabajo real, docroot, php_version, raíz del dominio).
    Valida propiedad (_get_owned_domain) y que la carpeta caiga dentro de
    public_html/ o private/ del dominio (realpath: sin '..' ni symlinks fuera)."""
    domain, owner, docroot = _resolve_docroot_owner(domain_id, db, current_user)
    from scripts.composer_manager import resolve_workdir, ComposerError
    domain_root = get_domain_root(owner, domain.domain_name)
    try:
        workdir = resolve_workdir(domain_root, docroot, rel_dir)
    except ComposerError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return owner, workdir, docroot, domain.php_version, domain_root


@router.get("/domains/{domain_id}/composer/locations")
def composer_get_locations(domain_id: int,
                           current_user: User = Depends(require_auth),
                           db: Session = Depends(get_db)):
    """Carpetas donde se puede usar Composer (public_html, private, subcarpetas
    con composer.json) y la que conviene preseleccionar."""
    domain, owner, docroot = _resolve_docroot_owner(domain_id, db, current_user)
    from scripts.composer_manager import composer_locations
    return {"status": "success",
            "data": composer_locations(get_domain_root(owner, domain.domain_name), docroot)}


@router.get("/domains/{domain_id}/composer/status")
def composer_get_status(domain_id: int, dir: Optional[str] = None,
                        current_user: User = Depends(require_auth),
                        db: Session = Depends(get_db)):
    """Estado de Composer en la carpeta de trabajo: composer.json/lock/vendor + versión."""
    owner, workdir, docroot, php_ver, _root = _composer_ctx(domain_id, dir, db, current_user)
    from scripts.composer_manager import composer_status, is_public, ComposerError
    try:
        data = composer_status(workdir, owner, php_ver)
        data["public"] = is_public(workdir, docroot)
        return {"status": "success", "data": data}
    except ComposerError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.get("/domains/{domain_id}/composer/packages")
def composer_get_packages(domain_id: int, dir: Optional[str] = None,
                          current_user: User = Depends(require_auth),
                          db: Session = Depends(get_db)):
    """Paquetes instalados (vendor/) con su versión."""
    owner, workdir, _docroot, php_ver, _root = _composer_ctx(domain_id, dir, db, current_user)
    from scripts.composer_manager import composer_packages, ComposerError
    try:
        return {"status": "success", "data": composer_packages(workdir, owner, php_ver)}
    except ComposerError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.post("/domains/{domain_id}/composer/{action}")
def composer_action(domain_id: int, action: str,
                    payload: ComposerActionRequest,
                    current_user: User = Depends(require_auth),
                    db: Session = Depends(get_db)):
    """Ejecuta una acción Composer sobre el proyecto del dominio.

    action: require | remove | update | install
    Body: {package?: "vendor/nombre", dev?: bool}
      - require/remove: package obligatorio.
      - update: package opcional (sin él, actualiza todo el proyecto).
      - install: instala lo declarado en composer.json/lock.
    dir: carpeta de trabajo (ver _composer_ctx); sin ella, el docroot.
    Es `def` (no async): composer tarda minutos y un subprocess bloqueante en una
    corrutina congelaba el panel entero (1 worker) mientras duraba.
    """
    owner, workdir, _docroot, php_ver, _root = _composer_ctx(
        domain_id, payload.dir, db, current_user)
    import scripts.composer_manager as cm
    from scripts.composer_manager import ComposerError
    try:
        if action == "require":
            if not payload.package:
                raise HTTPException(status_code=400, detail="package es obligatorio")
            data = cm.composer_require(workdir, owner, payload.package, bool(payload.dev),
                                       php_version=php_ver)
        elif action == "remove":
            if not payload.package:
                raise HTTPException(status_code=400, detail="package es obligatorio")
            data = cm.composer_remove(workdir, owner, payload.package, php_version=php_ver)
        elif action == "update":
            data = cm.composer_update(workdir, owner, payload.package or None,
                                      php_version=php_ver)
        elif action == "install":
            data = cm.composer_install(workdir, owner, php_version=php_ver)
        else:
            raise HTTPException(status_code=400, detail=f"Acción no soportada: {action}")
        return {"status": "success", "data": data}
    except HTTPException:
        raise
    except ComposerError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error en acción Composer: {e}")
