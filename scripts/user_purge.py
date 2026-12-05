"""
user_purge — borrado COMPLETO de un cliente del panel.

Al eliminar un usuario no basta con `userdel -r` + el cascade de SQLAlchemy:
el cascade borra las FILAS de domains/mail_domains/databases/cron…, pero NO
ejecuta la limpieza de sistema que cada recurso necesita. Eso dejaba basura:

  - vhosts nginx y Apache (sites-available + symlink), pools PHP-FPM, FastCGI cache
  - IPv6 colgando en la interfaz de red
  - dominios de correo (mapas Postfix, /etc/dovecot/users, Maildir, DKIM, webmail)
  - zonas DNS (zone file, named.conf.zones y la zona en el SLAVE del cluster)
  - bases de datos y usuarios MariaDB huérfanos
  - crontab en /var/spool/cron/crontabs/{username} (userdel -r NO lo borra)
  - subcuentas SFTP (usuarios Linux + bind-mounts + ACLs)
  - certificados SSL (Let's Encrypt de la web y de mail./webmail., y los propios):
    si se quedan, certbot intenta renovarlos cada día y falla
  - vhost de mail.{dominio} y su entrada en el SNI de Postfix/Dovecot

Este módulo recoge TODA esa limpieza en un único sitio, reutilizable desde el
endpoint DELETE /users/{id} y desde la CLI. Es **best-effort**: intenta todos
los pasos, acumula los fallos y NO aborta por uno; devuelve la lista de avisos
para que el caller decida (igual criterio que delete_database).

IMPORTANTE: hay que llamar a purge_user_system() ANTES de borrar al usuario de
la BD, porque necesita los nombres de dominio, BDs, jaulas SFTP, etc. que el
cascade está a punto de eliminar.
"""

import os
import logging
from typing import List

from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)


def purge_user_system(db: Session, user) -> List[str]:
    """
    Limpia del SISTEMA todos los recursos de `user` (un objeto User de la BD).

    NO toca la BD del panel (eso lo hace el caller con db.delete(user) +
    el cascade). Devuelve la lista de avisos de los pasos que fallaron.
    """
    warnings: List[str] = []
    username = user.username

    # Cargar modelos relacionados de forma perezosa para no crear ciclos de import.
    from api.models.models_domain import Domain
    from api.models.models_mail import MailDomain
    from api.models.models_client_db import ClientDatabase
    from api.models.models_sftp_account import SftpAccount

    # ── 1. Subcuentas SFTP (usuarios Linux propios + bind-mounts) ────────────
    # Se borran primero: son usuarios del sistema enjaulados dentro del home
    # del cliente; si no se desmontan, el rm -rf del home podría tocar el mount.
    try:
        from scripts import sftp_account_manager
        for acc in db.query(SftpAccount).filter(SftpAccount.owner_id == user.id).all():
            try:
                sftp_account_manager.delete_account(
                    owner=username, username=acc.username,
                    jail=acc.jail_path, target=acc.target_path,
                    mount_name=acc.mount_name)
            except Exception as e:
                warnings.append(f"sftp[{acc.username}]: {e}")
    except Exception as e:
        warnings.append(f"sftp: {e}")

    # ── 2. Dominios de correo (Postfix + Dovecot + Maildir + DKIM + webmail) ──
    mail_domains = db.query(MailDomain).filter(MailDomain.user_id == user.id).all()
    purge_mail_domains(db, mail_domains, username, warnings)

    # ── 3a. Bases de datos PostgreSQL (instancia de clientes) ────────────────
    try:
        from api.models.models_client_pg import ClientPgDatabase
        from scripts import pg_clients
        pg_dbs = db.query(ClientPgDatabase).filter(ClientPgDatabase.user_id == user.id).all()
        if pg_dbs and pg_clients.enabled():
            from api.models.models_client_pg import ClientPgRemoteHost
            had_remote = False
            for pdb in pg_dbs:
                try:
                    pg_clients.drop_database(pdb.db_name, pdb.db_user)
                except Exception as e:
                    warnings.append(f"pg_drop[{pdb.db_name}]: {e}")
                had_remote |= db.query(ClientPgRemoteHost).filter(
                    ClientPgRemoteHost.database_id == pdb.id).delete() > 0
            if had_remote:
                db.commit()
                try:
                    pg_clients.sync_remote()      # cerrar pg_hba y cortafuegos
                except Exception as e:
                    warnings.append(f"pg_remote: {e}")
    except Exception as e:
        warnings.append(f"pg: {e}")

    # ── 3. Bases de datos MariaDB (DROP DATABASE + DROP USER) ─────────────────
    databases = db.query(ClientDatabase).filter(ClientDatabase.user_id == user.id).all()
    if databases:
        try:
            from api.routes.databases import _run_mariadb
            for cdb in databases:
                safe_db = cdb.db_name.replace("`", "``")
                safe_user = cdb.db_user.replace("'", "''")
                try:
                    _run_mariadb(f"DROP DATABASE IF EXISTS `{safe_db}`;")
                except Exception as e:
                    warnings.append(f"db_drop[{cdb.db_name}]: {e}")
                try:
                    _run_mariadb(f"DROP USER IF EXISTS '{safe_user}'@'localhost';")
                except Exception as e:
                    warnings.append(f"db_user[{cdb.db_user}]: {e}")
                # Usuarios adicionales y hosts remotos de esa BD
                for du in list(getattr(cdb, "db_users", []) or []):
                    safe_extra = du.username.replace("'", "''")
                    try:
                        _run_mariadb(f"DROP USER IF EXISTS '{safe_extra}'@'localhost';")
                    except Exception as e:
                        warnings.append(f"db_user[{du.db_user}]: {e}")
                for rh in list(getattr(cdb, "remote_hosts", []) or []):
                    safe_host = str(rh.ip).replace("'", "''")
                    try:
                        _run_mariadb(f"DROP USER IF EXISTS '{safe_user}'@'{safe_host}';")
                    except Exception:
                        pass
            try:
                _run_mariadb("FLUSH PRIVILEGES;")
            except Exception:
                pass
        except Exception as e:
            warnings.append(f"db: {e}")

    # ── 4. Dominios web: IPv6, vhost (nginx + Apache), pool PHP, cache ────────
    domains = db.query(Domain).filter(Domain.user_id == user.id).all()
    for d in domains:
        # IPv6 fuera de la interfaz
        if d.ipv6:
            try:
                from scripts.ipv6_manager import release_ipv6_if_unused
                from api.models.models_settings import Settings
                settings = db.query(Settings).filter(Settings.id == 1).first()
                interface = (settings.network_interface
                             if settings and settings.network_interface else "eth0")
                # Fuera solo si no la usa un dominio de OTRO cliente
                release_ipv6_if_unused(db, interface, d.ipv6,
                                       exclude_domain_ids=[x.id for x in domains])
            except Exception as e:
                warnings.append(f"ipv6[{d.domain_name}]: {e}")
        # vhost (nginx + Apache), directorio, pool PHP-FPM
        try:
            from scripts.domain_manager import DomainManager
            DomainManager().delete_domain(d.domain_name, username=username)
        except Exception as e:
            warnings.append(f"domain[{d.domain_name}]: {e}")
        # zona FastCGI cache (delete_domain de la ruta la limpia aparte)
        try:
            from scripts.utils import remove_fastcgi_cache_zone
            remove_fastcgi_cache_zone(d.domain_name)
        except Exception:
            pass
        # checkpoints de safe-update y backups pre-push de staging
        try:
            from scripts.wp_safe_update import remove_domain_checkpoints
            remove_domain_checkpoints(d.domain_name)
        except Exception:
            pass

    # ── 5. Zonas DNS (zone file + named.conf.zones + slave del cluster) ───────
    # Las zonas no tienen user_id: se asocian por nombre de dominio del usuario.
    domain_names = {d.domain_name for d in domains} | alias_names_of(db, [d.id for d in domains])
    purge_dns_zones(db, domain_names, warnings)

    # ── 6. Crontab del sistema (/var/spool/cron/crontabs/{username}) ──────────
    # userdel -r NO lo borra. Lo vaciamos por completo con `crontab -r`.
    # Si el binario `crontab` no está instalado, borramos el fichero a mano.
    import shutil as _shutil
    if _shutil.which("crontab"):
        try:
            from scripts.base import SystemManager  # ejecutor con root
            SystemManager(require_root=True).execute_command(
                ["crontab", "-u", username, "-r"], check=False)
        except Exception as e:
            warnings.append(f"crontab: {e}")
    else:
        spool = f"/var/spool/cron/crontabs/{username}"
        try:
            if os.path.exists(spool):
                os.remove(spool)
        except OSError as e:
            warnings.append(f"crontab: {e}")

    return warnings


def purge_mail_domains(db: Session, mail_domains, username: str, warnings: List[str]) -> None:
    """
    Limpia del sistema una lista de dominios de correo (objetos MailDomain) y
    borra sus filas de la BD. Reproduce EXACTAMENTE DELETE /mail/domains/{id}:
    webmail por dominio (vhost+DNS), Postfix/Dovecot/Maildir, DKIM, Rspamd.
    Reutilizable desde purge_user_system y desde DELETE /domains/{id}.
    """
    if not mail_domains:
        return
    for md in mail_domains:
        dname = md.domain_name
        selector = getattr(md, "dkim_selector", "mail")
        # Borrado TOTAL del vhost webmail (no el 503 de _deactivate_webmail): el
        # dominio se elimina por completo, no debe quedar svqpanel-webmail-{dom}.
        try:
            from scripts.webmail_manager import WebmailManager
            WebmailManager().destroy(dname)
        except Exception as e:
            warnings.append(f"webmail[{dname}]: {e}")
        try:
            from scripts.mail_manager import MailManager
            MailManager().delete_mail_domain(dname, username)
        except Exception as e:
            warnings.append(f"mail[{dname}]: {e}")
        try:
            from scripts.dkim_manager import DkimManager
            DkimManager().remove_key(dname, selector)
        except Exception as e:
            warnings.append(f"dkim[{dname}]: {e}")
        try:
            from scripts.rspamd_manager import RspamdManager
            RspamdManager().remove_domain(dname)
        except Exception:
            pass
        # vhost de mail.{dominio} (rebuild_from_db solo quita los de dominios que
        # siguen en la BD: el de uno borrado se quedaba activo) y sus certificados
        try:
            from scripts.mail_tls_manager import MailTLSManager
            MailTLSManager()._remove_nginx_vhost(dname)
        except Exception as e:
            warnings.append(f"mail_vhost[{dname}]: {e}")
        purge_certs([f"mail.{dname}", f"webmail.{dname}"], warnings)
    # Borrar filas ANTES de regenerar Rspamd para que la config global no incluya
    # los dominios eliminados. El cascade de MailDomain limpia buzones y alias.
    for md in mail_domains:
        db.delete(md)
    db.commit()
    try:
        from api.routes.mail import _rebuild_rspamd
        _rebuild_rspamd(db)
    except Exception as e:
        warnings.append(f"rspamd_rebuild: {e}")
    # SNI de Postfix/Dovecot sin los dominios borrados (seguían cargando su cert)
    try:
        from api.routes.mail import _rebuild_mail_tls
        _rebuild_mail_tls(db)
    except Exception as e:
        warnings.append(f"mail_tls_rebuild: {e}")


def alias_names_of(db: Session, domain_ids) -> set:
    """Nombres de los alias de esos dominios: sus zonas DNS se van con ellos
    (sin el dominio principal quedarían huérfanas, sin dueño que las vea)."""
    if not domain_ids:
        return set()
    try:
        from api.models.models_domain_alias import DomainAlias
        return {a.alias_name for a in db.query(DomainAlias.alias_name)
                .filter(DomainAlias.domain_id.in_(list(domain_ids))).all()}
    except Exception:
        return set()


def purge_dns_zones(db: Session, domain_names, warnings: List[str]) -> None:
    """
    Borra las zonas DNS (DnsZone + DnsRecord) cuyo nombre esté en `domain_names`,
    de la BD y del sistema (zone file + named.conf.zones + slave del cluster).
    Reutilizable desde purge_user_system y desde DELETE /domains/{id}.
    """
    domain_names = set(domain_names or [])
    if not domain_names:
        return
    from api.models.models_dns import DnsZone, DnsRecord
    user_zones = (db.query(DnsZone)
                    .filter(DnsZone.domain_name.in_(domain_names)).all())
    if not user_zones:
        return

    zone_domains = [z.domain_name for z in user_zones]
    for zone in user_zones:
        db.query(DnsRecord).filter(DnsRecord.zone_id == zone.id).delete()
        db.delete(zone)
    db.commit()

    remaining = [z.domain_name for z in db.query(DnsZone)
                 .filter(DnsZone.is_active == True).all()]  # noqa: E712
    removed_in_cluster = False
    try:
        from scripts.dns_cluster import load_cluster, DNSCluster, all_zones_meta
        cluster = load_cluster(db)
        if cluster:
            slave = cluster["slave"] or cluster["master"]
            for dname in zone_domains:
                DNSCluster(panel_id=cluster["panel_id"]).remove_zone(
                    cluster["master"], slave, cluster["tsig"],
                    dname, all_zones_meta(db))
            removed_in_cluster = True
    except Exception as e:
        warnings.append(f"dns_cluster: {e}")
    if not removed_in_cluster:
        try:
            from scripts.dns_manager import DNSManager
            for dname in zone_domains:
                DNSManager().delete_zone(dname, remaining)
        except PermissionError:
            pass
        except Exception as e:
            warnings.append(f"dns: {e}")
    else:
        # Con cluster puede quedar en el BIND local una copia de antes de montarlo.
        # Solo ESA zona: delete_zone reescribe named.conf.zones entero con la BD, y
        # con cluster el BIND local no tiene esos ficheros.
        for dname in zone_domains:
            try:
                remove_local_zone(dname)
            except Exception as e:
                warnings.append(f"dns_local[{dname}]: {e}")


def remove_local_zone(domain: str, conf: str = "/etc/bind/named.conf.zones", reload: bool = True) -> bool:
    """Quita del BIND local SOLO la zona de `domain` (fichero + su bloque en
    named.conf.zones) y recarga si cambió algo. No toca ninguna otra zona."""
    import re
    import subprocess
    from scripts.dns_manager import DNSManager
    mgr = DNSManager.__new__(DNSManager)
    changed = False
    zone_file = DNSManager.zone_file_path(mgr, domain)
    if os.path.exists(zone_file):
        os.remove(zone_file)
        changed = True
    if os.path.exists(conf):
        with open(conf) as f:
            text = f.read()
        block = re.compile(r'zone\s+"' + re.escape(domain) + r'"\s+(?:IN\s+)?\{.*?\n\};?\s*\n?', re.S)
        new = block.sub("", text)
        if new != text:
            with open(conf + ".tmp", "w") as f:
                f.write(new)
            os.replace(conf + ".tmp", conf)
            changed = True
    if changed and reload:
        subprocess.run(["rndc", "reconfig"], capture_output=True, timeout=30)
    return changed


def purge_certs(names, warnings: List[str]) -> None:
    """Borra los certificados de esos nombres: el linaje de certbot (si no,
    certbot intenta renovarlo cada día y falla) y el certificado propio subido."""
    import shutil as _sh
    for name in names:
        if os.path.isfile(f"/etc/letsencrypt/renewal/{name}.conf"):
            try:
                from scripts.ssl_manager import SSLManager
                mgr = SSLManager()
                mgr.execute_command([mgr._get_certbot_path(), "delete", "--cert-name", name,
                                     "--non-interactive"], check=False)
            except Exception as e:
                warnings.append(f"cert[{name}]: {e}")
        try:
            from scripts import custom_ssl
            custom_ssl.remove(name)
        except Exception:
            pass
