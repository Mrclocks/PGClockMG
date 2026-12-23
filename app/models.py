from pydantic import BaseModel
from typing import Optional, List, Literal


class PanelPrerequisites(BaseModel):
    pasarguard_required: bool
    pasarguard_required_before: bool
    source_panel_required: bool
    source_panel_required_before: bool
    install_notes: dict[str, str]  # en, fa, ru


class PanelInfo(BaseModel):
    id: str
    name: dict[str, str]
    icon: str
    support_level: Literal["full", "partial", "experimental", "db_only"]
    subscription_mode: Literal["native", "redirect", "changed"]
    description: dict[str, str]
    warnings: dict[str, List[str]]
    prerequisites: PanelPrerequisites
    supported_source_dbs: List[str]
    enabled: bool = True
    coming_soon: bool = False
    show_in_migrate: bool = True


class MigrationRequest(BaseModel):
    source_panel: str
    source_db: str
    source_db_user: Optional[str] = None
    source_db_name: Optional[str] = None
    source_db_password: Optional[str] = None
    source_db_host: str = "127.0.0.1"
    source_db_port: Optional[int] = None
    target_db: str
    target_db_user: Optional[str] = None
    target_db_name: Optional[str] = None
    target_db_password: Optional[str] = None
    target_db_host: str = "127.0.0.1"
    target_db_port: Optional[int] = None
    upload_id: Optional[str] = None
    upload_bundle_id: Optional[str] = None
    install_redirect: bool = True
    # Public base for old→new subscription redirects (3x-ui / Hiddify).
    # Empty → auto default from PasarGuard .env / certs / IP.
    redirect_domain: Optional[str] = None
    redirect_port: Optional[int] = None
    redirect_scheme: Optional[str] = None
    # Optional second hostname for Certbot SAN (panel domain ≠ sub domain).
    panel_domain: Optional[str] = None
    enable_certbot: bool = False
    skip_bad_user_rows: bool = True
    disable_nodes_after_migrate: bool = True
    marzban_mode: Optional[Literal["fresh"]] = "fresh"


class BackupCleanupRequest(BaseModel):
    upload_id: str
    rule_ids: List[str] = []


class DatabaseSwitchRequest(BaseModel):
    target_db: Literal["sqlite", "mysql", "mariadb", "postgresql", "timescaledb"]
    confirmed: bool = False
    admin_gui: bool = True


class PasarguardRestoreRequest(BaseModel):
    upload_id: str
    force: bool = False
    confirmed: bool = False
    target_db: Optional[str] = None
    accept_experimental: bool = False
    disable_nodes_after_restore: bool = False
    skip_bad_user_rows: bool = True
    # Retry path: force skip-bad + more aggressive usage-table shrink before alembic.
    stronger_heal: bool = False
    # Operator accepted running without a way back (e.g. no disk space for a copy).
    allow_without_rollback: bool = False


class UnlockRequest(BaseModel):
    password: str
