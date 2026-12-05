from sqlalchemy import Column, Integer, String, Boolean, DateTime, Text, Enum, ForeignKey
from sqlalchemy.orm import relationship
from datetime import datetime, timedelta, timezone
from api.models.database import Base
import hashlib
import secrets
import jwt
import os
from enum import Enum as PyEnum

class UserRole(PyEnum):
    """Roles de usuario"""
    ADMIN = "admin"
    RESELLER = "reseller"
    USER = "user"


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(255), unique=True, nullable=False, index=True)
    # Email NO único: el login es por username, no por email. Un mismo dueño
    # puede tener varias cuentas con el mismo email (típico al migrar varios
    # sitios de un cliente). Se indexa para búsquedas, sin restricción de unicidad.
    email = Column(String(255), nullable=False, index=True)
    password_hash = Column(String(255), nullable=False)

    # Información personal
    first_name = Column(String(255), nullable=True)
    last_name = Column(String(255), nullable=True)

    # Sistema
    role = Column(String(50), default="user")  # admin, reseller, user
    is_admin = Column(Boolean, default=False)  # Para compatibilidad hacia atrás
    is_active = Column(Boolean, default=True)
    is_suspended = Column(Boolean, default=False, nullable=False)  # suspensión admin (cascada)

    # Reseller: parent_id apunta al reseller propietario de este usuario
    # NULL = cuenta de nivel superior (admin o reseller directo del sistema)
    parent_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    # Plan asignado (snapshot pattern: los campos siguientes se copian al asignar)
    plan_id   = Column(Integer, ForeignKey("plans.id", ondelete="SET NULL"), nullable=True)
    plan_name = Column(String(64), nullable=True)

    # Límites (los rellena el plan o se editan manualmente; 0 = sin límite)
    domains_limit          = Column(Integer, default=10)
    databases_limit        = Column(Integer, default=5)
    mailboxes_limit        = Column(Integer, default=10)
    dns_zones_limit        = Column(Integer, default=10)
    # Aplicaciones: 0 = no incluidas (ver models_plan). MB reservables en total.
    apps_limit             = Column(Integer, default=0)
    app_memory_mb          = Column(Integer, default=512)
    disk_quota_mb          = Column(Integer, default=1024)
    traffic_quota_mb_month = Column(Integer, default=10240)

    # Stats (actualizadas por cron — Fase 13.2)
    disk_used_mb           = Column(Integer, default=0)
    traffic_used_mb_month  = Column(Integer, default=0)
    stats_updated_at       = Column(DateTime, nullable=True)
    # Desglose del disco usado (web / correo / bases de datos), en MB.
    disk_web_mb            = Column(Integer, default=0)
    disk_mail_mb           = Column(Integer, default=0)
    disk_db_mb             = Column(Integer, default=0)

    # Timestamps
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    last_login = Column(DateTime, nullable=True)

    # Shell access
    shell_path = Column(String(255), default="/bin/bash")
    home_dir = Column(String(255), nullable=True)  # /home/usuario

    # SFTP (Fase 14.2)
    sftp_enabled            = Column(Boolean, default=False, nullable=False)
    sftp_password_set_at    = Column(DateTime, nullable=True)
    ssh_keys_count          = Column(Integer, default=0, nullable=False)

    # 2FA — autenticación de dos factores (TOTP)
    totp_secret     = Column(String(256), nullable=True)   # secreto TOTP cifrado en base32
    totp_enabled    = Column(Boolean, default=False, nullable=False)
    totp_enabled_at = Column(DateTime, nullable=True)

    # Migrador SVQPanel→SVQPanel: la cuenta se trasladó a otro servidor (se marca
    # en el ORIGEN tras el corte; no se borra nada). NULL = no migrada.
    migrated_to = Column(String(255), nullable=True)
    migrated_at = Column(DateTime, nullable=True)

    # Relaciones
    domains      = relationship("Domain",         back_populates="user", cascade="all, delete-orphan")
    mail_domains = relationship("MailDomain",     back_populates="user", cascade="all, delete-orphan")
    databases    = relationship("ClientDatabase", back_populates="user", cascade="all, delete-orphan")
    cron_jobs    = relationship("CronJob",        back_populates="user", cascade="all, delete-orphan")
    # Nota: los clientes de un reseller se consultan por parent_id directamente en las rutas
    
    def set_password(self, password: str):
        """Hash y guarda la contraseña"""
        salt = secrets.token_hex(32)
        pwd_hash = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 100000)
        self.password_hash = f"{salt}${pwd_hash.hex()}"
    
    def check_password(self, password: str) -> bool:
        """Verifica la contraseña"""
        try:
            salt, pwd_hash = self.password_hash.split('$')
            pwd_check = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 100000)
            return pwd_check.hex() == pwd_hash
        except:
            return False

    def generate_token(self, expires_hours: int = 24, extra_claims: dict = None) -> str:
        """Genera el JWT de sesión (24 h por defecto).

        `exp` se construye con datetime CONSCIENTE de zona (timezone.utc): con
        el `utcnow()` naive de antes, PyJWT lo interpretaba como hora LOCAL al
        pasarlo a timestamp, así que en un servidor en Europe/Madrid (+02:00)
        el token duraba 26 h en vez de 24 (y en invierno 25). Duraba de más, no
        de menos, pero el plazo real no era el declarado.
        """
        from api.utils.secret import get_secret_key
        secret = get_secret_key()
        payload = {
            "sub": str(self.id),
            "username": self.username,
            "email": self.email,
            "role": self.role,
            "is_admin": self.is_admin,
            "exp": datetime.now(timezone.utc) + timedelta(hours=expires_hours)
        }
        if extra_claims:
            # p.ej. {"imp": id, "imp_name": username} en "entrar como cliente"
            payload.update(extra_claims)
        return jwt.encode(payload, secret, algorithm="HS256")

    @staticmethod
    def verify_token(token: str) -> dict:
        """Verifica JWT token y devuelve payload"""
        from api.utils.secret import get_secret_key
        secret = get_secret_key()
        try:
            payload = jwt.decode(token, secret, algorithms=["HS256"])
            return payload
        except jwt.ExpiredSignatureError:
            raise ValueError("Token expirado")
        except jwt.InvalidTokenError:
            raise ValueError("Token inválido")

    def can_manage_user(self, other_user: "User") -> bool:
        """¿Puede gestionar los recursos de `other_user`? (sí mismo o, si es
        reseller, sus clientes). Para la lógica completa por rol ver api/utils/scope.py."""
        if self.role == "admin" or self.is_admin:
            return True
        if self.id == other_user.id:
            return True
        if self.role == "reseller":
            # Reseller: además, sus propios clientes (parent_id = self.id)
            return other_user.parent_id == self.id
        return False

    def __repr__(self):
        return f"<User {self.username} ({self.role})>"
