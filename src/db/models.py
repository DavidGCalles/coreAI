import uuid
import enum
from datetime import datetime
from sqlalchemy import String, Text, Boolean, JSON, ForeignKey, DateTime, Index, Integer, text
from sqlalchemy.dialects.postgresql import UUID, ENUM as SQLEnum
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func

from src.db.database import Base
from src.schemas.memory import DomainType, Visibility

class SessionStatus(str, enum.Enum):
    ACTIVE = 'ACTIVE'
    CLOSED = 'CLOSED'

class TaskStatus(str, enum.Enum):
    PENDING = 'PENDING'
    RUNNING = 'RUNNING'
    COMPLETED = 'COMPLETED'
    FAILED = 'FAILED'

class Entity(Base):
    __tablename__ = 'entities'
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    
    # Identifica si es un humano, un agente externo, o el propio sistema
    role: Mapped[str] = mapped_column(String(50), default='user')
    # Flexibilidad absoluta para configuraciones del nodo (RBAC, preferencias, keys)
    metadata_payload: Mapped[dict] = mapped_column(JSON, default={})
    
    # [ADR-012-001] #112: identidad declarativa del despliegue. El slug es el
    # discriminador de identidad del ADR-012 (el oráculo que consumirá la
    # frontera); nullable por la regla aditiva (las filas históricas nacieron
    # sin él y el bootstrap solo reclama la de system_default).
    slug: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Etiqueta de presentación, opcional (vive en el YAML del despliegue).
    label: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # [ADR-012-A-001] #127: discriminador de procedencia — 'yaml' sella todo
    # lo que garantiza el bootstrap (sello idempotente en cada arranque);
    # 'runtime' es exclusivo de las filas que minta la tool de registro
    # (ADR-012-A-002 #128). Nullable por la regla aditiva (ADR-011): las
    # filas históricas nacieron sin él — el sello reclama las garantizadas
    # y las que nadie garantiza quedan NULL (la procedencia no se inventa).
    origin: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # [ADR-012-A-001] #127 (D8 del ADR-012-A): privilegio de registro runtime.
    # Solo el YAML lo portea (raíz de confianza: cambiarlo ahí se refleja en
    # la fila al siguiente arranque); las entidades runtime JAMÁS lo reciben
    # (hojas delegadas) y system_default nace ABIERTO por defecto — la puerta
    # de las instalaciones limpias — revocable declarándolo en el YAML
    # (decisión de David, 30 nov). server_default false: el ALTER aditivo del
    # bootstrap backfillea false en la historia (patrón retry_count, 4.4-001).
    can_register: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True, default=False, server_default=text("false")
    )
    
    created_at: Mapped[DateTime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        # [ADR-012-001] #112: discriminador único de identidad — el INSERT del
        # bootstrap garantiza entidades con ON CONFLICT (slug) DO NOTHING.
        Index('idx_entities_slug', 'slug', unique=True),
    )

class Session(Base):
    __tablename__ = 'sessions'
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    entity_id: Mapped[uuid.UUID] = mapped_column(ForeignKey('entities.id', ondelete='CASCADE'))
    
    status: Mapped[SessionStatus] = mapped_column(
        SQLEnum(
            SessionStatus, 
            name='session_status', 
            create_type=False,
            values_callable=lambda obj: [e.value for e in obj]
        ), 
        default=SessionStatus.ACTIVE
    )
    
    created_at: Mapped[DateTime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[DateTime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

class Message(Base):
    __tablename__ = 'messages'
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(ForeignKey('sessions.id', ondelete='CASCADE'))
    
    role: Mapped[str] = mapped_column(String(50))
    content: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(String(255), nullable=True)
    input_type: Mapped[str] = mapped_column(String(50), default='text')
    agent_key: Mapped[str] = mapped_column(String(255), nullable=True)
    consolidated: Mapped[bool] = mapped_column(Boolean, default=False)
    
    visibility: Mapped[Visibility] = mapped_column(
        SQLEnum(
            Visibility, 
            name='memory_visibility', 
            create_type=False,
            values_callable=lambda obj: [e.value for e in obj]
        ), 
        default=Visibility.PRIVATE
    )
    domain: Mapped[DomainType] = mapped_column(
        SQLEnum(
            DomainType, 
            name='memory_domain_type', 
            create_type=False,
            values_callable=lambda obj: [e.value for e in obj]
        ), 
        default=DomainType.CONVERSATION
    )
    
    created_at: Mapped[DateTime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index('idx_messages_session_time', 'session_id', 'created_at'),
    )

class Task(Base):
    __tablename__ = 'tasks'
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(ForeignKey('sessions.id', ondelete='CASCADE'))

    # Titularidad del despacho (ADR-012-002, #113): la entidad que la frontera
    # resolvió al encolar — la DLQ de la 4.4 gana dueño sin tocar su superficie.
    # Nullable por la regla aditiva (ADR-011): las filas históricas nacieron sin
    # dueño y su regla de cierre (D1) vive en el #116. La FK aterriza completa
    # en despliegues limpios (create_all); en un arranque con historia,
    # ensure_columns añade la columna SIN la restricción — la integridad queda
    # garantizada por construcción: la entity_id la resolvió la frontera contra
    # el registro (ADR-012-001) o no se escribió fila alguna.
    entity_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey('entities.id'), nullable=True
    )

    # Actor de trazabilidad (ADR-012-003, #114): free-string de QUIÉN despacha
    # dentro del namespace de la entidad — el declarado o, por omisión, el
    # slug de la entidad resuelta. Re-homed del JSONB del payload a PRIMER
    # NIVEL relacional (ADR-012-004, #115): la identidad del sustrato no vive
    # enterrada en una columna JSON. Nullable por la regla aditiva (ADR-011):
    # las filas anteriores al re-home no se reescriben — el techo de 128 es
    # el mismo que MAX_ACTOR_LENGTH de la frontera (src/schemas/tasks.py).
    actor: Mapped[str | None] = mapped_column(String(128), nullable=True)
    
    status: Mapped[TaskStatus] = mapped_column(
        SQLEnum(
            TaskStatus, 
            name='task_status', 
            create_type=False,
            values_callable=lambda obj: [e.value for e in obj]
        ), 
        default=TaskStatus.PENDING
    )
    payload: Mapped[dict] = mapped_column(JSON, default={})
    
    # Disponibilidad del claim (4.4-001 #103): disponible YA si available_at es
    # NULL, diferida hasta su vencimiento en caso contrario. retry_count nace
    # en 0 — con server_default para que el ALTER aditivo del bootstrap
    # backfillee 0 en las filas de un despliegue con historia (ADR-011).
    retry_count: Mapped[int] = mapped_column(Integer, nullable=True, default=0, server_default=text("0"))
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    
    created_at: Mapped[DateTime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[DateTime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index('idx_tasks_status', 'status', postgresql_where=(status == 'PENDING')),
        # Ventana de claim (4.4-001 #103): cubre justo el subconjunto que
        # evalúa claim_next_task — PENDING × su vencimiento.
        Index('idx_tasks_claim', 'status', 'available_at', postgresql_where=(status == 'PENDING')),
    )

class Event(Base):
    __tablename__ = 'events'
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    entity_id: Mapped[uuid.UUID] = mapped_column(ForeignKey('entities.id', ondelete='CASCADE'))
    
    content: Mapped[str] = mapped_column(Text)
    domain: Mapped[DomainType] = mapped_column(
        SQLEnum(
            DomainType, 
            name='memory_domain_type', 
            create_type=False,
            values_callable=lambda obj: [e.value for e in obj]
        )
    )
    visibility: Mapped[Visibility] = mapped_column(
        SQLEnum(
            Visibility, 
            name='memory_visibility', 
            create_type=False,
            values_callable=lambda obj: [e.value for e in obj]
        )
    )
    consolidated: Mapped[bool] = mapped_column(Boolean, default=False)
    
    created_at: Mapped[DateTime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index('idx_events_owner', 'entity_id'),
    )

class LLMAudit(Base):
    __tablename__ = 'llm_audit'

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    
    # Vinculación opcional al responsable del coste (puede ser un humano, un agente o el propio sistema)
    entity_id: Mapped[uuid.UUID] = mapped_column(ForeignKey('entities.id', ondelete='SET NULL'), nullable=True)
    
    model_used: Mapped[str] = mapped_column(String(100), nullable=False)
    
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    
    created_at: Mapped[DateTime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        # Índice vital para hacer queries de "cuánto ha gastado X este mes" sin escanear toda la tabla
        Index('idx_audit_entity_time', 'entity_id', 'created_at'),
    )
