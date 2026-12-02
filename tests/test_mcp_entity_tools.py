"""
Tests de la tool síncrona de registro runtime de entidades
(ADR-012-A-002, #128): coreai_register_entity.

- D7: única apertura síncrona de escritura de la frontera, acotada a
  `entities` (gobernanza de despliegue, no memory layer — ADR-005 intacto).
- D8: solo despachantes con flag can_register (solo el YAML lo portea);
  las entidades runtime JAMÁS lo heredan.
- D9: colisión de slug (YAML o runtime) = fallo determinista con catálogo
  inline, estilo ADR-006.
- Read-your-writes: la entidad registrada despacha de inmediato, porque la
  frontera del ADR-012-002 resuelve contra la tabla, no contra el YAML.

Integración sobre coreai_test_db (cortafuegos del conftest; el bootstrap de
sesión garantiza system_default con la puerta ABIERTA — D8 revisado 30 nov).
Los helpers de conteo y purga se reutilizan de test_mcp_task_tools (mismo rig).
"""

import json
import uuid

import pytest
from sqlalchemy import select

from src.db.database import AsyncSessionLocal, engine
from src.db.models import Entity
from src.mcp.tools.entity_tools import get_entity_tools, handle_entity_tool
from src.mcp.tools.task_tools import handle_task_tool
from test_mcp_task_tools import _purge_entity_by_slug, _row_counts


@pytest.fixture
async def db_session():
    """Sesión de aserción (la tool gestiona su propia sesión interna)."""
    await engine.dispose()
    async with AsyncSessionLocal() as session:
        yield session


async def _registrar(slug: str, entity: str | None = None, label: str | None = None):
    """Lanza coreai_register_entity con los argumentos mínimos dados."""
    arguments = {"slug": slug}
    if entity is not None:
        arguments["entity"] = entity
    if label is not None:
        arguments["label"] = label
    return await handle_entity_tool("coreai_register_entity", arguments)


async def _entidad_por_slug(db_session, slug: str):
    return (await db_session.execute(
        select(Entity).where(Entity.slug == slug)
    )).scalar_one_or_none()


# =====================================================================
# Superficie del módulo
# =====================================================================

def test_get_entity_tools_expone_exactamente_register_entity():
    """La familia de gobernanza tiene exactamente una tool: coreai_register_entity."""
    assert [t.name for t in get_entity_tools()] == ["coreai_register_entity"]


@pytest.mark.asyncio
async def test_entity_tool_no_gestionada_revierta():
    """Router estricto del módulo: un nombre ajeno revienta."""
    with pytest.raises(ValueError):
        await handle_entity_tool("coreai_nonsense", {})


# =====================================================================
# Esquema de la tool: validación de forma en frontera, cero filas
# =====================================================================

@pytest.mark.asyncio
async def test_register_entity_argumentos_malformados_rebotan_sin_tocar_bd(db_session):
    """
    Forma del sobre (extra=forbid, charset y techos del slug, label máx 255):
    todo rebota síncrono ANTES de abrir sesión — cero filas nuevas en entities.
    """
    before = await _row_counts(db_session)
    casos = [
        {},                                          # slug ausente (requerido)
        {"slug": "Slug-Malo"},                       # charset fuera de [a-z0-9_-]
        {"slug": "a" * 65},                          # sobre el techo de 64
        {"slug": "ok-valido", "clave_fantasma": 1},  # extra=forbid
        {"slug": "ok-valido", "label": "l" * 256},   # label sobre el techo de 255
        {"slug": "ok-valido", "entity": "MALO"},     # despachante fuera de charset
    ]
    for arguments in casos:
        response = await handle_entity_tool("coreai_register_entity", arguments)
        assert response["isError"] is True, f"Debió rebotar: {arguments} -> {response}"

    after = await _row_counts(db_session)
    assert after == before, f"El rechazo mutó la BD: antes {before}, después {after}"


# =====================================================================
# D7 + D8: alta vía system_default (puerta abierta por defecto) y contrato
# de salida completo — nada silencioso
# =====================================================================

@pytest.mark.asyncio
async def test_register_entity_ok_via_system_default_y_fila_runtime(db_session):
    """
    Caso feliz: system_default (garantizado por el bootstrap con can_register
    ABIERTO, D8 revisado 30 nov) registra una entidad runtime. La respuesta
    devuelve la entidad creada completa y la fila nace con origin='runtime',
    can_register=False (las runtime jamás heredan el flag) y role de declarada.
    """
    await _purge_entity_by_slug(db_session, "runtime-test-ok")

    response = await _registrar("runtime-test-ok", label="Entidad runtime de prueba")
    assert response["isError"] is False, f"El registro falló: {response}"
    content = json.loads(response["content"][0]["text"])
    assert content["slug"] == "runtime-test-ok"
    assert content["label"] == "Entidad runtime de prueba"
    assert content["origin"] == "runtime"
    assert content["can_register"] is False
    assert uuid.UUID(content["entity_id"])  # UUID bien formado
    assert content["created_at"]

    fila = await _entidad_por_slug(db_session, "runtime-test-ok")
    assert fila is not None, "La entidad no persistió."
    assert fila.id == uuid.UUID(content["entity_id"])
    assert fila.origin == "runtime"
    assert fila.can_register is False
    assert fila.role == "user"
    assert fila.label == "Entidad runtime de prueba"

    await _purge_entity_by_slug(db_session, "runtime-test-ok")


# =====================================================================
# Read-your-writes: la entidad registrada despacha de inmediato
# =====================================================================

@pytest.mark.asyncio
async def test_register_entity_read_your_writes_despacha_inmediato(db_session):
    """
    D7 read-your-writes: registrar y despachar como la nueva entidad en la
    misma sesión de cliente. La frontera del dispatch resuelve contra la
    tabla (ADR-012-002), no contra el YAML.
    """
    await _purge_entity_by_slug(db_session, "runtime-despacha")

    reg = await _registrar("runtime-despacha")
    assert reg["isError"] is False, f"El registro falló: {reg}"
    nueva_id = json.loads(reg["content"][0]["text"])["entity_id"]

    dispatch = await handle_task_tool("coreai_dispatch_task", {
        "task_type": "vectorize_event",
        "task_payload": {"content": "Despacho inmediato tras registro runtime."},
        "entity": "runtime-despacha",
    })
    assert dispatch["isError"] is False, f"El dispatch inmediato rebotó: {dispatch}"
    content = json.loads(dispatch["content"][0]["text"])
    assert content["entity_id"] == nueva_id, "La frontera no resolvió la entidad recién registrada."

    await _purge_entity_by_slug(db_session, "runtime-despacha")


# =====================================================================
# D8: privilegio — sin flag no hay registro; runtime jamás hereda el flag
# =====================================================================

@pytest.mark.asyncio
async def test_register_entity_sin_privilegio_es_fallo_determinista(db_session):
    """D8: despachante resuelto sin can_register → isError explícito, cero filas."""
    await _purge_entity_by_slug(db_session, "sin-flag")
    db_session.add(Entity(role="user", slug="sin-flag", origin="yaml", can_register=False))
    await db_session.commit()

    before = await _row_counts(db_session)
    response = await _registrar("otra-1", entity="sin-flag")

    assert response["isError"] is True, "Sin flag can_register el registro debe rebotar"
    text = response["content"][0]["text"]
    assert "can_register" in text
    assert "sin-flag" in text

    after = await _row_counts(db_session)
    assert after == before, f"El rechazo por privilegio mutó la BD: antes {before}, después {after}"
    assert await _entidad_por_slug(db_session, "otra-1") is None

    await _purge_entity_by_slug(db_session, "sin-flag")


@pytest.mark.asyncio
async def test_register_entity_runtime_no_hereda_el_flag(db_session):
    """D8: una entidad runtime (can_register=False) no puede registrar a su vez."""
    for slug in ("runtime-hija", "runtime-nieta"):
        await _purge_entity_by_slug(db_session, slug)

    reg = await _registrar("runtime-hija")
    assert reg["isError"] is False, f"El registro de la hija falló: {reg}"

    before = await _row_counts(db_session)
    response = await _registrar("runtime-nieta", entity="runtime-hija")
    assert response["isError"] is True, "Una runtime jamás hereda can_register: debe rebotar"
    assert "can_register" in response["content"][0]["text"]

    after = await _row_counts(db_session)
    assert after == before, f"El rechazo mutó la BD: antes {before}, después {after}"

    await _purge_entity_by_slug(db_session, "runtime-hija")


@pytest.mark.asyncio
async def test_register_entity_despachante_no_registrado_es_veneno(db_session):
    """Misma frontera que el dispatch (#113): despachante fantasma = veneno con catálogo."""
    before = await _row_counts(db_session)

    response = await _registrar("otra-2", entity="fantasma-reg")
    assert response["isError"] is True, "El despachante no registrado debe rebotar"
    text = response["content"][0]["text"]
    assert "fantasma-reg" in text
    assert "no está registrada" in text
    assert "determinista" in text
    assert "system_default" in text, "El catálogo inline incluye al implícito"

    after = await _row_counts(db_session)
    assert after == before, f"El veneno dejó filas: antes {before}, después {after}"


# =====================================================================
# D9: colisión de slug = fallo determinista con catálogo inline
# =====================================================================

@pytest.mark.asyncio
async def test_register_entity_colision_con_runtime_y_system_default(db_session):
    """D9: slug ya presente (runtime previa o system_default) → error no recuperable."""
    await _purge_entity_by_slug(db_session, "colisiona")

    primera = await _registrar("colisiona")
    assert primera["isError"] is False, f"El primer registro falló: {primera}"

    before = await _row_counts(db_session)

    segunda = await _registrar("colisiona")
    assert segunda["isError"] is True, "Repetir el mismo slug debe ser colisión determinista"
    text = segunda["content"][0]["text"]
    assert "ya está registrado" in text
    assert "colisiona" in text
    assert "determinista" in text

    contra_default = await _registrar("system_default")
    assert contra_default["isError"] is True, "system_default siempre está registrado: colisión"
    assert "ya está registrado" in contra_default["content"][0]["text"]

    after = await _row_counts(db_session)
    assert after == before, f"La colisión dejó filas: antes {before}, después {after}"

    await _purge_entity_by_slug(db_session, "colisiona")
