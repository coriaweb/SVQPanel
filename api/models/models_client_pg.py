"""
Bases de datos PostgreSQL de clientes (instancia aparte: scripts/pg_clients.py).

Tabla propia, separada de client_databases (MariaDB) A PROPÓSITO: todo el
código de MariaDB (copias, importadores, borrado de cliente, phpMyAdmin,
staging de WordPress…) da por hecho que una fila de client_databases es
MariaDB. Mezclar motores en esa tabla obligaría a revisar cada uno de esos
sitios, y un olvido sería un mysqldump sobre una base que no existe.
"""
from datetime import datetime

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, UniqueConstraint

from api.models.database import Base


class ClientPgDatabase(Base):
    __tablename__ = "client_pg_databases"

    id = Column(Integer, primary_key=True, index=True)
    user_id   = Column(Integer, ForeignKey("users.id",   ondelete="CASCADE"),  nullable=False, index=True)
    domain_id = Column(Integer, ForeignKey("domains.id", ondelete="SET NULL"), nullable=True,  index=True)

    # Nombre real en PostgreSQL: {usuario}_{sufijo}. El rol dueño de la base.
    db_name        = Column(String(63), unique=True, nullable=False, index=True)
    db_name_suffix = Column(String(48), nullable=False)
    db_user        = Column(String(63), unique=True, nullable=False)
    db_user_suffix = Column(String(48), nullable=False)

    # Contraseña cifrada (Fernet, PANEL_ENCRYPTION_KEY) para poder mostrarla de
    # nuevo y, más adelante, para la herramienta web. NULL si no hay clave.
    db_password_enc = Column(String(500), nullable=True)

    conn_limit   = Column(Integer, default=20)       # conexiones simultáneas del rol
    size_mb      = Column(Integer, default=0)        # lo refresca el listado
    is_suspended = Column(Boolean, default=False, nullable=False)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ClientPgRemoteHost(Base):
    """IP autorizada a conectar desde fuera a una base PostgreSQL de cliente.

    Cada fila es una línea `hostssl base rol ip/32` en el pg_hba de la instancia
    de clientes y una regla en el cortafuegos. Fuente de verdad: ambas cosas se
    regeneran desde esta tabla (pg_clients.sync_remote). Nunca rangos ni
    «todas las IPs» (lo valida la API)."""
    __tablename__ = "client_pg_remote_hosts"
    __table_args__ = (UniqueConstraint("database_id", "ip", name="uq_pg_remote_db_ip"),)

    id          = Column(Integer, primary_key=True, index=True)
    database_id = Column(Integer, ForeignKey("client_pg_databases.id", ondelete="CASCADE"),
                         nullable=False, index=True)
    ip          = Column(String(45), nullable=False)
    created_at  = Column(DateTime, default=datetime.utcnow)
