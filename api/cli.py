"""
CLI utilitario para SVQPanel.

Uso típico (desde systemd timer):
    /opt/svqpanel/venv/bin/python -m api.cli refresh_ip_lists
"""

import os
import sys
import argparse
import logging
from datetime import datetime, timedelta

from api.models.database import SessionLocal, load_all_models
# Cargar TODOS los modelos para que SQLAlchemy pueda resolver las FK y las
# relationships por nombre (ej. Domain → 'GitDeployment', User → 'CronJob').
# Sin esto, el primer query()/flush() casca con InvalidRequestError.
load_all_models()
from api.models.models_security import IpList, SecurityAuditLog
from api.models.models_domain import Domain
from api.models.models_user import User
from api.utils import ip_list_fetcher, nftables_helper as nft

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger("svqpanel-cli")


def cmd_refresh_ip_lists(force: bool = False) -> int:
    """
    Refresca TODAS las IpList habilitadas (fetch + parse), actualiza estado
    en BD, regenera svqpanel-iplists.nft con todas las activas y recarga
    nftables una sola vez al final.

    El flag --force solo afecta a si imprimimos "no tocaba aún"; siempre
    refetcheamos todas porque necesitamos las entradas para regenerar
    el archivo entero. Si una lista falla, conservamos su última versión
    aceptada en BD (sha256_last) pero queda fuera del archivo regenerado
    esta corrida — la siguiente ejecución reintentará.
    """
    db = SessionLocal()
    try:
        enabled = db.query(IpList).filter(IpList.enabled.is_(True)).all()
        if not enabled:
            logger.info("No hay listas IP habilitadas.")
            content = ip_list_fetcher.regenerate_iplists_nft([])
            ip_list_fetcher.write_iplists_nft(content)
            ok, msg = nft.reload_nftables()
            return 0 if ok else 1

        logger.info(f"Listas habilitadas: {len(enabled)}")

        active_tuples = []
        now = datetime.utcnow()

        for il in enabled:
            due = (
                force
                or il.last_success_at is None
                or now >= il.last_success_at + timedelta(hours=il.refresh_interval_hours)
            )
            logger.info(f"  - {il.name}  due={due}  url={il.url}")

            v4, v6, err = ip_list_fetcher.refresh_one(il)
            db.commit()

            # refresh_one ya devuelve los CIDRs parseados aunque el sha no cambie
            # ("unchanged"); no hace falta re-descargar. Solo saltamos ante error real.
            if err == "unchanged":
                logger.info(f"      sha256 sin cambios → usando CIDRs ya parseados")
            elif err:
                logger.warning(f"      ERROR: {err}")
                continue

            logger.info(f"      v4={len(v4)} v6={len(v6)}")
            active_tuples.append((il, v4, v6))

        # Regen + reload
        content = ip_list_fetcher.regenerate_iplists_nft(active_tuples)
        ip_list_fetcher.write_iplists_nft(content)

        ok, msg = nft.reload_nftables()
        if not ok:
            logger.error(f"Reload nftables falló: {msg}")
        else:
            logger.info(f"nftables recargado OK ({len(active_tuples)} listas activas)")

        # Audit
        entry = SecurityAuditLog(
            user_label = "cron",
            category   = "iplist",
            action     = "refresh_all",
            target     = f"{len(active_tuples)}/{len(enabled)} listas regeneradas",
            success    = ok,
            error      = None if ok else msg,
        )
        db.add(entry)
        db.commit()
        return 0 if ok else 1

    except Exception as e:
        logger.exception(f"refresh_ip_lists falló: {e}")
        return 2
    finally:
        db.close()


def cmd_refresh_domain_stats() -> int:
    """
    Recalcula disk_usage (MB) de cada dominio midiendo su public_html.
    Se ejecuta desde el timer svqpanel-domain-stats.timer (cada 4 horas).
    """
    import os
    import subprocess

    def _du_mb(path: str) -> int:
        if not os.path.isdir(path):
            return 0
        try:
            r = subprocess.run(
                ["/usr/bin/du", "-sb", "--apparent-size", path],
                capture_output=True, text=True, timeout=120,
            )
            if r.returncode != 0:
                return 0
            return int(r.stdout.split()[0]) // (1024 * 1024)
        except Exception:
            return 0

    db = SessionLocal()
    try:
        domains = db.query(Domain).filter(Domain.is_active == True).all()  # noqa: E712
        updated = 0
        for d in domains:
            mb = _du_mb(d.public_html)
            d.disk_usage = mb
            updated += 1
            logger.info(f"  {d.domain_name:40s} {mb} MB")
        db.commit()
        logger.info(f"disk_usage actualizado para {updated} dominios")
        return 0
    except Exception as e:
        logger.exception(f"refresh_domain_stats falló: {e}")
        db.rollback()
        return 2
    finally:
        db.close()


def cmd_refresh_ssl_expires() -> int:
    """
    Lee la fecha de expiración real de cada certificado Let's Encrypt
    (openssl x509 -enddate) y la sincroniza en la BD (Domain.ssl_expires).
    Se ejecuta desde el timer svqpanel-ssl-check.timer (diario a las 05:00).
    """
    import subprocess
    import re

    def _cert_expiry(domain: str):
        """Devuelve datetime de expiración o None si no existe/falla."""
        from scripts.ssl_paths import existing_cert
        cert = existing_cert(domain)   # propio (subido) o Let's Encrypt
        if not cert:
            return None
        try:
            r = subprocess.run(
                ["/usr/bin/openssl", "x509", "-enddate", "-noout", "-in", cert],
                capture_output=True, text=True, timeout=10,
            )
            # notAfter=May 28 12:00:00 2026 GMT
            m = re.search(r"notAfter=(.+)", r.stdout)
            if not m:
                return None
            from datetime import datetime
            return datetime.strptime(m.group(1).strip(), "%b %d %H:%M:%S %Y %Z")
        except Exception:
            return None

    db = SessionLocal()
    try:
        domains = db.query(Domain).filter(Domain.ssl_enabled == True).all()  # noqa: E712
        updated = expiring_soon = 0
        now = datetime.utcnow()
        for d in domains:
            expiry = _cert_expiry(d.domain_name)
            if expiry is None:
                continue
            d.ssl_expires = expiry
            updated += 1
            days_left = (expiry - now).days
            if days_left <= 15:
                expiring_soon += 1
                logger.warning(f"  SSL PRONTO A VENCER: {d.domain_name} — {days_left} días")
            else:
                logger.info(f"  {d.domain_name:40s} expira {expiry.date()} ({days_left}d)")
        db.commit()
        logger.info(f"ssl_expires actualizado para {updated} dominios ({expiring_soon} próximos a vencer)")

        # Mirar el disco no basta: el cert puede estar renovado y el servicio
        # seguir sirviendo el viejo (Postfix con el mapa SNI sin regenerar).
        for check in (_check_served_mail_certs, _check_renewals_failing):
            try:
                check(db)
                db.commit()
            except Exception as e:
                logger.exception(f"{check.__name__} falló: {e}")
                db.rollback()
        return 0
    except Exception as e:
        logger.exception(f"refresh_ssl_expires falló: {e}")
        db.rollback()
        return 2
    finally:
        db.close()


def _notify_admins_upsert(db, level, title, message, dedup_key):
    """
    Como _notify_all_admins, pero si ya hay un aviso NO leído con esa clave le
    actualiza el texto (la lista de dominios afectados cambia de un día a otro).
    """
    from api.models.models_notification import Notification
    pending = db.query(Notification).filter(
        Notification.dedup_key == dedup_key,
        Notification.is_read == False,  # noqa: E712
    ).all()
    for n in pending:
        n.level, n.title, n.message = level, title, message
    _notify_all_admins(db, level, title, message, dedup_key)


def _check_served_mail_certs(db) -> None:
    """
    Compara el cert que SIRVEN Postfix/Dovecot para cada mail.{dominio} con el
    de disco. Si hay desfase, lanza el deploy-hook (regenera SNI + recarga) y
    vuelve a comprobar. Avisa a los admins: warning si se autocorrigió (señal de
    que el hook no está actuando), danger si sigue mal.
    """
    from scripts.mail_tls_manager import served_cert_mismatches, run_renewal_hook

    key = "mail_cert_desfase"
    bad = served_cert_mismatches()
    if not bad:
        _notify_all_admins(db, None, None, None, key)
        return

    hosts = sorted({b["host"] for b in bad})
    logger.warning(f"  CERT DE CORREO DESFASADO en {len(hosts)} host(s): {', '.join(hosts)} — regenerando SNI")
    run_renewal_hook()
    still = served_cert_mismatches()
    if still:
        left = sorted({f'{b["host"]}:{b["port"]}' for b in still})
        logger.error(f"  siguen desfasados tras regenerar: {', '.join(left)}")
        _notify_admins_upsert(
            db, "danger", "Correo sirviendo certificados antiguos",
            f"Postfix/Dovecot siguen presentando un certificado distinto al de "
            f"disco en: {', '.join(left)}. Los clientes de correo pueden ver "
            f"'certificado no de confianza'. Revisa /etc/postfix/svqpanel_sni y "
            f"/etc/dovecot/conf.d/99-svqpanel-sni.conf.",
            key)
    else:
        logger.info("  desfase corregido")
        _notify_admins_upsert(
            db, "warning", "Certificados de correo corregidos automáticamente",
            f"Postfix/Dovecot servían un certificado antiguo en {len(hosts)} "
            f"host(s) ({', '.join(hosts[:10])}{'…' if len(hosts) > 10 else ''}) y se "
            f"han recargado. No debería pasar: revisa que exista el hook "
            f"/etc/letsencrypt/renewal-hooks/deploy/svqpanel-reload.sh.",
            key)


def _check_renewals_failing(db, days: int = 14) -> None:
    """
    Certbot renueva a ~30 días del vencimiento. Un cert en disco con <= `days`
    días significa que la renovación lleva semanas fallando (casi siempre porque
    el DNS del dominio ya no apunta aquí). Mira TODOS los certs de
    /etc/letsencrypt/live, no solo los dominios del panel (mail./webmail./staging.
    tienen su propio cert).
    """
    import glob
    import os
    import subprocess

    key = "ssl_renovacion_fallando"
    now = datetime.utcnow()
    failing = []
    for cert in sorted(glob.glob("/etc/letsencrypt/live/*/cert.pem")):
        name = os.path.basename(os.path.dirname(cert))
        try:
            r = subprocess.run(["/usr/bin/openssl", "x509", "-enddate", "-noout", "-in", cert],
                               capture_output=True, text=True, timeout=10)
            exp = datetime.strptime(r.stdout.split("=", 1)[1].strip(), "%b %d %H:%M:%S %Y %Z")
        except Exception:
            continue
        left = (exp - now).days
        if left <= days:
            failing.append((left, name))

    # Email además de la campana: el aviso in-app estuvo semanas sin leer
    # mientras caducaban 8 certs (oct 2026). Deduplicado por cert y estado.
    try:
        from scripts.alerts_manager import notify_ssl_renewals_failing
        notify_ssl_renewals_failing(db, failing)
    except Exception as e:
        logger.warning(f"  no se pudo enviar el email de renovaciones fallidas: {e}")
        db.rollback()

    if not failing:
        _notify_all_admins(db, None, None, None, key)
        return

    failing.sort()
    detail = ", ".join(f"{n} ({'caducado' if d < 0 else f'{d}d'})" for d, n in failing)
    logger.warning(f"  RENOVACIÓN SSL FALLANDO: {detail}")
    _notify_admins_upsert(
        db, "danger" if failing[0][0] < 3 else "warning",
        f"{len(failing)} certificado(s) SSL no se renuevan",
        f"Certbot no consigue renovarlos: {detail}. Suele ser que el DNS del "
        f"dominio ya no apunta a este servidor (Cloudflare, cambio de hosting, "
        f"registro borrado). Ver el motivo con: certbot renew --cert-name NOMBRE "
        f"--dry-run. Si el dominio ya no se aloja aquí: certbot delete --cert-name NOMBRE.",
        key)


QUOTA_EMAIL_EVERY_DAYS = 7


def _quota_email(db, user, title, message, dedup_key):
    """Además del aviso del panel, manda email al usuario: quien solo usa
    SFTP nunca ve el panel, y SFTP solo devuelve un FAILURE genérico al llenar
    la cuota. Como mucho uno cada QUOTA_EMAIL_EVERY_DAYS por umbral (se mira
    si ya hubo aviso con esa clave, leído o no, en ese plazo). Sin SMTP del
    panel o sin email del usuario no hace nada."""
    from api.models.models_notification import Notification
    if not (user.email or "").strip():
        return
    since = datetime.utcnow() - timedelta(days=QUOTA_EMAIL_EVERY_DAYS)
    recent = (db.query(Notification.id)
                .filter(Notification.user_id == user.id,
                        Notification.dedup_key == dedup_key,
                        Notification.created_at >= since)
                .first())
    if recent:
        return
    try:
        from scripts.panel_mailer import send_panel_email
        send_panel_email(db, to=user.email.strip(), subject=title,
                         body_text=f"Hola {user.username},\n\n{message}\n")
    except Exception as e:
        logger.info(f"  sin email de cuota a {user.username}: {e}")


def _eval_quota_notifications(db, user, kind, used_mb, quota_mb):
    """
    Genera/limpia avisos para un recurso (kind = 'disco' o 'tráfico').
    - >=90% y <100%  → aviso warning (dedup_key quota_<kind>_90)
    - >=100%         → aviso danger  (dedup_key quota_<kind>_100)
    - <90%           → limpia ambos
    quota_mb == 0 significa ilimitado: no se avisa de nada.
    """
    from scripts.notify import create_notification, clear_notification

    key90  = f"quota_{kind}_90"
    key100 = f"quota_{kind}_100"
    label  = "disco" if kind == "disco" else "tráfico"

    if not quota_mb or quota_mb <= 0:
        clear_notification(db, user.id, key90)
        clear_notification(db, user.id, key100)
        return

    pct = (used_mb / quota_mb) * 100

    if pct >= 100:
        clear_notification(db, user.id, key90)
        title = f"Cuota de {label} superada"
        msg = (f"Has alcanzado el 100% de tu cuota de {label} "
               f"({used_mb} MB de {quota_mb} MB). No podrás crear nuevos "
               f"recursos hasta liberar espacio.")
        if kind == "disco":
            msg += (" Mientras tanto fallarán las subidas por SFTP/FTP y las "
                    "escrituras de la web.")
        _quota_email(db, user, title, msg, key100)
        create_notification(db, user.id, "danger", title, msg, dedup_key=key100)
    elif pct >= 90:
        clear_notification(db, user.id, key100)
        title = f"Cuota de {label} casi llena"
        msg = (f"Estás usando el {pct:.0f}% de tu cuota de {label} "
               f"({used_mb} MB de {quota_mb} MB). Considera liberar espacio.")
        _quota_email(db, user, title, msg, key90)
        create_notification(db, user.id, "warning", title, msg, dedup_key=key90)
    else:
        clear_notification(db, user.id, key90)
        clear_notification(db, user.id, key100)


def cmd_sync_quotas() -> int:
    """
    Reaplica en el SO la cuota de disco de TODAS las cuentas (no admin) y marca
    sus carpetas de correo con el project id (= uid) para que el correo cuente.

    Por qué existe: las cuotas ext4 se activan en el PRIMER REINICIO tras el
    install (hook del initramfs: el feature project solo se activa con el FS
    desmontado). Las cuentas creadas antes de ese reinicio guardaban su límite
    en BD pero setquota no podía aplicarlo → quedaban SIN límite real hasta que
    alguien pulsara "aplicar cuota" una a una. Corre en cada arranque
    (svqpanel-quota-sync.service). Idempotente.

    Limitación: los ficheros de correo creados ANTES de activar el project quota
    no aceptan chattr -p (inodos previos al feature); esas carpetas se avisan y
    hay que reescribir su maildir (ver updates/0053).
    """
    import os
    import pwd
    import subprocess
    from scripts.quota_manager import QuotaManager

    qm = QuotaManager()
    if not qm.is_quota_active():
        print(f"· Cuotas no activas en {qm.mount}: nada que sincronizar "
              "(se activan tras el primer reinicio del servidor)")
        return 0

    db = SessionLocal()
    applied, failed, tagged, untagged = 0, [], 0, []
    try:
        for u in db.query(User).all():
            if u.is_admin or u.role == "admin":
                continue
            try:
                uid = pwd.getpwnam(u.username).pw_uid
            except KeyError:
                continue  # sin usuario de sistema (cuenta a medio crear/borrar)
            try:
                qm.set_quota(u.username, u.disk_quota_mb or 0)
                applied += 1
            except Exception as e:
                failed.append(f"{u.username}: {e}")

            mail_root = f"/home/{u.username}/mail"
            if not os.path.isdir(mail_root):
                continue
            for name in sorted(os.listdir(mail_root)):
                d = os.path.join(mail_root, name)
                if not os.path.isdir(d):
                    continue
                cur = subprocess.run(["lsattr", "-pd", d], capture_output=True, text=True)
                if cur.returncode == 0 and cur.stdout.split()[:1] == [str(uid)]:
                    continue  # ya marcada
                r = subprocess.run(["chattr", "-p", str(uid), "+P", d],
                                   capture_output=True, text=True)
                if r.returncode == 0:
                    tagged += 1
                else:
                    untagged.append(d)
    finally:
        db.close()

    print(f"✓ Cuotas aplicadas: {applied} cuentas · correo marcado: {tagged} carpetas")
    for f in failed:
        print(f"  ✗ {f}")
    for d in untagged:
        print(f"  ⚠ {d}: no admite el project id (creada antes de activar las cuotas); "
              "su correo no cuenta en el disco hasta reescribir el maildir")
    return 1 if failed else 0


def cmd_refresh_user_stats() -> int:
    """
    Para cada usuario con home_dir definido, recalcula disk_used_mb y
    traffic_used_mb_month (mes en curso) parseando /home/{user}/web/.
    Genera avisos de cuota al 90%/100%.
    """
    from scripts.user_stats import compute_user_stats

    db = SessionLocal()
    try:
        from api.models.models_client_db import ClientDatabase
        from sqlalchemy import func
        # Refrescar el tamaño real de cada BD desde information_schema (las BD
        # viven en /var/lib/mysql, fuera del home, y el du no las ve).
        try:
            from api.routes.databases import _run_mariadb
            out = _run_mariadb(
                "SELECT table_schema, ROUND(SUM(data_length+index_length)/1048576,2) "
                "FROM information_schema.tables WHERE table_schema NOT IN "
                "('mysql','information_schema','performance_schema','sys') "
                "GROUP BY table_schema;")
            sizes = {}
            for line in (out or "").strip().splitlines():
                p = line.strip().split("\t")
                if len(p) == 2:
                    try:
                        sizes[p[0]] = float(p[1])
                    except ValueError:
                        pass
            for cdb in db.query(ClientDatabase).all():
                if cdb.db_name in sizes:
                    cdb.size_mb = int(sizes[cdb.db_name])
            db.commit()
        except Exception as e:
            logger.warning(f"no se pudo refrescar tamaño de BD: {e}")

        # Tamaño de BD por usuario (sumar size_mb de sus ClientDatabase).
        db_sizes = dict(
            db.query(ClientDatabase.user_id, func.coalesce(func.sum(ClientDatabase.size_mb), 0))
              .group_by(ClientDatabase.user_id).all()
        )
        users = db.query(User).filter(User.is_active == True).all()        # noqa: E712
        updated = 0
        for u in users:
            home = u.home_dir or f"/home/{u.username}"
            if not home:
                continue
            try:
                from scripts.user_stats import (compute_user_disk_breakdown,
                                                 compute_user_traffic_mb)
                bd = compute_user_disk_breakdown(home)   # {web_mb, mail_mb, total_mb}
                traffic_mb = compute_user_traffic_mb(home)
            except Exception as e:
                logger.warning(f"stats {u.username}: {e}")
                continue
            db_mb = int(db_sizes.get(u.id, 0) or 0)
            disk_mb = bd["web_mb"] + bd["mail_mb"] + db_mb       # web + correo + BD
            u.disk_web_mb           = bd["web_mb"]
            u.disk_mail_mb          = bd["mail_mb"]
            u.disk_db_mb            = db_mb
            u.disk_used_mb          = disk_mb
            u.traffic_used_mb_month = traffic_mb
            u.stats_updated_at      = datetime.utcnow()
            _eval_quota_notifications(db, u, "disco",   disk_mb,    u.disk_quota_mb)
            _eval_quota_notifications(db, u, "tráfico", traffic_mb, u.traffic_quota_mb_month)
            updated += 1
            logger.info(f"  {u.username:20s} disk={disk_mb}MB (db={db_mb}MB) traffic={traffic_mb}MB")
        db.commit()
        logger.info(f"Stats refrescadas para {updated}/{len(users)} usuarios")
        return 0
    except Exception as e:
        logger.exception(f"refresh_user_stats falló: {e}")
        db.rollback()
        return 2
    finally:
        db.close()


def cmd_register_server_ips() -> int:
    """
    Detecta las IPs asignadas al sistema ('ip addr show') y las registra
    en la tabla server_ips si todavía no existen.
    Se llama una vez desde install.sh al final de la instalación.
    Excluye loopback (127.x, ::1) y link-local (fe80::).
    """
    import subprocess
    import ipaddress
    import re
    from api.models.models_server_ip import ServerIP

    db = SessionLocal()
    try:
        proc = subprocess.run(
            ["/sbin/ip", "-o", "addr", "show"],
            capture_output=True, text=True, timeout=10,
        )
        registered = 0
        skipped = 0
        for line in proc.stdout.splitlines():
            parts = line.split()
            if len(parts) < 4:
                continue
            iface  = parts[1].rstrip(":")
            family = parts[2]   # inet | inet6
            cidr   = parts[3]   # addr/prefix
            if family not in ("inet", "inet6"):
                continue

            addr, _, prefix = cidr.partition("/")

            # Descartar loopback y link-local
            if iface in ("lo", "lo0") or addr.startswith("127.") or addr == "::1":
                continue
            if addr.lower().startswith("fe80"):
                continue

            is_v6  = (family == "inet6")
            netmask = f"/{prefix}" if prefix else None

            # ¿Ya existe?
            exists = db.query(ServerIP).filter(ServerIP.address == addr).first()
            if exists:
                skipped += 1
                logger.info(f"  {addr} ya registrada, omitida")
                continue

            ip = ServerIP(
                address=addr,
                netmask=netmask,
                interface=iface,
                ip_type="shared",
                is_ipv6=is_v6,
                is_active=True,
                note="Registrada automáticamente durante la instalación",
            )
            db.add(ip)
            registered += 1
            logger.info(f"  Registrada: {addr} ({iface}) {'IPv6' if is_v6 else 'IPv4'}")

        db.commit()
        logger.info(f"IPs registradas: {registered} nuevas, {skipped} ya existían")
        return 0
    except Exception as e:
        logger.exception(f"register_server_ips falló: {e}")
        db.rollback()
        return 2
    finally:
        db.close()


def cmd_migrate_php_pools(dry_run: bool = False, only_domain: str = None,
                          force: bool = False) -> int:
    """
    Crea el pool PHP-FPM dedicado (con bloque de seguridad: open_basedir +
    disable_functions + tmp aislado) para los dominios que aún no lo tengan,
    y repunta su vhost al socket dedicado. Idempotente.

    Con force=True reescribe TAMBIÉN los pools existentes, para aplicar
    cambios de política de seguridad (p. ej. quitar /tmp del open_basedir,
    añadir sys_temp_dir) a dominios que ya tenían pool.
    """
    import json as _json
    from scripts import php_ini_manager as phpini
    from scripts.domain_manager import DomainManager

    db = SessionLocal()
    try:
        domains = db.query(Domain).all()
        mgr = DomainManager()
        created = 0
        skipped = 0
        failed = 0
        for d in domains:
            if only_domain and d.domain_name != only_domain:
                continue
            # Los dominios solo-correo/DNS no tienen web → no necesitan pool PHP.
            if getattr(d, "mail_dns_only", False):
                continue
            owner = db.query(User).filter(User.id == d.user_id).first()
            if not owner:
                logger.warning(f"  {d.domain_name}: sin propietario, omitido")
                continue
            if phpini.has_pool(d.domain_name) and not force:
                skipped += 1
                logger.info(f"  {d.domain_name}: ya tiene pool, omitido")
                continue

            try:
                overrides = _json.loads(d.php_ini_overrides) if d.php_ini_overrides else {}
            except (ValueError, TypeError):
                overrides = {}
            relax = getattr(d, "php_hardening_relaxed", False) or False
            version = d.php_version or "8.2"

            if dry_run:
                logger.info(f"  {d.domain_name}: crearía pool (ver={version}, relax={relax})")
                created += 1
                continue

            # 1) crear pool + tmp + recargar FPM
            ok, msg = phpini.write_pool(d.domain_name, version, owner.username, overrides, relax)
            if not ok:
                failed += 1
                logger.error(f"  {d.domain_name}: write_pool falló: {msg}")
                continue
            # 2) repuntar vhost al socket dedicado, preservando TODO el estado
            try:
                mgr.regenerate_vhost(
                    username=owner.username,
                    domain_name=d.domain_name,
                    php_version=version,
                    ssl_enabled=d.ssl_enabled or False,
                    ipv6=d.ipv6,
                    fastcgi_cache_enabled=d.fastcgi_cache_enabled or False,
                    fastcgi_cache_ttl_minutes=d.fastcgi_cache_ttl_minutes or 60,
                    php_socket_override=phpini.pool_socket_path(d.domain_name),
                    template_nginx_extra=d.template_nginx_extra,
                    redirect_to=d.redirect_to,
                    custom_docroot=d.custom_docroot,
                    ipv4=d.ipv4,
                    force_https=d.force_https or False,
                    hsts=d.hsts_enabled or False,
                    rate_limit_enabled=d.rate_limit_enabled or False,
                    rate_limit_rps=d.rate_limit_rps or 10,
                    rate_limit_burst=d.rate_limit_burst or 20,
                    canonical_domain=d.canonical_domain or "www",
                )
            except Exception as e:
                failed += 1
                logger.error(f"  {d.domain_name}: regenerate_vhost falló: {e}")
                continue
            created += 1
            logger.info(f"  {d.domain_name}: pool creado (ver={version})")

        logger.info(f"migrate_php_pools: {created} creados, {skipped} ya tenían, {failed} fallidos")
        return 0 if failed == 0 else 1
    except Exception as e:
        logger.exception(f"migrate_php_pools falló: {e}")
        return 2
    finally:
        db.close()


def cmd_change_server_ip(args) -> int:
    """Cambia la IP principal del servidor. OPERACIÓN PELIGROSA: ver el aviso."""
    from scripts import server_ip_migrator as mig

    # Subcomandos de control que no necesitan old/new
    if getattr(args, "autorevert_check", False):
        return mig.autorevert_check()
    if getattr(args, "confirm", False):
        return mig.confirm()
    if getattr(args, "rollback", False):
        return mig.rollback()

    old_ip, new_ip = args.old_ip, args.new_ip
    if not old_ip or not new_ip:
        print("Uso: change_server_ip <IP_actual> <IP_nueva> [--no-os-network] [--dry-run]")
        print("     change_server_ip --confirm   (hacer firme un cambio en curso)")
        print("     change_server_ip --rollback  (revertir el último cambio)")
        return 1
    if not mig._valid_ip(old_ip) or not mig._valid_ip(new_ip):
        print("✗ IP inválida.")
        return 1

    plan = mig.plan_change(old_ip, new_ip)
    osd = plan.get("os_detected", {})

    # ── Preview / dry-run ──
    print()
    print(f"  Cambio de IP:  {old_ip}  →  {new_ip}")
    print(f"  Se actualizarán: settings={plan['settings']}  dominios={plan['domains']}  "
          f"registros DNS (A)={plan['dns_records']}")
    print(f"  Red del SO detectada: {osd.get('ip')}/{osd.get('prefix')} en {osd.get('iface')} (gw {osd.get('gateway')})")
    toca_red = not args.no_os_network
    print(f"  ¿Reconfigurar la red del SO?: {'SÍ (PELIGROSO)' if toca_red else 'NO (solo propaga)'}")
    print()

    if args.dry_run:
        print("  (--dry-run: no se ha cambiado nada)")
        return 0

    # ── AVISO GRANDE DE RIESGOS ──
    print("  ╔══════════════════════════════════════════════════════════════════╗")
    print("  ║                    ⚠  AVISO IMPORTANTE  ⚠                         ║")
    print("  ╠══════════════════════════════════════════════════════════════════╣")
    print("  ║  Cambiar la IP principal del servidor es una operación de RIESGO. ║")
    print("  ║                                                                    ║")
    print("  ║  • Si reconfiguras la red del SO y la IP nueva NO está enrutada    ║")
    print("  ║    por tu proveedor, el servidor quedará INCOMUNICADO (sin SSH).   ║")
    print("  ║  • Los dominios dejarán de resolver hasta que propague el DNS      ║")
    print("  ║    (depende del TTL de cada registro: minutos u horas).           ║")
    print("  ║  • El correo puede verse afectado (PTR/SPF apuntan a la IP).       ║")
    print("  ║  • TEN A MANO la consola KVM de tu proveedor como plan B.          ║")
    print("  ║                                                                    ║")
    print("  ║  Red de seguridad: si tocas la red del SO, hay AUTO-REVERSIÓN.     ║")
    print(f"  ║  Si no ejecutas `--confirm` en {args.revert_timeout} min, vuelve sola a la IP vieja. ║")
    print("  ║  Se hace BACKUP de red+BD+zonas antes de tocar nada.              ║")
    print("  ╚══════════════════════════════════════════════════════════════════╝")
    print()

    if not args.yes:
        try:
            resp = input(f"  Para CONFIRMAR, escribe la IP nueva ({new_ip}): ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n  Cancelado.")
            return 1
        if resp != new_ip:
            print("  La IP no coincide. Cancelado.")
            return 1

    # ── Ejecutar ──
    print("\n  → Backup del estado actual…")
    backup_dir = mig.backup_state(old_ip, new_ip)

    print("  → Propagando en la base de datos…")
    mig.apply_db(old_ip, new_ip)

    print("  → Regenerando zonas DNS…")
    nz = mig.regen_dns()
    print(f"    {nz} zonas regeneradas")

    print("  → Regenerando vhosts nginx…")
    mig.regen_vhosts()

    if toca_red:
        print("  → Aplicando la IP nueva en la red del SO…")
        ok = mig.apply_os_network(new_ip, prefix=osd.get("prefix"),
                                  iface=osd.get("iface"), gateway=osd.get("gateway"))
        if ok:
            mig.schedule_autorevert(backup_dir, args.revert_timeout)
            print()
            print(f"  ✓ IP aplicada. AUTO-REVERSIÓN en {args.revert_timeout} min si no confirmas.")
            print(f"    Comprueba que SIGUES teniendo acceso por la IP nueva ({new_ip}) y ejecuta:")
            print(f"      python -m api.cli change_server_ip --confirm")
            print(f"    Si algo va mal, NO confirmes: volverá sola. O fuerza:")
            print(f"      python -m api.cli change_server_ip --rollback")
        else:
            print("  ✗ No se pudo aplicar la red del SO. Revirtiendo BD/DNS…")
            mig.rollback(backup_dir)
            return 2
    else:
        print()
        print("  ✓ Propagado (sin tocar la red del SO).")
        print(f"    Backup en: {backup_dir}  ·  rollback: change_server_ip --rollback")
    return 0


def _notify_all_admins(db, level, title, message, dedup_key):
    """Crea una notificación para cada usuario admin (con dedup por usuario)."""
    from scripts.notify import create_notification, clear_notification
    admins = db.query(User).filter(User.role == "admin", User.is_active == True).all()  # noqa: E712
    for a in admins:
        if level is None:  # limpiar
            clear_notification(db, a.id, dedup_key)
        else:
            create_notification(db, a.id, level, title, message, dedup_key=dedup_key)


def cmd_dns_cluster_health() -> int:
    """
    Calcula la salud de sincronización del cluster DNS (serial BD↔ns1↔ns2 por
    zona), la persiste en settings y notifica a los admins si algo está mal.
    Se ejecuta desde el timer svqpanel-dns-cluster-health.timer (cada 10 min).
    """
    import json
    from scripts.dns_cluster import compute_cluster_health
    from api.models.models_settings import Settings

    db = SessionLocal()
    try:
        health = compute_cluster_health(db)
        if health is None:
            logger.info("Sin cluster DNS configurado; nada que comprobar.")
            return 0

        # Persistir el resultado para que la UI lo lea sin esperar
        s = db.query(Settings).filter(Settings.id == 1).first()
        if not s:
            s = Settings(id=1)
            db.add(s)
        s.dns_cluster_health_json = json.dumps(health)
        s.dns_cluster_health_at = datetime.utcnow()

        summary = health["summary"]
        logger.info(f"cluster health: {summary}")

        # Avisos al admin (con dedup para no inundar)
        problems = summary["desync"] + summary["master_down"] + summary["slave_down"]
        if summary["master_down"]:
            _notify_all_admins(
                db, "danger", "Cluster DNS: master no responde",
                "El nameserver master (ns1) no responde a las consultas SOA. "
                "Las zonas podrían no estar sirviéndose. Revisa ns1 y named.",
                dedup_key="dns_cluster_master_down")
        else:
            _notify_all_admins(db, None, "", "", "dns_cluster_master_down")

        if summary["slave_down"]:
            _notify_all_admins(
                db, "warning", "Cluster DNS: slave no responde",
                "El nameserver slave (ns2) no responde. El master sigue sirviendo, "
                "pero no hay redundancia hasta que ns2 vuelva.",
                dedup_key="dns_cluster_slave_down")
        else:
            _notify_all_admins(db, None, "", "", "dns_cluster_slave_down")

        if summary["desync"]:
            desynced = [r["domain"] for r in health["rows"] if r["status"] == "desync"]
            sample = ", ".join(desynced[:5]) + ("…" if len(desynced) > 5 else "")
            _notify_all_admins(
                db, "warning", f"Cluster DNS: {summary['desync']} zona(s) desincronizada(s)",
                f"Algunas zonas no tienen el mismo serial en ns1/ns2 que en el panel: "
                f"{sample}. Pulsa 'Resincronizar' en DNS → Cluster si persiste.",
                dedup_key="dns_cluster_desync")
        else:
            _notify_all_admins(db, None, "", "", "dns_cluster_desync")

        db.commit()
        logger.info(f"health-check OK ({problems} problemas detectados)")
        return 0
    except Exception as e:
        logger.exception(f"dns_cluster_health falló: {e}")
        db.rollback()
        return 2
    finally:
        db.close()


def cmd_run_scheduled_backups() -> int:
    """
    Ejecuta los BackupJobs cuya expresión cron coincida con el minuto actual.
    Diseñado para llamarse cada minuto desde el timer systemd svqpanel-backup-scheduler.
    Arranca cada job que toque en un hilo y espera a que terminen.
    """
    import json
    from api.models.models_backup import BackupJob, BackupRecord
    from api.models.models_domain import Domain
    from api.models.models_client_db import ClientDatabase
    from scripts.backup_scheduler import _cron_matches, _run_job
    import threading

    now = datetime.now(timezone.utc) if 'timezone' in dir() else __import__('datetime').datetime.utcnow()
    # Importar timezone si no está
    from datetime import timezone as _tz
    now = __import__('datetime').datetime.now(_tz.utc)

    db = SessionLocal()
    try:
        jobs = (
            db.query(BackupJob)
            .filter(BackupJob.is_active == True,         # noqa: E712
                    BackupJob.schedule_enabled == True)  # noqa: E712
            .all()
        )
        threads = []
        count = 0
        for job in jobs:
            if _cron_matches(job, now):
                logging.getLogger("svqpanel-cli").info("Lanzando backup job=%d (%s)", job.id, job.name)
                t = threading.Thread(target=_run_job, args=(job.id,), daemon=False)
                t.start()
                threads.append(t)
                count += 1
        for t in threads:
            t.join(timeout=3600)  # esperar máx 1h por job
        # Solo loguear si hubo algo que hacer (evita ruido cada minuto con 0 jobs).
        if count:
            logging.getLogger("svqpanel-cli").info("run_scheduled_backups: %d jobs ejecutados", count)
        return 0
    except Exception as e:
        logging.getLogger("svqpanel-cli").error("run_scheduled_backups error: %s", e)
        return 1
    finally:
        db.close()


def cmd_sample_metrics() -> int:
    """
    Toma una muestra de métricas del sistema, la guarda en el histórico y evalúa
    las alertas configuradas (disco/servicios/carga/SSL). Lo llama el timer
    systemd svqpanel-metrics cada 5 minutos.
    """
    log = logging.getLogger("svqpanel-cli")
    db = SessionLocal()
    try:
        from scripts.metrics_collector import collect_sample
        from scripts.alerts_manager import evaluate_alerts
        from scripts.services_manager import get_system_stats

        sample = collect_sample(db)
        log.info("metrics sample: cpu=%.1f%% ram=%.1f%% disk=%.1f%%",
                 sample["cpu_percent"], sample["ram_percent"], sample["disk_percent"])

        # Evaluar alertas con el snapshot completo
        fired = evaluate_alerts(db, get_system_stats())
        if fired:
            log.info("metrics: %d alertas nuevas disparadas", fired)
        return 0
    except Exception as e:
        log.error("sample_metrics error: %s", e)
        return 1
    finally:
        db.close()


def cmd_panel_whitelist_disable() -> int:
    """
    RESCATE: desactiva la whitelist de IPs del panel. Úsalo por SSH si te has
    quedado fuera del panel web (IP cambió o mal configurada).
        python -m api.cli panel_whitelist_disable
    """
    log = logging.getLogger("svqpanel-cli")
    db = SessionLocal()
    try:
        from api.models.models_settings import Settings
        from scripts.panel_whitelist_manager import PanelWhitelistManager

        s = db.query(Settings).first()
        if s:
            s.panel_whitelist_enabled = False
            db.commit()

        PanelWhitelistManager().disable()
        print("✓ Whitelist del panel DESACTIVADA. El acceso al panel está abierto de nuevo.")
        log.info("panel_whitelist_disable ejecutado (rescate)")
        return 0
    except Exception as e:
        print(f"✗ Error: {e}")
        log.error("panel_whitelist_disable error: %s", e)
        return 1
    finally:
        db.close()


def _panel_backup_retention() -> int:
    """Lee la retención configurada (settings.panel_backup_retention) con fallback."""
    from scripts.panel_backup_manager import DEFAULT_RETENTION
    from api.models.models_settings import Settings
    db = SessionLocal()
    try:
        s = db.query(Settings).first()
        val = getattr(s, "panel_backup_retention", None) if s else None
        return int(val) if val and int(val) > 0 else DEFAULT_RETENTION
    except Exception:
        return DEFAULT_RETENTION
    finally:
        db.close()


def cmd_backup_panel() -> int:
    """
    Crea un backup del propio panel (BD panel_db + ficheros de config críticos)
    y rota los antiguos. Lo llama el timer systemd svqpanel-backup-panel a diario.
    """
    log = logging.getLogger("svqpanel-cli")
    try:
        from scripts.panel_backup_manager import PanelBackupManager
        res = PanelBackupManager().create(retention=_panel_backup_retention())
        log.info("backup_panel OK: %s (%d B) + %s (%d B)",
                 res["db_file"], res["db_size"], res["config_file"], res["config_size"])
        print(f"✓ Backup creado: {res['db_file']} + {res['config_file']}")
        return 0
    except Exception as e:
        log.error("backup_panel error: %s", e)
        print(f"✗ Error: {e}")
        return 1


def cmd_sync_panel_ssl() -> int:
    """
    Sincroniza el estado del SSL del panel en la BD con la realidad del sistema.

    Repara el caso en que el cert se emitió (p.ej. en la instalación) pero settings
    quedó con ssl_panel_enabled=false (la UI mostraría "Sin SSL" pese a tenerlo).
    Si existe el cert del hostname → marca enabled=true + fecha; si no, lo deja en
    false. Idempotente y seguro: NO emite ni renueva, solo refleja lo que hay.
    """
    log = logging.getLogger("svqpanel-cli")
    import os as _os
    from api.models.models_settings import Settings
    from scripts.panel_ssl_manager import PanelSSLManager

    db = SessionLocal()
    try:
        s = db.query(Settings).first()
        if not s:
            print("No hay settings; nada que sincronizar.")
            return 0

        hostname = (s.panel_hostname or "").strip()
        # Fallback conservador: si no hay hostname guardado, deducirlo del único
        # cert de Let's Encrypt presente (si hay exactamente uno).
        if not hostname:
            live = "/etc/letsencrypt/live"
            certs = []
            if _os.path.isdir(live):
                certs = [d for d in _os.listdir(live)
                         if _os.path.isfile(_os.path.join(live, d, "fullchain.pem"))]
            if len(certs) == 1:
                hostname = certs[0]
                s.panel_hostname = hostname

        if not hostname:
            print("Sin hostname del panel ni cert único; nada que sincronizar.")
            return 0

        cert_file = f"/etc/letsencrypt/live/{hostname}/fullchain.pem"
        if _os.path.exists(cert_file):
            expires = PanelSSLManager()._get_cert_expiry(hostname)
            s.ssl_panel_enabled = True
            s.ssl_panel_expires = expires
            db.commit()
            print(f"✓ SSL del panel sincronizado: {hostname} (caduca {expires})")
            log.info("sync_panel_ssl: enabled=True host=%s expires=%s", hostname, expires)
        else:
            if s.ssl_panel_enabled:
                s.ssl_panel_enabled = False
                s.ssl_panel_expires = None
                db.commit()
            print(f"Sin cert para {hostname}; estado dejado en 'sin SSL'.")
        return 0
    except Exception as e:
        db.rollback()
        log.error("sync_panel_ssl error: %s", e)
        print(f"✗ Error: {e}")
        return 1
    finally:
        db.close()


def cmd_fix_panel_vhost() -> int:
    """Añade al vhost del panel el límite de subida (sin él, 413 a partir de
    1 MB en phpMyAdmin/gestor de archivos), el timeout de /pma y las cabeceras
    de seguridad que perdía al emitir el SSL. Idempotente."""
    from scripts.panel_ssl_manager import ensure_panel_vhost_limits
    try:
        changed = ensure_panel_vhost_limits()
    except Exception as e:
        print(f"✗ Error: {e}")
        return 1
    print("✓ Vhost del panel actualizado" if changed else "Vhost del panel ya estaba al día")
    return 0


def cmd_pma_fpm() -> int:
    """Pool PHP-FPM propio de phpMyAdmin + /pma del vhost apuntando a él."""
    import json
    from scripts.pma_fpm import ensure_pool
    from scripts.panel_ssl_manager import ensure_panel_vhost_limits
    r = ensure_pool()
    print(("✓ " if r.get("ok") else "✗ ") + json.dumps(r, ensure_ascii=False))
    try:
        changed = ensure_panel_vhost_limits()
    except Exception as e:
        print(f"✗ vhost: {e}")
        return 1
    print("✓ vhost del panel actualizado" if changed else "vhost del panel ya estaba al día")
    return 0 if r.get("ok") else 1


def cmd_db_import(db_id: int, filename: str, force: bool, delete_after: bool) -> int:
    """Importa ~/imports/<filename> en la BD (lo lanza el panel como unidad systemd)."""
    from scripts.db_import import run_import
    return run_import(db_id, filename, force=force, delete_after=delete_after)


def cmd_restore_panel(filename: str) -> int:
    """
    RESCATE (destructivo): restaura panel_db desde un dump panel_db_*.sql.gz.
    Hace un backup de seguridad antes, restaura y reinicia el panel. Pensado para
    ejecutarse DETACHED (lo lanza el endpoint POST /settings/panel-backup/restore).
    """
    log = logging.getLogger("svqpanel-cli")
    try:
        from scripts.panel_backup_manager import PanelBackupManager
        res = PanelBackupManager().restore(filename)
        log.info("restore_panel OK: restaurado %s (seguridad: %s)",
                 res["restored_from"], res["safety_backup"])
        print(f"✓ Restaurado: {res['restored_from']}")
        return 0
    except Exception as e:
        log.error("restore_panel error: %s", e)
        print(f"✗ Error: {e}")
        return 1


def cmd_admin_recover(username: str = None, password: str = None,
                      email: str = None, list_only: bool = False) -> int:
    """RESCATE: recupera el acceso de administrador desde la consola (root).

    Pensado para cuando se ha perdido el usuario/contraseña del panel:
      - Sin argumentos o con --list: lista las cuentas de administrador.
      - Con --username + --password: resetea la contraseña de ese admin (o de
        cualquier usuario, promoviéndolo a admin si no lo era).
      - Si NO existe ningún admin, crea uno nuevo con los datos dados (o por
        defecto username='admin').

    La contraseña, si no se indica, se genera aleatoria y se imprime UNA vez.
    """
    import secrets, string

    def _gen_pw(n=16):
        alphabet = string.ascii_letters + string.digits
        return "".join(secrets.choice(alphabet) for _ in range(n))

    db = SessionLocal()
    try:
        admins = db.query(User).filter(
            (User.is_admin == True) | (User.role == "admin")).all()  # noqa: E712

        # Solo listar
        if list_only or (not username and not password and admins):
            print("Cuentas de administrador:")
            for u in admins:
                estado = "activa" if u.is_active else "INACTIVA"
                print(f"  • {u.username}  <{u.email or 's/email'}>  (id={u.id}, {estado})")
            if not admins:
                print("  (ninguna) — ejecuta con --username y --password para crear una.")
            print("\nPara resetear: python -m api.cli admin_recover "
                  "--username <user> --password <nueva>")
            return 0

        target = None
        if username:
            target = db.query(User).filter(User.username == username).first()

        # No hay admins y no se localizó destino → crear uno nuevo
        if target is None:
            if not username:
                username = "admin"
                target = db.query(User).filter(User.username == username).first()
            if target is None:
                pw = password or _gen_pw()
                new_admin = User(
                    username=username,
                    email=email or f"{username}@localhost",
                    role="admin",
                    is_admin=True,
                    is_active=True,
                )
                new_admin.set_password(pw)
                db.add(new_admin)
                db.commit()
                print(f"✓ Administrador creado: {username}")
                print(f"  Contraseña: {pw}")
                return 0

        # Resetear/promover el usuario destino
        pw = password or _gen_pw()
        target.set_password(pw)
        target.is_admin = True
        target.role = "admin"
        target.is_active = True
        if email:
            target.email = email
        db.commit()
        print(f"✓ Acceso de administrador restaurado para: {target.username}")
        print(f"  Contraseña: {pw}")
        print("  Inicia sesión y cámbiala desde el panel.")
        return 0
    except Exception as e:
        db.rollback()
        logger.error("admin_recover error: %s", e)
        print(f"✗ Error: {e}")
        return 1
    finally:
        db.close()


def cmd_pg_clients_install() -> int:
    """Crea (o revisa) la instancia PostgreSQL de clientes. Idempotente."""
    from scripts import pg_clients
    try:
        res = pg_clients.install()
    except pg_clients.PgError as e:
        logger.error("pg_clients_install: %s", e)
        return 1
    logger.info("PostgreSQL de clientes %s: versión %s, puerto %s",
                "creado" if res["created"] else "ya existía (configuración revisada)",
                res["version"], res["port"])
    return 0


def cmd_purge_user(username: str, yes: bool = False) -> int:
    """Borra un cliente y TODOS sus recursos del sistema (root).

    Hace la misma limpieza completa que el endpoint DELETE /users/{id}:
    vhosts nginx+Apache, IPv6, correo (Postfix/Dovecot/DKIM/Rspamd), zonas DNS
    + cluster, BDs MariaDB, crontab, subcuentas SFTP, pools PHP… y luego el
    usuario del SO (userdel -r) y la fila del panel.
    """
    db = SessionLocal()
    try:
        target = db.query(User).filter(User.username == username).first()
        if not target:
            print(f"✗ Usuario no encontrado: {username}")
            return 1
        if target.is_admin:
            other = (db.query(User)
                     .filter(User.is_admin == True, User.id != target.id)  # noqa: E712
                     .count())
            if other == 0:
                print("✗ Es el único administrador del panel; no se borra.")
                return 1
        if not yes:
            print(f"Esto eliminará al cliente '{username}' y TODOS sus recursos.")
            print("Re-ejecuta con --yes para confirmar.")
            return 1

        from scripts.user_purge import purge_user_system
        from scripts.user_manager import UserManager
        warnings = purge_user_system(db, target)
        try:
            UserManager().delete_user(target.username)
        except Exception as e:
            warnings.append(f"userdel: {e}")
        db.delete(target)
        db.commit()

        print(f"✓ Cliente eliminado: {username}")
        if warnings:
            print("  Avisos durante la limpieza:")
            for w in warnings:
                print(f"   - {w}")
        return 0
    except Exception as e:
        db.rollback()
        logger.error("purge_user error: %s", e)
        print(f"✗ Error: {e}")
        return 1
    finally:
        db.close()


def cmd_run_migration_job(job_id: int) -> int:
    """Ejecuta la importación de un MigrationJob en este proceso (aislado del
    panel). Lo lanza el panel como subproceso para que un pico de RAM / OOM
    durante el restore mate solo a este hijo, no a uvicorn. Toda la lógica vive
    en run_migration_job_inproc, que lee los datos del job en la BD."""
    from api.routes.migrations import run_migration_job_inproc
    try:
        load_all_models()
        db = SessionLocal()
        try:
            from api.models.models_migration import MigrationJob
            job = db.query(MigrationJob).filter(MigrationJob.id == job_id).first()
            kind = job.source_kind if job else None
        finally:
            db.close()
        if kind == "svq":
            from api.routes.svq_migrations import run_svq_job_inproc
            run_svq_job_inproc(job_id)
        else:
            run_migration_job_inproc(job_id)
        return 0
    except Exception as e:
        # El estado del job ya quedó marcado 'failed' dentro de la función; aquí
        # solo reflejamos el fallo en el código de salida (lo lee el padre).
        logger.error("run_migration_job %s falló: %s", job_id, e)
        return 1


def cmd_clean_orphan_vhosts(yes: bool = False) -> int:
    """Detecta y elimina vhosts huérfanos de nginx/Apache (root/logs inexistentes).

    Repara instalaciones donde quedaron vhosts de dominios borrados que hacían
    fallar `nginx -t` / `apache2ctl configtest` y bloqueaban el alta de dominios.
    Sin --yes solo muestra qué borraría (dry-run). NUNCA toca el vhost del panel.
    """
    try:
        from scripts.orphan_vhosts import clean_orphans
    except Exception as e:
        print(f"✗ No se pudo cargar el saneador: {e}")
        return 1

    res = clean_orphans(dry_run=not yes)
    nginx = res["removed"]["nginx"]
    apache = res["removed"]["apache"]
    links = res["removed"].get("broken_links", [])

    if res["count"] == 0:
        print("✓ No hay vhosts huérfanos. Nada que limpiar.")
        return 0

    verbo = "Se borrarían" if not yes else "Borrados"
    print(f"{verbo} {res['count']} vhost(s) huérfano(s):")
    for p in nginx:
        print(f"  [nginx]  {p}")
    for p in apache:
        print(f"  [apache] {p}")
    for p in links:
        print(f"  [symlink roto] {p}")
    for p in res["removed"].get("php_pools", []):
        print(f"  [pool php-fpm] {p}")
    for p in res["removed"].get("dns_zones", []):
        print(f"  [zona dns] {p}")
    for p in res["removed"].get("webmail", []):
        print(f"  [webmail] {p}")
    for w in res["warnings"]:
        print(f"  aviso: {w}")
    if not yes:
        print("\nRe-ejecuta con --yes para borrarlos y recargar el webserver.")
    return 0


def cmd_fix_subdomain_www_certs(dry_run: bool = False) -> int:
    """
    Reemite SIN www.<sub> los certs de subdominios (y staging) que lo llevan.

    El panel añadía www.{dominio} a cualquier cert si resolvía al emitir, también
    en subdominios (comodín DNS o el DNS del hosting anterior en una migración).
    Certbot renueva con la lista de SAN guardada: si www.<sub> deja de existir,
    falla la renovación ENTERA y el cert caduca (socios.zococoria.es, sep 2026).
    El vhost de un subdominio no sirve www, así que quitarlo no pierde nada.
    Idempotente: un cert sin www.<sub> no se toca.
    """
    import os
    from scripts.ssl_manager import SSLManager

    db = SessionLocal()
    try:
        subs = db.query(Domain).filter(Domain.is_subdomain == True).all()  # noqa: E712
        mgr = SSLManager()
        fixed = failed = 0
        for d in subs:
            name = d.domain_name
            cert = f"/etc/letsencrypt/live/{name}/cert.pem"
            if not os.path.exists(cert):
                continue
            sans = mgr._cert_domains(cert)
            www = f"www.{name}"
            if www not in sans:
                continue
            wanted = [s for s in sans if s != www] or [name]
            logger.info(f"  {name}: cert con {www} → reemitir con {wanted}")
            if dry_run:
                continue
            cmd = [mgr._get_certbot_path(), "certonly", *mgr._auth_args(name),
                   "--cert-name", name, "--non-interactive", "--agree-tos"]
            for s in wanted:
                cmd += ["-d", s]
            rc, out = mgr._run_certbot(cmd)
            if rc == 0:
                fixed += 1
                logger.info(f"  {name}: reemitido sin www")
            else:
                failed += 1
                logger.error(f"  {name}: certbot falló: {out[-500:]}")
        logger.info(f"fix_subdomain_www_certs: {fixed} reemitidos, {failed} fallidos")
        return 0
    finally:
        db.close()


def cmd_migrate_canonical_domain(dry_run: bool = False) -> int:
    """Aplica el dominio canónico (por defecto: forzar www) a los dominios ya
    existentes, REGENERANDO su vhost con la redirección 301.

    DEFENSIVO: forzar www solo es seguro si 'www.<dominio>' resuelve en DNS; si
    no resuelve, redirigir dominio.com → www.dominio.com tumbaría la web. Por eso:
      - Si www.<dominio> resuelve  → canonical='www'  (default; se aplica el 301).
      - Si NO resuelve             → canonical='none' (sirve ambas, sin redirigir).
    Idempotente: respeta dominios que el cliente ya configuró a 'non-www'/'none'
    distinto del default (no los pisa). Seguro de re-ejecutar.
    """
    import socket
    from scripts.domain_manager import DomainManager

    def _resuelve(host: str) -> bool:
        try:
            socket.getaddrinfo(host, None)
            return True
        except Exception:
            return False

    db = SessionLocal()
    try:
        domains = db.query(Domain).all()
        mgr = DomainManager()
        forzados = sin_www_dns = ya_ok = fallidos = 0
        for d in domains:
            # Los dominios solo-correo/DNS no tienen web → no hay vhost que tocar.
            if getattr(d, "mail_dns_only", False):
                continue
            owner = db.query(User).filter(User.id == d.user_id).first()
            if not owner:
                logger.warning(f"  {d.domain_name}: sin propietario, omitido")
                continue

            actual = d.canonical_domain or "www"
            # Solo decidimos automáticamente cuando el dominio está en 'www'
            # (el default recién aplicado). Si el cliente ya eligió otra cosa
            # explícitamente, no lo tocamos.
            if actual == "www":
                if _resuelve(f"www.{d.domain_name}"):
                    objetivo = "www"
                else:
                    objetivo = "none"
                    sin_www_dns += 1
                    logger.info(
                        f"  {d.domain_name}: www no resuelve → canonical=none "
                        f"(no se fuerza www para no tumbar la web)")
            else:
                objetivo = actual  # respetar elección previa del cliente

            if dry_run:
                logger.info(f"  {d.domain_name}: quedaría canonical={objetivo} (actual={actual})")
                continue

            if d.canonical_domain != objetivo:
                d.canonical_domain = objetivo
                db.commit()

            # Regenerar el vhost para materializar el 301 en disco.
            try:
                from scripts import php_ini_manager as _phpini
                _sock = _phpini.pool_socket_path(d.domain_name) if _phpini.has_pool(d.domain_name) else None
                mgr.regenerate_vhost(
                    username=owner.username,
                    domain_name=d.domain_name,
                    php_version=d.php_version or "8.2",
                    ssl_enabled=d.ssl_enabled or False,
                    ipv6=d.ipv6,
                    fastcgi_cache_enabled=d.fastcgi_cache_enabled or False,
                    fastcgi_cache_ttl_minutes=d.fastcgi_cache_ttl_minutes or 60,
                    php_socket_override=_sock,
                    template_nginx_extra=d.template_nginx_extra,
                    custom_nginx_config=d.custom_nginx_config,
                    custom_apache_config=d.custom_apache_config,
                    redirect_to=d.redirect_to,
                    custom_docroot=d.custom_docroot,
                    ipv4=d.ipv4,
                    force_https=d.force_https or False,
                    hsts=d.hsts_enabled or False,
                    rate_limit_enabled=d.rate_limit_enabled or False,
                    rate_limit_rps=d.rate_limit_rps or 10,
                    rate_limit_burst=d.rate_limit_burst or 20,
                    readonly_mode_enabled=d.readonly_mode_enabled or False,
                    allowed_mutation_ips=d.allowed_mutation_ips,
                    blocked_user_agents=_json.loads(d.blocked_user_agents) if d.blocked_user_agents else [],
                    security_headers_enabled=d.security_headers_enabled or False,
                    http3_enabled=d.http3_enabled or False,
                    canonical_domain=objetivo,
                )
                if objetivo == "www":
                    forzados += 1
                else:
                    ya_ok += 1
            except Exception as e:
                fallidos += 1
                logger.error(f"  {d.domain_name}: regenerate_vhost falló: {e}")

        logger.info(
            f"canonical: www forzado={forzados}, sin-www-por-DNS={sin_www_dns}, "
            f"respetados={ya_ok}, fallidos={fallidos}")
        return 0
    finally:
        db.close()


def cmd_harden_tls(dry_run: bool = False) -> int:
    """Regenera los vhosts con SSL para aplicar la política TLS endurecida
    (cifrados AEAD modernos + ssl_prefer_server_ciphers on).

    Reescribe los vhosts de TODOS los dominios con SSL activo (es donde está el
    ssl_ciphers que evalúan los tests tipo internet.nl/NCSC). Idempotente: usa el
    regenerador estándar que preserva el resto del estado del dominio. El correo,
    webmail y panel toman la política nueva al regenerarse/renovar su SSL.
    """
    from api.routes.domains import _regenerate_domain_vhost

    db = SessionLocal()
    try:
        domains = db.query(Domain).filter(Domain.ssl_enabled == True).all()  # noqa: E712
        ok = fail = 0
        for d in domains:
            owner = db.query(User).filter(User.id == d.user_id).first()
            if not owner:
                continue
            if dry_run:
                logger.info(f"  {d.domain_name}: regeneraría vhost (TLS endurecido)")
                ok += 1
                continue
            try:
                _regenerate_domain_vhost(d, owner)
                ok += 1
            except Exception as e:
                fail += 1
                logger.error(f"  {d.domain_name}: regenerate_vhost falló: {e}")
        logger.info(f"harden_tls: vhosts SSL regenerados={ok}, fallidos={fail}")
        return 0
    finally:
        db.close()


def cmd_migrate_mail_out_ip(dry_run: bool = False) -> int:
    """Reaplica la IP de salida SMTP de todos los dominios con el formato nuevo
    (transporte por dominio svqout_* + mapa de config con ipv4/ipv6/pref).

    Migra instalaciones con el formato viejo (transportes smtp_X_X_X_X) y deja
    master.cf coherente. Idempotente.
    """
    from scripts.mail_manager import MailManager
    try:
        from api.models.models_mail import MailDomain
        from api.routes.mail import _apply_domain_sender_ip
    except Exception as e:
        logger.error(f"No se pudo importar correo: {e}")
        return 0

    mm = MailManager()
    if not mm.mail_available():
        logger.info("Postfix no disponible; nada que migrar.")
        return 0

    db = SessionLocal()
    try:
        mds = db.query(MailDomain).all()
        n = 0
        for md in mds:
            if dry_run:
                logger.info(f"  {md.domain_name}: reaplicaría IP salida (pref={getattr(md,'mail_out_ip_pref','ipv4')})")
                n += 1
                continue
            _apply_domain_sender_ip(md, db)
            n += 1
        logger.info(f"migrate_mail_out_ip: dominios procesados={n}")
        return 0
    finally:
        db.close()


def cmd_sync_srs_excludes() -> int:
    """Sincroniza SRS_EXCLUDE_DOMAINS de postsrsd con los dominios LOCALES.

    Así SRS solo reescribe los reenvíos (origen externo) y deja intacto el correo
    propio de nuestros dominios (formularios PHP, buzón→buzón). Idempotente.
    """
    from scripts.mail_manager import MailManager
    mm = MailManager()
    try:
        res = mm.sync_srs_excludes()
        if res.get("success"):
            logger.info(f"sync_srs_excludes: {len(res.get('domains', []))} dominios locales excluidos del SRS")
        else:
            logger.info(f"sync_srs_excludes: {res.get('reason', 'no aplicado')}")
        return 0
    except Exception as e:
        logger.exception(f"sync_srs_excludes falló: {e}")
        return 0


def cmd_sync_webmail_upload_limit() -> int:
    """Alinea el límite de subida del webmail (Roundcube) con el message_size_limit
    de Postfix + margen base64. Regenera vhosts webmail, el drop-in PHP y el config
    de Roundcube, y recarga los servicios. Idempotente."""
    from scripts.webmail_manager import WebmailManager
    try:
        res = WebmailManager().sync_upload_limit()
        logger.info(f"sync_webmail_upload_limit: correo={res.get('postfix_mb')}MB → "
                    f"webmail={res.get('upload_mb')}MB (vhosts={res.get('vhosts')}, "
                    f"php={len(res.get('php_services', []))}, roundcube={res.get('roundcube')})")
        return 0
    except Exception as e:
        logger.exception(f"sync_webmail_upload_limit falló: {e}")
        return 0


def cmd_backfill_caa(dry_run: bool = False) -> int:
    """Añade registros CAA (issue+issuewild Let's Encrypt) a las zonas DNS
    existentes que no los tengan. Idempotente: no duplica si ya hay CAA.
    """
    from api.routes.dns import CAA_TEMPLATE_RECORDS, _sync_zone_to_bind, _bump_serial
    from api.models.models_dns import DnsZone, DnsRecord

    db = SessionLocal()
    try:
        zonas = db.query(DnsZone).all()
        added = 0
        for z in zonas:
            ya = db.query(DnsRecord).filter(
                DnsRecord.zone_id == z.id, DnsRecord.record_type == "CAA"
            ).count()
            if ya:
                continue  # ya tiene CAA, no tocar
            if dry_run:
                logger.info(f"  {z.domain_name}: añadiría CAA (issue+issuewild LE)")
                added += 1
                continue
            for r in CAA_TEMPLATE_RECORDS():
                db.add(DnsRecord(zone_id=z.id, **r))
            z.serial = _bump_serial(z.serial)
            db.commit()
            _sync_zone_to_bind(z, db)
            added += 1
        logger.info(f"backfill CAA: zonas actualizadas={added}")
        return 0
    finally:
        db.close()


def cmd_fix_placeholder_ns(dry_run: bool = False) -> int:
    """Repara las zonas que quedaron con el nameserver PLACEHOLDER
    (ns1/ns2.svqpanel.local) en vez de los NS reales del panel.

    Origen del bug: al crear un dominio con DNS desde /api/domains, la zona se
    generaba sin pasar ns1/ns2 (api/routes/domains.py), así que caía al
    placeholder histórico de dns_manager. Efecto: el registrador delega en los
    NS de verdad, pero la zona se declara autoritativa para un TLD .local
    inexistente → el dominio NO propaga (intoDNS: "Missing nameservers").

    Repara dos cosas, por separado:
      - registros NS con .local  → rompen la delegación (crítico).
      - zone.soa_ns con .local   → SOA MNAME a un host inexistente (menor).
    Solo actúa si los NS reales están configurados (settings o cluster): si
    get_panel_nameservers sigue devolviendo el placeholder, no hay nada mejor
    que poner y reescribir sería inútil. Idempotente.
    """
    from api.models.models_dns import DnsZone, DnsRecord
    from api.routes.dns import _sync_zone_to_bind, _bump_serial
    from scripts.dns_manager import get_panel_nameservers, DEFAULT_NS1, DEFAULT_NS2

    db = SessionLocal()
    try:
        ns1, ns2 = get_panel_nameservers(db)
        if ns1 == DEFAULT_NS1 or ns2 == DEFAULT_NS2:
            logger.warning(
                "fix_placeholder_ns: el panel NO tiene nameservers reales "
                "configurados (settings.dns_ns1/ns2 ni nodos del cluster). "
                "Configúralos antes de reparar; no se toca nada.")
            return 0

        # Mapa placeholder → NS real, para sustituir cada uno por el que le toca.
        repl = {f"{DEFAULT_NS1}.": f"{ns1}.", f"{DEFAULT_NS2}.": f"{ns2}."}
        tocadas = 0

        for z in db.query(DnsZone).order_by(DnsZone.domain_name).all():
            cambios = []

            malos = [r for r in db.query(DnsRecord).filter(
                DnsRecord.zone_id == z.id, DnsRecord.record_type == "NS").all()
                if (r.content or "").rstrip(".") + "." in repl]
            for r in malos:
                nuevo = repl[(r.content or "").rstrip(".") + "."]
                cambios.append(f"NS {r.content} → {nuevo}")
                if not dry_run:
                    r.content = nuevo

            if (z.soa_ns or "").rstrip(".") in (DEFAULT_NS1, DEFAULT_NS2):
                cambios.append(f"SOA {z.soa_ns} → {ns1}")
                if not dry_run:
                    z.soa_ns = ns1

            if not cambios:
                continue
            tocadas += 1
            logger.info(f"  {z.domain_name}: {'; '.join(cambios)}")
            if dry_run:
                continue

            # Serial nuevo: sin subirlo el esclavo ignora la zona (anti-rollback)
            # y seguiría sirviendo los NS viejos pese al cambio en la BD.
            z.serial = _bump_serial(z.serial)
            db.commit()
            try:
                _sync_zone_to_bind(z, db)
            except Exception as e:
                logger.warning(f"  {z.domain_name}: no se pudo publicar la zona: {e}")

        if not tocadas:
            logger.info("fix_placeholder_ns: ninguna zona con NS placeholder")
        else:
            logger.info(f"fix_placeholder_ns: zonas {'a reparar' if dry_run else 'reparadas'}={tocadas}")
        return 0
    finally:
        db.close()


def cmd_backfill_dkim(dry_run: bool = False) -> int:
    """Genera y publica la clave DKIM de los dominios de correo que no la tienen
    (dkim_enabled=false). Desde v0.214.0 el alta de correo la genera sola; esto
    cubre los dominios creados antes. Outlook/Gmail exigen SPF+DKIM+DMARC desde
    mayo 2025. Idempotente: los dominios con DKIM no se tocan, y si la clave ya
    existe en disco se reutiliza (no invalida un TXT ya publicado fuera).
    """
    from api.models.models_mail import MailDomain
    from api.routes.mail import _auto_generate_dkim

    db = SessionLocal()
    try:
        pendientes = db.query(MailDomain).filter(
            MailDomain.dkim_enabled.is_(False)
        ).order_by(MailDomain.domain_name).all()
        if not pendientes:
            logger.info("backfill DKIM: todos los dominios de correo ya firman")
            return 0
        ok = 0
        for md in pendientes:
            if dry_run:
                logger.info(f"  {md.domain_name}: generaría DKIM")
                continue
            if _auto_generate_dkim(md, db):
                logger.info(f"  {md.domain_name}: DKIM activado")
                ok += 1
            else:
                logger.warning(f"  {md.domain_name}: no se pudo activar DKIM")
        logger.info(f"backfill DKIM: pendientes={len(pendientes)} activados={ok}")
        return 0
    finally:
        db.close()


def cmd_setup_spam_learning() -> int:
    """Configura el aprendizaje de spam de Rspamd: IMAPSieve (learn al mover a/
    desde Junk) + autolearn + Bayes global. Idempotente. Requiere dovecot-sieve.
    """
    try:
        from scripts.spam_learning import SpamLearningManager
        mgr = SpamLearningManager()
    except PermissionError:
        logger.error("Requiere root")
        return 1
    except Exception as e:
        logger.error(f"No se pudo cargar SpamLearningManager: {e}")
        return 0
    res = mgr.install()
    if not res.get("success"):
        logger.warning(f"setup_spam_learning: {res.get('reason')}")
        return 0
    logger.info("setup_spam_learning: aprendizaje de spam configurado")
    return 0


def cmd_ensure_antispam_defaults() -> int:
    """Aplica los umbrales antispam por defecto del panel (greylist 3 / marcar
    spam 4 / rechazar 10) SOLO si el admin no los personalizó ya. Idempotente.
    """
    try:
        from scripts import rspamd_tuning
        res = rspamd_tuning.ensure_default_actions()
    except Exception as e:
        logger.error(f"ensure_antispam_defaults: {e}")
        return 0
    if res.get("skipped"):
        logger.info(f"ensure_antispam_defaults: {res.get('reason')}")
    elif res.get("success"):
        logger.info(f"ensure_antispam_defaults: aplicados {rspamd_tuning.DEFAULT_ACTIONS}")
    else:
        logger.warning(f"ensure_antispam_defaults: {res.get('error')}")
    return 0


def cmd_resync_builtin_templates(dry_run: bool = False) -> int:
    """Refresca las plantillas builtin en BD desde el código y pasa a la versión
    nueva las reglas nginx de los dominios que las tienen aplicadas.

    Cada dominio guarda su COPIA de las reglas al aplicar la plantilla: sin esto,
    una corrección de la plantilla no les llegaba nunca. Solo toca las reglas de
    nginx y la subcarpeta del docroot (el PHP del dominio no: el cliente pudo
    cambiarlo después). Regenera el vhost y, si la validación falla, revierte.
    Idempotente.
    """
    from api.models.models_template import WebTemplate
    from scripts.template_manager import BUILTIN_TEMPLATES
    from api.routes.domains import _regenerate_domain_vhost

    by_slug = {t["slug"]: t for t in BUILTIN_TEMPLATES}
    db = SessionLocal()
    try:
        # 1) Filas builtin al día (lo mismo que hace el arranque del panel)
        for row in db.query(WebTemplate).filter(WebTemplate.is_builtin == True).all():  # noqa: E712
            t = by_slug.get(row.slug)
            if not t:
                continue
            row.name = t["name"]
            row.description = t.get("description")
            row.nginx_extra = t.get("nginx_extra")
            row.php_ini_overrides = t.get("php_ini_overrides")
            row.fastcgi_cache_default = t.get("fastcgi_cache_default", False)
            row.docroot_subdir = t.get("docroot_subdir")
        if not dry_run:
            db.commit()

        # 2) Dominios con una plantilla builtin aplicada y reglas desfasadas
        updated = same = failed = 0
        for d in db.query(Domain).filter(Domain.applied_template_id.isnot(None)).all():
            row = db.query(WebTemplate).filter(WebTemplate.id == d.applied_template_id).first()
            t = by_slug.get(row.slug) if (row and row.is_builtin) else None
            if not t:
                continue
            new_extra = t.get("nginx_extra")
            new_sub = t.get("docroot_subdir") or None
            if (d.template_nginx_extra or None) == (new_extra or None) and \
                    (d.docroot_subdir or None) == new_sub:
                same += 1
                continue
            if dry_run:
                logger.info(f"  {d.domain_name}: actualizaría reglas de '{row.name}'")
                updated += 1
                continue
            owner = db.query(User).filter(User.id == d.user_id).first()
            prev_extra, prev_sub = d.template_nginx_extra, d.docroot_subdir
            d.template_nginx_extra, d.docroot_subdir = new_extra, new_sub
            d.applied_template_name = t["name"]
            db.commit()
            try:
                _regenerate_domain_vhost(d, owner)
                updated += 1
                logger.info(f"  {d.domain_name}: reglas de '{t['name']}' actualizadas")
            except Exception as e:
                d.template_nginx_extra, d.docroot_subdir = prev_extra, prev_sub
                db.commit()
                try:
                    _regenerate_domain_vhost(d, owner)
                except Exception:
                    pass
                failed += 1
                logger.error(f"  {d.domain_name}: no valida, revertido: {e}")
        logger.info(f"resync_builtin_templates: {updated} actualizados, {same} ya al día, {failed} revertidos")
        return 0
    finally:
        db.close()


def cmd_normalize_antispam_actions() -> int:
    """Reescribe local.d/actions.conf con `add_header` (en vez de "add header")
    conservando los umbrales del admin. Quita el aviso de Rspamd "invalid actions
    thresholds order" en cada arranque. Idempotente."""
    try:
        from scripts import rspamd_tuning
        res = rspamd_tuning.normalize_actions_file()
    except Exception as e:
        logger.error(f"normalize_antispam_actions: {e}")
        return 0
    if res.get("skipped"):
        logger.info("normalize_antispam_actions: nada que cambiar")
    elif res.get("success"):
        logger.info(f"normalize_antispam_actions: reescrito con {res.get('actions')}")
    else:
        logger.warning(f"normalize_antispam_actions: {res.get('error')}")
    return 0


def cmd_fix_domain_logs_perms() -> int:
    """Devuelve la carpeta logs/ de cada dominio a usuario:www-data 750, como la
    crea el panel. El importador de Hestia la dejaba usuario:usuario (su chown -R)
    y los workers de nginx (www-data) no podían reabrir los logs al rotar: ~620
    `[emerg] open() ... Permission denied` cada noche. Idempotente."""
    import os
    import grp
    from scripts.utils import get_domain_logs
    try:
        www_gid = grp.getgrnam("www-data").gr_gid
    except KeyError:
        logger.error("fix_domain_logs_perms: no existe el grupo www-data")
        return 0
    db = SessionLocal()
    try:
        fixed = ok = 0
        for d in db.query(Domain).all():
            owner = db.query(User).filter(User.id == d.user_id).first()
            if not owner:
                continue
            path = get_domain_logs(owner.username, d.domain_name)
            try:
                st = os.stat(path)
            except FileNotFoundError:
                continue
            if st.st_gid == www_gid and (st.st_mode & 0o777) == 0o750:
                ok += 1
                continue
            os.chown(path, st.st_uid, www_gid)
            os.chmod(path, 0o750)
            fixed += 1
            logger.info(f"  {d.domain_name}: logs/ → grupo www-data, 750")
        logger.info(f"fix_domain_logs_perms: {fixed} corregidas, {ok} ya estaban bien")
        return 0
    finally:
        db.close()


def cmd_setup_spam_to_junk() -> int:
    """Instala el Sieve global que mueve el spam (X-Spam: Yes de Rspamd) a la
    carpeta Junk. Respeta el estado guardado en Settings.spam_to_junk_enabled
    (por defecto activo). Idempotente. Requiere dovecot-sieve."""
    enabled = True
    try:
        from api.models.database import SessionLocal, load_all_models
        load_all_models()
        from api.models.models_settings import Settings
        db = SessionLocal()
        s = db.query(Settings).filter(Settings.id == 1).first()
        if s is not None:
            enabled = bool(getattr(s, "spam_to_junk_enabled", True))
        db.close()
    except Exception as e:
        logger.warning(f"setup_spam_to_junk: no se pudo leer Settings ({e}); usando activo")
    try:
        from scripts import dovecot_spam_sieve
        res = dovecot_spam_sieve.apply(enabled)
    except Exception as e:
        logger.error(f"setup_spam_to_junk: {e}")
        return 0
    logger.info(f"setup_spam_to_junk: spam→Junk {'activo' if enabled else 'desactivado'} "
                f"(compilado={res.get('compiled')})")
    return 0


def cmd_secure_rspamd_redis() -> int:
    """Protege el Redis global (backend de Rspamd) con requirepass y propaga
    la clave a /etc/rspamd/local.d/redis.conf. Sin esto cualquier PHP de un
    cliente podía conectar a 127.0.0.1:6379 y hacer FLUSHALL (borrar el Bayes
    o vaciar su rate-limit de envío). Idempotente; se omite sin stack de correo."""
    try:
        from scripts import redis_manager
        res = redis_manager.secure_rspamd_redis()
    except Exception as e:
        logger.error(f"secure_rspamd_redis: {e}")
        return 1
    if not res.get("applied"):
        logger.info(f"secure_rspamd_redis: omitido ({res.get('reason')})")
        return 0
    if res.get("verified"):
        logger.info("secure_rspamd_redis: Redis protegido y verificado (sin "
                    "password rechaza, con password PONG)")
    else:
        logger.warning("secure_rspamd_redis: aplicado pero la verificación no "
                       "fue concluyente; revisar redis-server/rspamd")
    return 0


def cmd_setup_auto_updates() -> int:
    """Instala y configura unattended-upgrades (solo parches de seguridad, sin
    reinicio automático). Idempotente. Solo Debian.
    """
    try:
        from scripts.auto_updates import AutoUpdatesManager
        res = AutoUpdatesManager().install()
    except PermissionError:
        logger.error("Requiere root")
        return 1
    except Exception as e:
        logger.error(f"No se pudo cargar AutoUpdatesManager: {e}")
        return 0
    if not res.get("success"):
        logger.warning(f"setup_auto_updates: {res.get('reason')}")
        return 0
    logger.info("setup_auto_updates: actualizaciones de seguridad automáticas activadas")
    return 0


def cmd_restore_domain_ipv6() -> int:
    """Vuelve a poner en la interfaz las IPv6 de dominios que están en la BD pero
    faltan en el sistema. Las quitaba el borrado de un subdominio (comparte la
    IPv6 de su padre). Solo toca las que faltan; idempotente."""
    from api.models.database import SessionLocal, load_all_models
    from scripts.ipv6_manager import restore_missing_domain_ipv6
    load_all_models()
    db = SessionLocal()
    try:
        restored = restore_missing_domain_ipv6(db)
    except PermissionError:
        logger.error("Requiere root")
        return 1
    finally:
        db.close()
    if restored:
        for r in restored:
            print(f"  restaurada {r}")
    print(f"restore_domain_ipv6: {len(restored)} IPv6 restaurada(s)")
    return 0


def cmd_setup_ipv6_persistence() -> int:
    """Migra la persistencia de IPv6 de netplan (defectuoso) a systemd-networkd y
    asegura la ruta default IPv6 persistente. Idempotente. Arregla el bug que
    dejaba el servidor SIN RED al reiniciar.
    """
    try:
        from scripts.ipv6_route_service import (IPv6RouteService,
                                                cleanup_legacy_netplan)
        from scripts.ipv6_manager import (_dropin_path, _read_managed_ips,
                                          _write_dropin, LEGACY_NETPLAN_FILE)
        import re, subprocess
    except PermissionError:
        logger.error("Requiere root")
        return 1
    except Exception as e:
        logger.error(f"No se pudo cargar el módulo IPv6: {e}")
        return 0

    # 1) Migrar las IPs del netplan viejo (si existe) al drop-in de networkd.
    try:
        if LEGACY_NETPLAN_FILE.exists():
            ips = []
            in_addr = False
            for line in LEGACY_NETPLAN_FILE.read_text().splitlines():
                s = line.strip()
                if s == "addresses:":
                    in_addr = True
                    continue
                if in_addr:
                    if s.startswith("- "):
                        ips.append(s[2:].strip())
                    elif s and not s.startswith("#"):
                        in_addr = False
            if ips:
                _write_dropin("eth0", ips)
                logger.info(f"Migradas {len(ips)} IPv6 de dominios al drop-in networkd")
    except Exception as e:
        logger.warning(f"Migración de IPs del netplan viejo con incidencias: {e}")

    # 2) Eliminar el netplan defectuoso.
    cleanup_legacy_netplan()

    # 3) Re-asignar las IPv6 de dominios desde la BD. Si el netplan defectuoso se
    #    borró durante un rescate de red, las IPv6 dedicadas de los dominios se
    #    perdieron de la interfaz (la web deja de cargar por IPv6). Esto las
    #    restaura (en caliente + drop-in persistente). Idempotente.
    try:
        from api.models.database import SessionLocal, load_all_models
        from api.models.models_domain import Domain
        from scripts.ipv6_manager import IPv6Manager
        load_all_models()
        db = SessionLocal()
        mgr = IPv6Manager()
        n = 0
        for d in db.query(Domain).all():
            ip = getattr(d, "ipv6", None)
            if ip:
                cidr = ip if "/" in ip else ip + "/64"
                try:
                    mgr.assign_ipv6("eth0", cidr)
                    n += 1
                except Exception as e:
                    logger.warning(f"No se pudo reasignar IPv6 de {d.domain_name}: {e}")
        db.close()
        if n:
            logger.info(f"Reasignadas {n} IPv6 de dominios desde la BD")
    except Exception as e:
        logger.warning(f"Reasignación de IPv6 de dominios con incidencias: {e}")

    # 4) Instalar el servicio de ruta IPv6 default persistente.
    try:
        res = IPv6RouteService().install()
        logger.info(f"setup_ipv6_persistence: {res}")
    except Exception as e:
        logger.warning(f"IPv6RouteService con incidencias: {e}")

    # 5) Recargar networkd para aplicar el drop-in.
    try:
        subprocess.run(["networkctl", "reload"], capture_output=True, timeout=30)
    except Exception:
        pass
    return 0


def cmd_cron_run(cron_id: int, command: str) -> int:
    """Wrapper que invoca el daemon de cron (corre como el cliente): ejecuta el
    comando, encola el resultado (el panel lo ingiere a BD) y devuelve el código
    de salida real para que cron lo trate como siempre."""
    from scripts.cron_runner import run_and_queue
    res = run_and_queue(cron_id, command)
    # Reemitir la salida (para que el MAILTO de cron siga funcionando si lo hay).
    if res.get("output"):
        sys.stdout.write(res["output"])
    return int(res.get("exit_code") or 0)


def cmd_convert_subdomains(domains=None, dry_run: bool = False) -> int:
    """Convierte dominios que en realidad son subdominios (su zona padre está en
    el panel) al nuevo tratamiento: registro A/AAAA en la zona padre + borra su
    zona propia redundante + marca is_subdomain. Si no se pasan dominios, detecta
    todos los candidatos. Idempotente."""
    try:
        from api.models.database import SessionLocal, load_all_models
        from api.models.models_domain import Domain
        from api.routes.dns import find_parent_zone, apply_subdomain_dns
        from scripts.user_purge import purge_dns_zones
        load_all_models()
    except PermissionError:
        logger.error("Requiere root")
        return 1
    except Exception as e:
        logger.error(f"No se pudo cargar: {e}")
        return 0
    db = SessionLocal()
    # Candidatos: dominios indicados, o todos los que tengan una zona padre en el
    # panel y aún no estén marcados como subdominio.
    if domains:
        candidates = db.query(Domain).filter(Domain.domain_name.in_(domains)).all()
    else:
        candidates = db.query(Domain).filter(Domain.is_subdomain == False).all()  # noqa: E712

    n = 0
    for d in candidates:
        parent = find_parent_zone(db, d.domain_name)
        # find_parent_zone podría devolver la propia zona del dominio; descartar.
        if not parent or parent.domain_name == d.domain_name:
            continue
        logger.info(f"{d.domain_name} → subdominio de {parent.domain_name}"
                    + (" [dry-run]" if dry_run else ""))
        if dry_run:
            n += 1
            continue
        # 1) A/AAAA en la zona padre.
        apply_subdomain_dns(db, d.domain_name, ipv4=d.ipv4, ipv6=d.ipv6)
        # 2) Borrar la zona propia redundante (BD + cluster/BIND).
        warnings = []
        purge_dns_zones(db, {d.domain_name}, warnings)
        for w in warnings:
            logger.warning(f"  {w}")
        # 3) Marcar (y sin canónico www: un subdominio no tiene variante www).
        d.is_subdomain = True
        d.parent_domain = parent.domain_name
        d.canonical_domain = "none"
        db.commit()
        n += 1
    db.close()
    logger.info(f"convert_subdomains: {n} dominio(s) " +
                ("detectados" if dry_run else "convertidos a subdominio"))
    return 0


def cmd_reapply_suspensions(dry_run: bool = False) -> int:
    """Vuelve a poner la página de 'suspendido' a los dominios suspendidos en la BD
    cuyo vhost sirve la web normal (una regeneración antigua pisó la suspensión).
    --dry-run: solo los lista."""
    from scripts.domain_suspend_manager import is_suspended_config
    from api.routes.domains import _regenerate_from_domain
    db = SessionLocal()
    try:
        fixed = 0
        for d in db.query(Domain).filter(Domain.is_suspended == True).order_by(Domain.domain_name).all():  # noqa: E712
            path = f"/etc/nginx/sites-available/{d.domain_name}"
            try:
                current = open(path).read()
            except OSError:
                current = ""
            if is_suspended_config(current):
                continue
            logger.info(f"  {d.domain_name}: suspendido en la BD pero su web se está sirviendo"
                        + ("" if dry_run else " → se vuelve a suspender"))
            if dry_run:
                continue
            try:
                _regenerate_from_domain(d, db)
                fixed += 1
            except Exception as e:
                logger.error(f"  {d.domain_name}: {e}")
        logger.info(f"reapply_suspensions: {fixed} dominio(s) vueltos a suspender")
        return 0
    finally:
        db.close()


def cmd_malware_scan(domain_id=None, full: bool = False, force: bool = False,
                     dry_run: bool = False) -> int:
    """Escaneo de malware (lo lanza el timer nocturno o la unidad por dominio).
    --dry-run: revisa todo y lo imprime (JSON) sin guardar, avisar ni tocar nada."""
    import json as _json
    from scripts import malware_scanner
    db = SessionLocal()
    try:
        r = malware_scanner.scan_all(db, domain_id=domain_id, full=full, force=force, dry_run=dry_run)
        if dry_run:
            print(_json.dumps(r, ensure_ascii=False, indent=1))
        else:
            logger.info(f"malware_scan: {r}")
        return 0
    finally:
        db.close()


def cmd_install_malware_scanner() -> int:
    """Unidades systemd + reglas YARA del escaneo de malware (install.sh / updates)."""
    from scripts import malware_scanner
    malware_scanner.install_units()
    ok = malware_scanner.install_yara_rules()
    logger.info("Escáner de malware instalado" + ("" if ok else " (sin reglas YARA: se sigue con el resto de capas)"))
    return 0


def cmd_acme_dns_hook(action: str) -> int:
    """Hook de certbot para la validación DNS-01 (wildcard). Lo llama
    scripts/certbot-dns-hook.sh con CERTBOT_DOMAIN/CERTBOT_VALIDATION en el
    entorno, en la emisión y en cada renovación automática."""
    import os
    from scripts import acme_dns
    name = os.environ.get("CERTBOT_DOMAIN", "")
    value = os.environ.get("CERTBOT_VALIDATION", "")
    if not name or not value:
        print("Faltan CERTBOT_DOMAIN / CERTBOT_VALIDATION (esto lo llama certbot)", file=sys.stderr)
        return 2
    try:
        if action == "auth":
            acme_dns.add_challenge(name, value)
            print(f"Reto DNS publicado para {name}")
        else:
            acme_dns.remove_challenge(name, value)
        return 0
    except Exception as e:
        print(f"acme_dns_hook {action} {name}: {e}", file=sys.stderr)
        return 1


def cmd_update_geoip(force: bool = False) -> int:
    """Descarga/actualiza la base GeoIP (DB-IP gratis) para los países en las
    estadísticas de dominio. Idempotente (no re-baja la del mes salvo --force)."""
    try:
        from scripts.web_stats import update_geoip_db
    except Exception as e:
        logger.error(f"No se pudo importar web_stats: {e}")
        return 0
    ok = update_geoip_db(force=force)
    logger.info("GeoIP actualizada" if ok else "GeoIP no disponible (sin red?)")
    # Los rangos del acceso por país por dominio salen de esta misma base: si ha
    # cambiado, rehacer su caché y la lista de nginx (no hace nada si nadie filtra).
    if ok:
        try:
            from scripts import geo_access
            if not geo_access.cache_ready():
                geo_access.refresh_after_db_update()
        except Exception as e:
            logger.warning(f"No se pudo refrescar el acceso por país: {e}")
    return 0  # nunca bloquea la cadena de updates/install


def cmd_refresh_cloudflare_ips(force: bool = False) -> int:
    """Descarga los rangos de Cloudflare y escribe el conf.d de real_ip de nginx
    (recupera la IP real del visitante tras Cloudflare para rate-limit, logs y
    fail2ban/CrowdSec). Idempotente. Nunca bloquea install/updates."""
    try:
        from scripts.cloudflare_realip import refresh
    except Exception as e:
        logger.error(f"No se pudo importar cloudflare_realip: {e}")
        return 0
    refresh(force=force)
    return 0


def cmd_refresh_suspended_vhosts() -> int:
    """Regenera el vhost de los dominios SUSPENDIDOS (aplica el listen IPv6 a la
    página de suspensión). Idempotente."""
    try:
        from api.models.database import SessionLocal, load_all_models
        from api.models.models_domain import Domain
        from scripts.domain_suspend_manager import DomainSuspendManager
        load_all_models()
    except PermissionError:
        logger.error("Requiere root")
        return 1
    except Exception as e:
        logger.error(f"No se pudo cargar: {e}")
        return 0
    db = SessionLocal()
    mgr = DomainSuspendManager()
    n = 0
    for d in db.query(Domain).filter(Domain.is_suspended == True).all():  # noqa: E712
        try:
            mgr.suspend_domain(d.domain_name)  # regenera el vhost (con IPv6)
            n += 1
        except Exception as e:
            logger.warning(f"No se pudo refrescar suspensión de {d.domain_name}: {e}")
    db.close()
    logger.info(f"refresh_suspended_vhosts: {n} vhosts de suspensión regenerados")
    return 0


def cmd_regenerate_all_vhosts(php_version: str = None, apps_only: bool = False) -> int:
    """Regenera el vhost de TODOS los dominios desde la BD (aplica cambios de la
    plantilla de vhost a dominios existentes). Idempotente.
    php_version: solo los de esa versión (p. ej. tras cambiar sus límites
    globales: el client_max_body_size de nginx parte de ellos).
    apps_only: solo los dominios de tipo «Aplicación» (cambios que solo afectan
    al vhost en modo proxy: no hace falta reescribir los de las webs PHP).
    """
    try:
        from api.models.database import SessionLocal, load_all_models
        from api.models.models_domain import Domain
        from scripts.domain_manager import DomainManager
        load_all_models()
    except PermissionError:
        logger.error("Requiere root")
        return 1
    except Exception as e:
        logger.error(f"No se pudo cargar: {e}")
        return 0
    db = SessionLocal()
    mgr = DomainManager()
    ok = fail = skip = 0
    q = db.query(Domain)
    if php_version:
        q = q.filter(Domain.php_version == php_version)
    for d in q.all():
        # Los dominios solo-correo/DNS no tienen web → no hay vhost que regenerar.
        # Generarles uno apunta a un public_html inexistente y, como Apache valida
        # TODA la config de golpe, un único vhost así hace fallar el configtest y
        # tumba la regeneración del resto de dominios.
        if getattr(d, "mail_dns_only", False):
            skip += 1
            continue
        if apps_only:
            from scripts.app_manager import get_config as _app_config
            _cfg = _app_config(d)
            if not (_cfg.get("enabled") and _cfg.get("port")):
                continue
        try:
            mgr.regenerate_vhost(
                d.user.username, d.domain_name, d.php_version,
                ssl_enabled=d.ssl_enabled, ipv6=d.ipv6, ipv4=d.ipv4,
                force_https=getattr(d, "force_https", False) or False,
                hsts=getattr(d, "hsts_enabled", False) or False,
                canonical_domain=getattr(d, "canonical_domain", "www") or "www",
            )
            ok += 1
        except Exception as e:
            logger.warning(f"No se pudo regenerar {d.domain_name}: {e}")
            fail += 1
    db.close()
    logger.info(f"regenerate_all_vhosts: {ok} regenerados, {fail} con error, {skip} solo-correo/DNS omitidos")
    return 0


def cmd_optimize_all_wp_cron() -> int:
    """Optimiza el wp-cron de TODOS los dominios con WordPress que no lo tengan ya
    (DISABLE_WP_CRON + cron de sistema escalonado, cada 10 min por dominio). Evita
    el wp-cron por visita, que con plugins de tareas frecuentes causa picos de CPU.
    El minuto se reparte por dominio para no arrancarlos todos a la vez. Idempotente."""
    try:
        from api.models.database import SessionLocal, load_all_models
        from api.models.models_domain import Domain
        from scripts import wp_manager as wpm
        from scripts.utils import get_public_html
        from api.routes.domains import _wp_cron_status_db, _wp_optimize_cron_db
        load_all_models()
    except Exception as e:
        logger.error(f"No se pudo cargar: {e}")
        return 0
    db = SessionLocal()
    done = already = skip = fail = 0
    for d in db.query(Domain).all():
        if getattr(d, "mail_dns_only", False):
            skip += 1
            continue
        try:
            owner = d.user.username
            docroot = d.custom_docroot or get_public_html(owner, d.domain_name)
            if not wpm.wp_is_installed(docroot, owner):
                skip += 1
                continue
            if _wp_cron_status_db(d, owner, docroot, db).get("optimized"):
                already += 1
                continue
            _wp_optimize_cron_db(d, owner, docroot, db, enable=True)
            done += 1
            logger.info(f"wp-cron optimizado: {d.domain_name}")
        except Exception as e:
            logger.warning(f"wp-cron {d.domain_name}: {e}")
            fail += 1
    db.close()
    logger.info(f"optimize_all_wp_cron: {done} optimizados, {already} ya lo estaban, "
                f"{skip} sin WP/omitidos, {fail} con error")
    return 0


def cmd_restagger_wp_cron() -> int:
    """Re-escalona los wp-cron YA existentes: cambia su campo 'minute' de '*/5'
    (o cualquier valor) al minuto escalonado por dominio (cada 10 min, repartido)
    para eliminar el pico de load sincronizado. También reescribe el crontab del
    usuario. Idempotente: si ya está en el minuto correcto, no toca nada."""
    try:
        from api.models.database import SessionLocal, load_all_models
        from api.models.models_domain import Domain
        from api.models.models_cron import CronJob
        from scripts import wp_manager as wpm
        from scripts.cron_manager import CronManager
        load_all_models()
    except Exception as e:
        logger.error(f"No se pudo cargar: {e}")
        return 0
    db = SessionLocal()
    cm = CronManager()
    changed = same = fail = 0
    # Solo los CronJob cuyo comment es de wp-cron ("wp-cron: dominio").
    jobs = db.query(CronJob).filter(CronJob.comment.like("wp-cron: %")).all()
    for job in jobs:
        try:
            dom = db.query(Domain).filter(Domain.id == job.domain_id).first()
            if dom is None:
                continue
            target = wpm.wp_cron_minute_field(dom.id)
            if job.minute == target:
                same += 1
                continue
            job.minute = target
            db.commit()
            owner = dom.user.username
            # Reescribir la línea en el crontab del usuario (add_cron reemplaza
            # el bloque existente por cron_id).
            cm.add_cron(username=owner, cron_id=job.id,
                        minute=job.minute, hour=job.hour, day=job.day,
                        month=job.month, weekday=job.weekday,
                        command=job.command, comment=job.comment or "")
            changed += 1
            logger.info(f"wp-cron re-escalonado: {dom.domain_name} -> {target}")
        except Exception as e:
            logger.warning(f"restagger {job.comment}: {e}")
            fail += 1
    db.close()
    logger.info(f"restagger_wp_cron: {changed} reescalonados, {same} ya OK, {fail} error")
    print(f"restagger_wp_cron: {changed} reescalonados, {same} ya OK, {fail} error")
    return 0


def cmd_setup_archive_protection() -> int:
    """Sube el peso de los símbolos de archivo de Rspamd (anti zip-bomb: ratio de
    descompresión enorme y ejecutables empaquetados). Idempotente.
    """
    try:
        from scripts.rspamd_manager import RspamdManager
        RspamdManager().setup_archive_protection()
    except PermissionError:
        logger.error("Requiere root")
        return 1
    except Exception as e:
        logger.error(f"No se pudo aplicar protección de archivos: {e}")
        return 0
    logger.info("setup_archive_protection: protección anti zip-bomb aplicada")
    return 0


def cmd_setup_cyrillic_protection() -> int:
    """Marca como spam (→ Junk) el correo con cuerpo en cirílico (spam de
    formularios web y spam ruso a negocios españoles). Idempotente.
    """
    try:
        from scripts.rspamd_manager import RspamdManager
        RspamdManager().setup_cyrillic_protection()
    except PermissionError:
        logger.error("Requiere root")
        return 1
    except Exception as e:
        logger.error(f"No se pudo aplicar protección cirílico: {e}")
        return 0
    logger.info("setup_cyrillic_protection: penalización de cuerpo cirílico aplicada")
    return 0


def cmd_harden_services() -> int:
    """Endurece servicios: banner SMTP genérico + VRFY off (Postfix) y
    version "none" (BIND). Idempotente.
    """
    try:
        from scripts.service_hardening import ServiceHardeningManager
        res = ServiceHardeningManager().harden_all()
    except PermissionError:
        logger.error("Requiere root")
        return 1
    except Exception as e:
        logger.error(f"No se pudo endurecer servicios: {e}")
        return 0
    logger.info(f"harden_services: {res}")
    return 0


def cmd_fix_mail_folders() -> int:
    """Suscribe las carpetas estándar (Sent/Drafts/Trash/Junk) en TODOS los
    buzones existentes, para que clientes como Thunderbird las muestren (no solo
    INBOX+Trash). Idempotente: doveadm subscribe no falla si ya están. El drop-in
    99-svqpanel-mailboxes.conf (auto=subscribe) cubre los buzones NUEVOS; esto
    arregla los que ya existían con auto=no.
    """
    import os
    import subprocess
    USERS = "/etc/dovecot/users"
    if not os.path.exists(USERS):
        logger.info("fix_mail_folders: sin /etc/dovecot/users (correo no instalado)")
        return 0
    folders = ["INBOX", "Sent", "Drafts", "Trash", "Junk"]
    emails = []
    try:
        with open(USERS) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "@" in line:
                    emails.append(line.split(":", 1)[0])
    except Exception as e:
        logger.error(f"fix_mail_folders: no se pudo leer {USERS}: {e}")
        return 0
    fixed = 0
    for email in emails:
        # Crear (por si falta) y suscribir. check=False / errores ignorados:
        # idempotente y no debe romper la cadena de updates.
        subprocess.run(["doveadm", "mailbox", "create", "-u", email,
                        "Sent", "Drafts", "Trash", "Junk"],
                       capture_output=True)
        r = subprocess.run(["doveadm", "mailbox", "subscribe", "-u", email] + folders,
                           capture_output=True)
        # Fusionar la antigua "Spam" (duplicada) en "Junk": mover sus mensajes a
        # Junk (sin perder nada, y así el antispam los conserva) y desuscribirla
        # para que no aparezca duplicada en el cliente. Solo si Spam existe.
        chk = subprocess.run(["doveadm", "mailbox", "status", "-u", email,
                              "messages", "Spam"], capture_output=True)
        if chk.returncode == 0:
            subprocess.run(["doveadm", "move", "-u", email, "Junk",
                            "mailbox", "Spam", "ALL"], capture_output=True)
            subprocess.run(["doveadm", "mailbox", "unsubscribe", "-u", email, "Spam"],
                           capture_output=True)
        if r.returncode == 0:
            fixed += 1
    logger.info(f"fix_mail_folders: carpetas suscritas en {fixed}/{len(emails)} buzones")
    return 0


def cmd_rebuild_mail_ratelimit() -> int:
    """Reconstruye la config de rate-limit de Rspamd desde la BD, incluyendo el
    NUEVO límite del correo NO autenticado (PHP/localhost) por usuario de sistema.
    Cierra el agujero por el que un sitio web hackeado podía enviar sin tope.
    """
    from api.models.database import get_db
    try:
        from api.routes.mail import _rebuild_rspamd
    except Exception as e:
        logger.error(f"No se pudo importar _rebuild_rspamd: {e}")
        return 0
    db = SessionLocal()
    try:
        _rebuild_rspamd(db)
        logger.info("rebuild_mail_ratelimit: config de Rspamd regenerada (incl. no-auth)")
        return 0
    finally:
        db.close()


def cmd_fix_home_perms(dry_run: bool = False) -> int:
    """Normaliza los permisos del home de los usuarios del panel a 711.

    El home DEBE ser 711: el dueño entra, 'other' NO lista el contenido, pero
    www-data/Apache SÍ puede ATRAVESARLO para servir la web. Casos anómalos que
    corrige:
      - 750 → 711 (bug del revert de SFTP; con 750 'other' no atraviesa → 403)
      - 755 → 711 (homes creados por useradd -m sin chmod; otros podían listar)
    NO toca homes con SFTP-only activo (root:root 755, requisito del chroot):
    se excluyen por owner root. Idempotente.
    """
    import os as _os, subprocess as _sp

    db = SessionLocal()
    try:
        users = db.query(User).all()
        fixed = 0
        for u in users:
            home = f"/home/{u.username}"
            if not _os.path.isdir(home):
                continue
            st = _os.stat(home)
            mode = st.st_mode & 0o777
            # Si el home es de root (SFTP-only chroot activo), no tocar.
            if st.st_uid == 0:
                continue
            if mode != 0o711:
                if dry_run:
                    logger.info(f"  {u.username}: home {oct(mode)[2:]} → 711")
                else:
                    _sp.run(["chmod", "711", home], capture_output=True)
                fixed += 1
        logger.info(f"fix_home_perms: homes normalizados a 711={fixed}")
        return 0
    finally:
        db.close()


def cmd_fix_mail_vhosts(dry_run: bool = False) -> int:
    """Regenera los vhosts de webmail.* y mail.* para quitar el 'listen <IP>'
    atado a la IPv4, que los hacía default de la IP y capturaba tráfico de otros
    server_name (causaba la asimetría IPv4/IPv6 y que www.dominio acabara en
    webmail). Idempotente.
    """
    from scripts.webmail_manager import WebmailManager
    from scripts.mail_tls_manager import MailTLSManager
    try:
        from api.models.models_mail import MailDomain
    except Exception as e:
        logger.error(f"No se pudo importar MailDomain: {e}")
        return 0

    db = SessionLocal()
    try:
        mail_domains = db.query(MailDomain).all()
        wm = WebmailManager()
        web_ok = 0
        for md in mail_domains:
            dom = md.domain_name
            if wm.is_enabled(dom):
                if dry_run:
                    logger.info(f"  {dom}: regeneraría vhost webmail")
                else:
                    try:
                        wm.enable(dom)
                        web_ok += 1
                    except Exception as e:
                        logger.error(f"  {dom}: webmail enable falló: {e}")
        # Vhosts de mail.* (TLS SNI + redirect): rebuild_from_db los reescribe.
        if not dry_run:
            try:
                MailTLSManager().rebuild_from_db(mail_domains)
            except Exception as e:
                logger.error(f"rebuild_from_db (mail vhosts) falló: {e}")
        logger.info(f"fix_mail_vhosts: webmail regenerados={web_ok}, mail rebuild=ok")
        return 0
    finally:
        db.close()


def cmd_backfill_dns_ipv6(dry_run: bool = False) -> int:
    """Backfill de zonas DNS existentes:
      - Rellena DnsZone.ip_address si está NULL (la lista mostraba '—').
      - Para dominios con IPv6 asignada: asegura AAAA + ip6 en el SPF.
      - SPF con la IPv6 GLOBAL del servidor: el correo sale por ella (aunque el
        dominio no tenga IPv6 dedicada); sin ip6 en el SPF → SPF fail en Gmail.
    Idempotente y seguro de re-ejecutar.
    """
    from api.routes.dns import (sync_aaaa_records_for_domain, _get_server_ipv4,
                                _get_server_ipv6, apply_ip6_to_spf, _bump_serial)
    from api.models.models_dns import DnsZone, DnsRecord

    db = SessionLocal()
    try:
        server_ipv6 = _get_server_ipv6(db)
        zonas = db.query(DnsZone).all()
        ip_fix = aaaa_fix = spf_fix = 0
        for z in zonas:
            dom = db.query(Domain).filter(Domain.domain_name == z.domain_name).first()
            # 1) ip_address NULL → poner la IPv4 del dominio o la del servidor
            if not z.ip_address:
                ipv4 = (dom.ipv4 if dom and dom.ipv4 else None) or _get_server_ipv4(db)
                if ipv4:
                    if dry_run:
                        logger.info(f"  {z.domain_name}: rellenaría ip_address={ipv4}")
                    else:
                        z.ip_address = ipv4
                        db.commit()
                    ip_fix += 1
            # 2) dominio con IPv6 dedicada → asegurar el AAAA (para la web/DNS).
            #    OJO: NO tocamos el SPF aquí; el SPF lo decide el paso 3 según por
            #    dónde sale el CORREO (que casi siempre es la IPv6 global, no la
            #    dedicada). Meter la dedicada en el SPF sin que el correo salga por
            #    ella es justo el bug que hay que corregir.
            if dom and dom.ipv6 and not dry_run:
                res = sync_aaaa_records_for_domain(z.domain_name, dom.ipv6, db)
                if res.get("added"):
                    aaaa_fix += 1
            elif dom and dom.ipv6 and dry_run:
                logger.info(f"  {z.domain_name}: sincronizaría AAAA para {dom.ipv6}")
                aaaa_fix += 1

            # 3) SPF: debe listar la IPv6 por la que SALE el correo:
            #    - pref ipv6 + IPv6 dedicada → la dedicada (el admin la eligió).
            #    - resto (caso normal)       → la IPv6 GLOBAL del servidor (con PTR).
            #    apply_ip6_to_spf deja UNA sola ip6, así que corrige tanto los que
            #    no tenían como los que tenían la ip6 equivocada (dedicada sin PTR).
            md = None
            try:
                from api.models.models_mail import MailDomain
                md = db.query(MailDomain).filter(
                    MailDomain.domain_name == z.domain_name).first()
            except Exception:
                pass
            pref = getattr(md, "mail_out_ip_pref", "ipv4") if md else "ipv4"
            spf_ip6 = (dom.ipv6 if (pref == "ipv6" and dom and dom.ipv6) else server_ipv6)
            if spf_ip6:
                spf_rec = (db.query(DnsRecord)
                           .filter(DnsRecord.zone_id == z.id,
                                   DnsRecord.record_type == "TXT",
                                   DnsRecord.name == "@")
                           .filter(DnsRecord.content.like("v=spf1%"))
                           .first())
                if spf_rec:
                    new_spf = apply_ip6_to_spf(spf_rec.content, spf_ip6)
                    if new_spf != spf_rec.content:
                        if dry_run:
                            logger.info(f"  {z.domain_name}: SPF ip6 → {spf_ip6}")
                        else:
                            spf_rec.content = new_spf
                            z.serial = _bump_serial(z.serial)
                            db.commit()
                        spf_fix += 1
        logger.info(f"backfill DNS: ip_address={ip_fix}, AAAA={aaaa_fix}, SPF-ip6={spf_fix}")
        return 0
    finally:
        db.close()


def cmd_export_account(username: str, summary_only: bool = False) -> int:
    """Migrador SVQPanel → SVQPanel (fase 1): vuelca la cuenta en JSON por stdout.
    Lo ejecuta el servidor DESTINO por SSH. La salida lleva secretos descifrados:
    no redirigirla a un fichero. Los logs van a stderr (stdout = solo el JSON)."""
    import json
    from scripts.svq_export import export_account, summary, ExportError
    load_all_models()
    db = SessionLocal()
    try:
        data = export_account(db, username, with_sizes=True)
    except ExportError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    finally:
        db.close()
    out = summary(data) if summary_only else data
    json.dump(out, sys.stdout, ensure_ascii=False, indent=2 if summary_only else None)
    sys.stdout.write("\n")
    return 0


def cmd_svq_plan(host: str, username: str, port: int = 22, ssh_user: str = "root") -> int:
    """Migrador SVQPanel→SVQPanel: ANALIZA (no crea nada) qué pasaría al traer la
    cuenta `username` del SVQPanel `host`. Solo lectura en los dos servidores.
    Autenticación: clave SSH de root (agente/~/.ssh) o SVQ_SSH_PASSWORD en el entorno."""
    import json
    from scripts.svq_import import fetch_export, plan_import, SvqImportError
    load_all_models()
    cfg = {"host": host, "port": port, "user": ssh_user,
           "password": os.environ.get("SVQ_SSH_PASSWORD") or None}
    db = SessionLocal()
    try:
        data = fetch_export(cfg, username)
        plan = plan_import(data, db)
    except SvqImportError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    finally:
        db.close()
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    return 0 if plan["importable"] else 1


def _svq_cfg(host: str, port: int, ssh_user: str) -> dict:
    return {"host": host, "port": port, "user": ssh_user,
            "password": os.environ.get("SVQ_SSH_PASSWORD") or None}


def cmd_svq_migrate(host: str, username: str, port: int = 22, ssh_user: str = "root",
                    yes: bool = False) -> int:
    """Migrador SVQPanel→SVQPanel: trae la cuenta ENTERA (fases 2+3) a este
    servidor: la recrea y copia web, correo y BDs. El DNS NO se publica (las
    zonas quedan inactivas hasta el corte). Exige --yes."""
    import json
    from scripts.svq_import import fetch_export, plan_import, apply_import, SvqImportError
    from scripts.svq_copy import run_copy
    from scripts.hestia_import import ImportReport
    if not yes:
        print("Esto CREA la cuenta en este servidor y copia sus datos. Repite con --yes.",
              file=sys.stderr)
        return 2
    load_all_models()
    cfg = _svq_cfg(host, port, ssh_user)
    db = SessionLocal()
    try:
        data = fetch_export(cfg, username)
        plan = plan_import(data, db)
        if not plan["importable"]:
            print(json.dumps(plan, ensure_ascii=False, indent=2))
            return 1
        report = ImportReport()
        result = apply_import(data, db, report=report)
        copy = run_copy(cfg, data, report)
        result.update(report.to_dict())
        result["copy"] = copy
    except SvqImportError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    finally:
        db.close()
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0 if not result.get("errors") else 1


def cmd_svq_resync(host: str, username: str, port: int = 22, ssh_user: str = "root") -> int:
    """Vuelve a copiar web, correo y BDs desde el origen (solo lo que cambió en
    los ficheros; las BDs se vuelcan enteras) y verifica. Para justo antes del corte."""
    import json
    from scripts.svq_import import fetch_export, SvqImportError
    from scripts.svq_copy import run_copy
    from scripts.hestia_import import ImportReport
    load_all_models()
    cfg = _svq_cfg(host, port, ssh_user)
    db = SessionLocal()
    try:
        from api.models.models_user import User
        if not db.query(User).filter(User.username == username).first():
            print(f"ERROR: «{username}» no está en este panel: primero svq_migrate.", file=sys.stderr)
            return 2
        data = fetch_export(cfg, username)
    except SvqImportError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    finally:
        db.close()
    report = ImportReport()
    copy = run_copy(cfg, data, report)
    out = {**report.to_dict(), "copy": copy}
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    return 0 if not out["errors"] else 1


def cmd_svq_mark_migrated(username: str, to_host: str) -> int:
    """EN EL ORIGEN, tras el corte: marca la cuenta como migrada a `to_host` y
    pausa crons, backups programados y auto-update de WordPress (no borra nada).
    Lo lanza el destino por SSH. Salida: JSON con lo cambiado."""
    import json
    from scripts.svq_cutover import mark_migrated
    load_all_models()
    db = SessionLocal()
    try:
        changed = mark_migrated(db, username, to_host)
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    finally:
        db.close()
    print(json.dumps(changed, ensure_ascii=False))
    return 0


def cmd_sftp_owner_acl() -> int:
    """Update 0178: en las subcuentas SFTP existentes, la web (owner) no podía
    escribir en lo que subía la subcuenta. Aplica grant_owner_access a cada una.
    Idempotente."""
    from scripts.sftp_account_manager import grant_owner_access
    from api.models.models_sftp_account import SftpAccount
    load_all_models()
    db = SessionLocal()
    try:
        accounts = db.query(SftpAccount).all()
        if not accounts:
            print("· no hay subcuentas SFTP")
        for a in accounts:
            owner = a.owner.username if a.owner else None
            if not owner:
                continue
            ok, msg = grant_owner_access(owner, a.username, a.target_path)
            print(("✓ " if ok else "⚠ ") + f"{a.username} → {a.target_path}: {msg}")
    finally:
        db.close()
    return 0


def cmd_sftp_sshd_sync() -> int:
    """Update 0180: genera /etc/ssh/sshd_config.d/svqpanel-sftp-accounts.conf con
    todas las subcuentas SFTP (entran ya dentro de su carpeta; las de solo
    lectura con internal-sftp -R). Valida con sshd -t antes de recargar; si
    falla deja la configuración anterior. Idempotente."""
    from sqlalchemy import text
    from scripts.sftp_account_manager import sync_sshd_from_db
    load_all_models()
    db = SessionLocal()
    try:
        # update.sh aplica los updates ANTES de reiniciar el panel (que es quien
        # crea las columnas nuevas): sin esto el SELECT de read_only fallaría.
        db.execute(text("ALTER TABLE sftp_accounts ADD COLUMN IF NOT EXISTS "
                        "read_only BOOLEAN NOT NULL DEFAULT FALSE"))
        db.commit()
        ok, msg = sync_sshd_from_db(db)
    finally:
        db.close()
    print(("✓ " if ok else "⚠ ") + f"sshd subcuentas SFTP: {msg}")
    return 0 if ok else 1


def cmd_php_global_policy() -> int:
    """Update 0177: aplica a TODAS las versiones de PHP instaladas la política
    del php.ini global (techos 512M / 64M / 64M / 120 s, OPcache, APCu CLI).
    Las versiones instaladas desde el panel nacían con los 2M/8M de Debian.
    Solo sube valores; recarga el FPM de las versiones que cambian. Idempotente."""
    import glob
    import subprocess
    from scripts.php_manager import apply_global_ini_policy
    for ini in sorted(glob.glob("/etc/php/*/fpm/php.ini")):
        version = ini.split("/")[3]
        try:
            changes = apply_global_ini_policy(version)
        except OSError as e:
            print(f"⚠ PHP {version}: {e}")
            continue
        if not changes:
            print(f"· PHP {version}: ya estaba al día")
            continue
        print(f"✓ PHP {version}: " + "; ".join(changes))
        test = subprocess.run([f"php-fpm{version}", "-t"], capture_output=True, text=True, timeout=30)
        if test.returncode != 0:
            print(f"⚠ PHP {version}: php-fpm -t falla, NO se recarga: {test.stderr.strip()[-300:]}")
            continue
        subprocess.run(["systemctl", "reload-or-restart", f"php{version}-fpm"],
                       capture_output=True, timeout=60)
    return 0


def cmd_migrate_nft_conf() -> int:
    """
    Update 0174: lleva /etc/nftables.conf al formato de 0.274.0 (include de
    svqpanel-ports.nft y svqpanel-mysql-remote.nft, set mysql_remote_allow,
    chain svq_pre antes de los puertos base) y mueve las reglas custom / listas
    IP ya generadas a svq_pre. Copia de seguridad, `nft -c` y vuelta atrás si
    algo no valida. Idempotente; nunca devuelve error (no debe parar la cadena
    de updates): si el conf no tiene la forma esperada, lo deja como está.
    """
    import shutil
    import subprocess

    conf = nft.NFT_MAIN_CONF
    if not os.path.isfile(conf):
        print(f"· {conf} no existe; nada que hacer")
        return 0
    with open(conf) as f:
        old = f.read()
    new, changes = nft.patch_main_conf(old)
    if new is None:
        print(f"⚠ {changes[0]}: no se toca. Añade a mano el include de {nft.NFT_PORTS_FILE}")
        return 0

    # Archivos de reglas/listas generados con `add rule … input` → svq_pre
    rule_files = {}
    for path, chain in ((nft.NFT_RULES_FILE, nft.NFT_PRE_CHAIN),
                        (nft.NFT_IPLISTS_FILE, nft.NFT_LISTS_CHAIN)):
        if os.path.isfile(path):
            with open(path) as f:
                txt = f.read()
            moved = nft.move_rules_to_chain(txt, chain)
            if moved != txt:
                rule_files[path] = (txt, moved)
                changes.append(f"reglas de {os.path.basename(path)} → {chain}")

    if not changes:
        print("✓ nftables.conf ya está al día")
        return 0

    # Los includes nuevos tienen que existir (nft -f falla si falta el archivo)
    for path in (nft.NFT_PORTS_FILE, nft.NFT_MYSQL_FILE):
        if not os.path.exists(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "w").close()

    stamp = ".bak-0174"
    shutil.copy2(conf, conf + stamp)
    for path in rule_files:
        shutil.copy2(path, path + stamp)

    def restore():
        shutil.copy2(conf + stamp, conf)
        for path in rule_files:
            shutil.copy2(path + stamp, path)

    with open(conf, "w") as f:
        f.write(new)
    for path, (_, moved) in rule_files.items():
        with open(path, "w") as f:
            f.write(moved)

    chk = subprocess.run([nft.NFT_BIN, "-c", "-f", conf], capture_output=True, text=True, timeout=30)
    if chk.returncode != 0:
        restore()
        print(f"⚠ el conf nuevo no valida; se restaura el anterior: {chk.stderr.strip()[:400]}")
        return 0

    for c in changes:
        print(f"  · {c}")
    try:
        with open(nft.NFT_PORTS_FILE) as f:
            saved = [l for l in f.read().splitlines() if l.startswith("add element")]
        print("  · puertos guardados que se aplican ahora: " + ("; ".join(saved) or "(ninguno: los de fábrica)"))
    except OSError:
        pass

    ok, msg = nft.reload_nftables()
    if not ok:
        restore()
        nft.reload_nftables()
        print(f"⚠ la recarga falló; se restaura el anterior: {msg}")
        return 0
    print("✓ nftables.conf migrado y recargado")
    return 0


def main():
    parser = argparse.ArgumentParser(prog="api.cli", description="SVQPanel CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("sample_metrics", help="Toma muestra de métricas y evalúa alertas")
    sub.add_parser("panel_whitelist_disable", help="RESCATE: desactiva la whitelist de IPs del panel")
    sub.add_parser("backup_panel", help="Backup de la BD y config del propio panel")
    sub.add_parser("sync_panel_ssl", help="Sincroniza el estado SSL del panel en la BD con el cert real")
    sub.add_parser("fix_panel_vhost", help="Límite de subida, timeout de /pma y cabeceras en el vhost del panel")
    sub.add_parser("pma_fpm", help="Pool PHP-FPM propio de phpMyAdmin (límites de subida altos)")
    sub.add_parser("sftp_owner_acl", help="Subcuentas SFTP: que la web pueda escribir en lo que suben")
    sub.add_parser("sftp_sshd_sync", help="Subcuentas SFTP: carpeta de inicio y solo lectura en sshd")
    p_exp = sub.add_parser("export_account",
                           help="Migrador SVQPanel→SVQPanel: vuelca una cuenta en JSON (stdout; contiene secretos)")
    p_exp.add_argument("username")
    p_exp.add_argument("--summary", action="store_true", help="Solo un resumen legible, sin secretos")
    p_plan = sub.add_parser("svq_plan",
                            help="Migrador SVQPanel→SVQPanel: analiza (sin crear nada) traer USUARIO desde HOST")
    p_plan.add_argument("host")
    p_plan.add_argument("username")
    p_plan.add_argument("--port", type=int, default=22)
    p_plan.add_argument("--ssh-user", default="root")
    p_mig = sub.add_parser("svq_migrate",
                           help="Migrador SVQPanel→SVQPanel: trae USUARIO desde HOST (crea y copia; DNS sin publicar)")
    p_mig.add_argument("host")
    p_mig.add_argument("username")
    p_mig.add_argument("--port", type=int, default=22)
    p_mig.add_argument("--ssh-user", default="root")
    p_mig.add_argument("--yes", action="store_true")
    p_rs = sub.add_parser("svq_resync",
                          help="Migrador SVQPanel→SVQPanel: vuelve a copiar web/correo/BDs de USUARIO desde HOST")
    p_rs.add_argument("host")
    p_rs.add_argument("username")
    p_rs.add_argument("--port", type=int, default=22)
    p_rs.add_argument("--ssh-user", default="root")
    p_mk = sub.add_parser("svq_mark_migrated",
                          help="(En el ORIGEN) marca USUARIO como migrado y pausa sus crons/backups")
    p_mk.add_argument("username")
    p_mk.add_argument("--to", required=True)
    sub.add_parser("php_global_policy", help="php.ini global de todas las versiones PHP: techos del panel (512M/64M/120s), OPcache")
    sub.add_parser("migrate_nft_conf", help="nftables.conf: persistir puertos cerrados y reglas antes de los puertos base")
    p_dbimp = sub.add_parser("db_import", help="Importa ~/imports/<fichero> en una BD (uso interno del panel)")
    p_dbimp.add_argument("db_id", type=int)
    p_dbimp.add_argument("filename")
    p_dbimp.add_argument("--force", action="store_true")
    p_dbimp.add_argument("--delete-after", action="store_true")

    p_restore = sub.add_parser("restore_panel",
        help="RESCATE: restaura panel_db desde un backup (destructivo; reinicia el panel)")
    p_restore.add_argument("filename", help="Nombre del dump (panel_db_FECHA.sql.gz)")

    p_admin = sub.add_parser("admin_recover",
        help="RESCATE: recupera/crea acceso de administrador (ejecutar como root)")
    p_admin.add_argument("--username", default=None, help="Usuario admin a resetear o crear")
    p_admin.add_argument("--password", default=None, help="Nueva contraseña (si se omite, se genera)")
    p_admin.add_argument("--email", default=None, help="Email (al crear un admin nuevo)")
    p_admin.add_argument("--list", action="store_true", dest="list_only",
                         help="Solo listar las cuentas de administrador")

    sub.add_parser("pg_clients_install",
        help="Activa PostgreSQL para clientes: instancia aparte de la del panel (idempotente)")

    p_purge = sub.add_parser("purge_user",
        help="Borra un cliente y TODOS sus recursos del sistema (vhosts, correo, DNS, BDs, cron, SFTP…)")
    p_purge.add_argument("username", help="Usuario del panel a eliminar")
    p_purge.add_argument("--yes", action="store_true", help="Confirmar el borrado (sin esto solo avisa)")

    p_moi = sub.add_parser("migrate_mail_out_ip",
        help="Reaplica la IP de salida SMTP por dominio (formato nuevo svqout_* + ipv6/pref)")
    p_moi.add_argument("--dry-run", action="store_true", help="Solo muestra qué haría")

    sub.add_parser("sync_srs_excludes",
        help="Sincroniza SRS_EXCLUDE_DOMAINS (dominios locales) para que SRS solo reescriba reenvíos")

    sub.add_parser("sync_webmail_upload_limit",
        help="Alinea el límite de subida del webmail (nginx+PHP+Roundcube) con el tamaño de mensaje de Postfix")

    p_caa = sub.add_parser("backfill_caa",
        help="Añade CAA (issue+issuewild Let's Encrypt) a las zonas DNS que no lo tengan")
    p_caa.add_argument("--dry-run", action="store_true", help="Solo muestra qué haría")

    p_dkim = sub.add_parser("backfill_dkim",
        help="Genera y publica DKIM en los dominios de correo que no lo tienen (Outlook/Gmail lo exigen)")
    p_dkim.add_argument("--dry-run", action="store_true", help="Solo muestra qué haría")

    p_pns = sub.add_parser("fix_placeholder_ns",
        help="Repara zonas con el NS placeholder (ns1/ns2.svqpanel.local) que no propagan")
    p_pns.add_argument("--dry-run", action="store_true", help="Solo muestra qué haría")

    sub.add_parser("rebuild_mail_ratelimit",
        help="Regenera rate-limit Rspamd (incl. límite del correo no autenticado de PHP/web)")
    sub.add_parser("setup_spam_learning",
        help="Configura el aprendizaje de spam (IMAPSieve + autolearn Bayes)")
    sub.add_parser("setup_spam_to_junk",
        help="Instala el Sieve global que mueve el spam marcado a la carpeta Junk")
    sub.add_parser("ensure_antispam_defaults",
        help="Aplica los umbrales antispam por defecto del panel (3/4/10) si el admin no los personalizó")
    p_rt = sub.add_parser("resync_builtin_templates",
        help="Refresca las plantillas builtin y pasa sus reglas nuevas a los dominios que las usan")
    p_rt.add_argument("--dry-run", action="store_true")
    sub.add_parser("normalize_antispam_actions",
        help="Reescribe actions.conf de Rspamd con add_header conservando los umbrales")
    sub.add_parser("fix_domain_logs_perms",
        help="Devuelve logs/ de cada dominio a usuario:www-data 750")
    sub.add_parser("secure_rspamd_redis",
        help="Protege el Redis global (backend de Rspamd) con contraseña (requirepass)")
    sub.add_parser("setup_auto_updates",
        help="Activa las actualizaciones automáticas de seguridad del SO (unattended-upgrades)")
    sub.add_parser("harden_services",
        help="Endurece Postfix (banner+VRFY) y BIND (version none)")
    sub.add_parser("setup_archive_protection",
        help="Protección anti zip-bomb de Rspamd (sube peso de símbolos de archivo)")
    sub.add_parser("setup_cyrillic_protection",
        help="Marca como spam el correo con cuerpo en cirílico (spam de formularios/ruso)")
    p_regen = sub.add_parser("regenerate_all_vhosts",
        help="Regenera el vhost de todos los dominios desde la BD")
    p_regen.add_argument("--php-version", default=None,
        help="Solo los dominios con esta versión de PHP")
    p_regen.add_argument("--apps-only", action="store_true",
        help="Solo los dominios de tipo Aplicación (vhost en modo proxy)")
    sub.add_parser("optimize_all_wp_cron",
        help="Optimiza el wp-cron de todos los WordPress (DISABLE_WP_CRON + cron sistema)")
    sub.add_parser("restagger_wp_cron",
        help="Re-escalona los wp-cron existentes (minuto repartido por dominio, evita pico de load)")
    sub.add_parser("refresh_suspended_vhosts",
        help="Regenera el vhost de los dominios suspendidos (listen IPv6)")
    p_rs = sub.add_parser("reapply_suspensions",
        help="Vuelve a suspender los dominios suspendidos cuya web se está sirviendo")
    p_rs.add_argument("--dry-run", action="store_true", help="Solo listarlos")
    p_mw = sub.add_parser("malware_scan", help="Escaneo de malware de las webs (incremental)")
    p_mw.add_argument("--domain-id", type=int, default=None)
    p_mw.add_argument("--full", action="store_true", help="Revisar todo, no solo lo nuevo/cambiado")
    p_mw.add_argument("--force", action="store_true", help="Aunque el escaneo nocturno esté apagado")
    p_mw.add_argument("--dry-run", action="store_true", help="Solo informar (JSON): no guarda, no avisa, no toca nada")
    sub.add_parser("install_malware_scanner", help="Instala las unidades systemd y las reglas YARA del escáner")
    p_acme = sub.add_parser("acme_dns_hook",
        help="(certbot) publica/borra el TXT _acme-challenge para certificados wildcard")
    p_acme.add_argument("action", choices=["auth", "cleanup"])
    p_geo = sub.add_parser("update_geoip",
        help="Descarga/actualiza la base GeoIP (países en estadísticas)")
    p_geo.add_argument("--force", action="store_true", help="Re-descargar aunque ya esté la del mes")
    p_cf = sub.add_parser("refresh_cloudflare_ips",
        help="Descarga los rangos de Cloudflare y escribe el conf.d de real_ip de nginx")
    p_cf.add_argument("--force", action="store_true", help="Reescribir y recargar aunque no cambien los rangos")
    p_cr = sub.add_parser("cron_run",
        help="Wrapper de ejecución de un cron (registra historial). Uso: cron_run <id> '<cmd>'")
    p_cr.add_argument("cron_id", type=int)
    p_cr.add_argument("command", help="El comando completo a ejecutar (un solo argumento)")
    p_sub = sub.add_parser("convert_subdomains",
        help="Convierte dominios que son subdominios (zona padre en el panel) al nuevo tratamiento")
    p_sub.add_argument("domains", nargs="*", help="Dominios concretos (vacío = autodetectar todos)")
    p_sub.add_argument("--dry-run", action="store_true", help="Solo listar candidatos, sin cambiar nada")
    sub.add_parser("restore_domain_ipv6",
        help="Vuelve a poner en la interfaz las IPv6 de dominios que faltan (las quitaba borrar un subdominio)")
    sub.add_parser("setup_ipv6_persistence",
        help="Migra IPv6 a systemd-networkd + ruta default persistente (arregla red rota al reiniciar)")
    sub.add_parser("fix_mail_folders",
        help="Suscribe Sent/Drafts/Trash/Junk en buzones existentes (Thunderbird los muestra)")

    p_fhp = sub.add_parser("fix_home_perms",
        help="Repara homes en 750 → 711 (traverse de www-data; arregla 403 Forbidden)")
    p_fhp.add_argument("--dry-run", action="store_true", help="Solo muestra qué haría")

    p_fmv = sub.add_parser("fix_mail_vhosts",
        help="Regenera vhosts webmail.*/mail.* quitando el listen atado a IP (asimetría IPv4/IPv6)")
    p_fmv.add_argument("--dry-run", action="store_true", help="Solo muestra qué haría")

    p_htls = sub.add_parser("harden_tls",
        help="Regenera los vhosts SSL con la política TLS endurecida (cifrados modernos)")
    p_htls.add_argument("--dry-run", action="store_true", help="Solo muestra qué haría")

    p_bf = sub.add_parser("backfill_dns_ipv6",
        help="Rellena ip_address NULL de zonas y añade AAAA+ip6(SPF) a dominios con IPv6")
    p_bf.add_argument("--dry-run", action="store_true", help="Solo muestra qué haría")

    p_canon = sub.add_parser("migrate_canonical_domain",
        help="Aplica el dominio canónico (forzar www por defecto) a dominios existentes; defensivo si www no resuelve")
    p_canon.add_argument("--dry-run", action="store_true", help="Solo muestra qué haría")

    p_wwwc = sub.add_parser("fix_subdomain_www_certs",
        help="Reemite sin www.<sub> los certs de subdominios que lo llevan (rompía la renovación)")
    p_wwwc.add_argument("--dry-run", action="store_true", help="Solo muestra qué haría")

    p_orphan = sub.add_parser("clean_orphan_vhosts",
        help="Detecta/elimina vhosts huérfanos de nginx/Apache (root o logs inexistentes)")
    p_orphan.add_argument("--yes", action="store_true", help="Borrar de verdad (sin esto solo muestra)")

    p_refresh = sub.add_parser("refresh_ip_lists", help="Refresca listas IP vencidas")
    p_refresh.add_argument("--force", action="store_true", help="Refresca todas, ignorar interval")

    sub.add_parser("refresh_user_stats",   help="Recalcula disk + traffic por usuario")
    sub.add_parser("sync_quotas",          help="Reaplica las cuotas de disco de todas las cuentas en el SO (+ marca el correo)")
    sub.add_parser("refresh_domain_stats", help="Recalcula disk_usage por dominio")
    sub.add_parser("refresh_ssl_expires",  help="Sincroniza fechas de expiración SSL desde certbot")
    sub.add_parser("install_ssl_renewal_hook", help="Instala el deploy-hook de certbot (SNI de correo + recargas)")
    sub.add_parser("register_server_ips",  help="Registra las IPs del sistema en la BD (post-instalación)")
    sub.add_parser("dns_cluster_health",      help="Comprueba sincronización del cluster DNS y avisa a admins")
    sub.add_parser("run_scheduled_backups",   help="Ejecuta los backups programados cuyo cron coincide ahora")

    p_pools = sub.add_parser("migrate_php_pools", help="Crea pool PHP-FPM dedicado (seguridad) para dominios sin él")
    p_pools.add_argument("--dry-run", action="store_true", help="Solo muestra lo que haría")
    p_pools.add_argument("--domain", default=None, help="Migrar solo este dominio")
    p_pools.add_argument("--force", action="store_true", help="Reescribe también los pools existentes (aplica nuevas políticas de seguridad)")

    p_ip = sub.add_parser("change_server_ip",
        help="PELIGROSO: cambia la IP principal del servidor (propaga a DNS/vhosts/correo y opc. red del SO)")
    p_ip.add_argument("old_ip", nargs="?", help="IP actual")
    p_ip.add_argument("new_ip", nargs="?", help="IP nueva")
    p_ip.add_argument("--dry-run", action="store_true", help="Solo muestra qué cambiaría, no toca nada")
    p_ip.add_argument("--no-os-network", action="store_true", help="Propaga BD/DNS/vhosts pero NO toca la red del SO")
    p_ip.add_argument("--yes", action="store_true", help="No preguntar (para automatización). PELIGROSO.")
    p_ip.add_argument("--revert-timeout", type=int, default=10, help="Minutos para auto-reversión de red si no se confirma (default 10)")
    p_ip.add_argument("--confirm", action="store_true", help="Confirma un cambio en curso (cancela la auto-reversión)")
    p_ip.add_argument("--rollback", action="store_true", help="Revierte el último cambio (red + BD + zonas)")
    p_ip.add_argument("--autorevert-check", action="store_true", help="(interno) lo ejecuta el timer de auto-reversión")

    p_mig = sub.add_parser("run_migration_job",
        help="(interno) ejecuta la importación de un MigrationJob en este proceso aislado")
    p_mig.add_argument("job_id", type=int, help="ID del MigrationJob a ejecutar")

    args = parser.parse_args()
    if args.cmd == "run_migration_job":
        sys.exit(cmd_run_migration_job(args.job_id))
    if args.cmd == "refresh_ip_lists":
        sys.exit(cmd_refresh_ip_lists(force=args.force))
    if args.cmd == "refresh_user_stats":
        sys.exit(cmd_refresh_user_stats())
    if args.cmd == "sync_quotas":
        sys.exit(cmd_sync_quotas())
    if args.cmd == "refresh_domain_stats":
        sys.exit(cmd_refresh_domain_stats())
    if args.cmd == "refresh_ssl_expires":
        sys.exit(cmd_refresh_ssl_expires())
    if args.cmd == "install_ssl_renewal_hook":
        from scripts.mail_tls_manager import install_renewal_hook
        changed = install_renewal_hook()
        print("✓ hook instalado" if changed else "· hook ya estaba al día")
        sys.exit(0)
    if args.cmd == "register_server_ips":
        sys.exit(cmd_register_server_ips())
    if args.cmd == "dns_cluster_health":
        sys.exit(cmd_dns_cluster_health())
    if args.cmd == "migrate_php_pools":
        sys.exit(cmd_migrate_php_pools(dry_run=args.dry_run, only_domain=args.domain, force=args.force))
    if args.cmd == "change_server_ip":
        sys.exit(cmd_change_server_ip(args))
    if args.cmd == "run_scheduled_backups":
        sys.exit(cmd_run_scheduled_backups())
    if args.cmd == "sample_metrics":
        sys.exit(cmd_sample_metrics())
    if args.cmd == "panel_whitelist_disable":
        sys.exit(cmd_panel_whitelist_disable())
    if args.cmd == "admin_recover":
        sys.exit(cmd_admin_recover(username=args.username, password=args.password,
                                   email=args.email, list_only=args.list_only))
    if args.cmd == "backup_panel":
        sys.exit(cmd_backup_panel())
    if args.cmd == "sync_panel_ssl":
        sys.exit(cmd_sync_panel_ssl())
    if args.cmd == "fix_panel_vhost":
        sys.exit(cmd_fix_panel_vhost())
    if args.cmd == "pma_fpm":
        sys.exit(cmd_pma_fpm())
    if args.cmd == "sftp_owner_acl":
        sys.exit(cmd_sftp_owner_acl())
    if args.cmd == "sftp_sshd_sync":
        sys.exit(cmd_sftp_sshd_sync())
    if args.cmd == "export_account":
        sys.exit(cmd_export_account(args.username, summary_only=args.summary))
    if args.cmd == "svq_plan":
        sys.exit(cmd_svq_plan(args.host, args.username, port=args.port, ssh_user=args.ssh_user))
    if args.cmd == "svq_migrate":
        sys.exit(cmd_svq_migrate(args.host, args.username, port=args.port,
                                 ssh_user=args.ssh_user, yes=args.yes))
    if args.cmd == "svq_mark_migrated":
        sys.exit(cmd_svq_mark_migrated(args.username, args.to))
    if args.cmd == "svq_resync":
        sys.exit(cmd_svq_resync(args.host, args.username, port=args.port, ssh_user=args.ssh_user))
    if args.cmd == "php_global_policy":
        sys.exit(cmd_php_global_policy())
    if args.cmd == "migrate_nft_conf":
        sys.exit(cmd_migrate_nft_conf())
    if args.cmd == "db_import":
        sys.exit(cmd_db_import(args.db_id, args.filename, args.force, args.delete_after))
    if args.cmd == "restore_panel":
        sys.exit(cmd_restore_panel(args.filename))
    if args.cmd == "pg_clients_install":
        sys.exit(cmd_pg_clients_install())
    if args.cmd == "purge_user":
        sys.exit(cmd_purge_user(args.username, yes=args.yes))
    if args.cmd == "clean_orphan_vhosts":
        sys.exit(cmd_clean_orphan_vhosts(yes=args.yes))
    if args.cmd == "migrate_canonical_domain":
        sys.exit(cmd_migrate_canonical_domain(dry_run=args.dry_run))
    if args.cmd == "fix_subdomain_www_certs":
        sys.exit(cmd_fix_subdomain_www_certs(dry_run=args.dry_run))
    if args.cmd == "backfill_dns_ipv6":
        sys.exit(cmd_backfill_dns_ipv6(dry_run=args.dry_run))
    if args.cmd == "harden_tls":
        sys.exit(cmd_harden_tls(dry_run=args.dry_run))
    if args.cmd == "fix_mail_vhosts":
        sys.exit(cmd_fix_mail_vhosts(dry_run=args.dry_run))
    if args.cmd == "fix_home_perms":
        sys.exit(cmd_fix_home_perms(dry_run=args.dry_run))
    if args.cmd == "rebuild_mail_ratelimit":
        sys.exit(cmd_rebuild_mail_ratelimit())
    if args.cmd == "setup_spam_learning":
        sys.exit(cmd_setup_spam_learning())

    if args.cmd == "setup_spam_to_junk":
        sys.exit(cmd_setup_spam_to_junk())
    if args.cmd == "ensure_antispam_defaults":
        sys.exit(cmd_ensure_antispam_defaults())
    if args.cmd == "resync_builtin_templates":
        sys.exit(cmd_resync_builtin_templates(dry_run=args.dry_run))
    if args.cmd == "normalize_antispam_actions":
        sys.exit(cmd_normalize_antispam_actions())
    if args.cmd == "fix_domain_logs_perms":
        sys.exit(cmd_fix_domain_logs_perms())
    if args.cmd == "secure_rspamd_redis":
        sys.exit(cmd_secure_rspamd_redis())
    if args.cmd == "setup_auto_updates":
        sys.exit(cmd_setup_auto_updates())
    if args.cmd == "harden_services":
        sys.exit(cmd_harden_services())
    if args.cmd == "setup_archive_protection":
        sys.exit(cmd_setup_archive_protection())

    if args.cmd == "setup_cyrillic_protection":
        sys.exit(cmd_setup_cyrillic_protection())
    if args.cmd == "regenerate_all_vhosts":
        sys.exit(cmd_regenerate_all_vhosts(args.php_version, getattr(args, "apps_only", False)))
    if args.cmd == "optimize_all_wp_cron":
        sys.exit(cmd_optimize_all_wp_cron())
    if args.cmd == "restagger_wp_cron":
        sys.exit(cmd_restagger_wp_cron())
    if args.cmd == "refresh_suspended_vhosts":
        sys.exit(cmd_refresh_suspended_vhosts())
    if args.cmd == "reapply_suspensions":
        sys.exit(cmd_reapply_suspensions(args.dry_run))
    if args.cmd == "malware_scan":
        sys.exit(cmd_malware_scan(args.domain_id, args.full, args.force, args.dry_run))
    if args.cmd == "install_malware_scanner":
        sys.exit(cmd_install_malware_scanner())
    if args.cmd == "acme_dns_hook":
        sys.exit(cmd_acme_dns_hook(args.action))
    if args.cmd == "update_geoip":
        sys.exit(cmd_update_geoip(force=getattr(args, "force", False)))
    if args.cmd == "refresh_cloudflare_ips":
        sys.exit(cmd_refresh_cloudflare_ips(force=getattr(args, "force", False)))
    if args.cmd == "cron_run":
        sys.exit(cmd_cron_run(args.cron_id, args.command))
    if args.cmd == "convert_subdomains":
        sys.exit(cmd_convert_subdomains(domains=args.domains or None,
                                        dry_run=getattr(args, "dry_run", False)))
    if args.cmd == "restore_domain_ipv6":
        sys.exit(cmd_restore_domain_ipv6())
    if args.cmd == "setup_ipv6_persistence":
        sys.exit(cmd_setup_ipv6_persistence())
    if args.cmd == "fix_mail_folders":
        sys.exit(cmd_fix_mail_folders())
    if args.cmd == "backfill_caa":
        sys.exit(cmd_backfill_caa(dry_run=args.dry_run))
    if args.cmd == "backfill_dkim":
        sys.exit(cmd_backfill_dkim(dry_run=args.dry_run))
    if args.cmd == "fix_placeholder_ns":
        sys.exit(cmd_fix_placeholder_ns(dry_run=args.dry_run))
    if args.cmd == "migrate_mail_out_ip":
        sys.exit(cmd_migrate_mail_out_ip(dry_run=args.dry_run))
    if args.cmd == "sync_srs_excludes":
        sys.exit(cmd_sync_srs_excludes())

    if args.cmd == "sync_webmail_upload_limit":
        sys.exit(cmd_sync_webmail_upload_limit())


if __name__ == "__main__":
    main()
