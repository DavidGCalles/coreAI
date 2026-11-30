"""
Tests de la provisión declarativa de entidades (ADR-012-001, #112).

El fichero YAML del despliegue declara las identidades del inquilino y el
bootstrap las garantiza con el patrón ensure_* del ADR-011 aplicado a datos:
INSERT ... ON CONFLICT (slug) DO NOTHING, system_default implícito y reclamo
dirigido (aprobado por David, 25 nov) de la fila system_default histórica
auto-vivificada. La tabla jamás se recorta: quitar una entidad del YAML no
la borra (regla aditiva aplicada a filas del despliegue).

[ADR-012-A-001] #127 (gobernanza del registro runtime, D8): el flag
can_register viaja del YAML a la fila, la columna origin queda sellada a
'yaml' en todo lo garantizado por el bootstrap y un slug runtime ganado por
el YAML es RECLAMADO en el siguiente arranque (precedencia raíz, patrón D5
del #112). system_default nace ABIERTO por defecto (decisión de David, 30
nov: sin puerta, la instalación limpia se queda sin registrador) y se revoca
declarándolo en el YAML.

- Unitarios (sin BD): validación del loader (charset, duplicados,
  estructura, malformados) y SQL emitido por ensure_entities contra una
  conexión mockeada.
- Integración (coreai_test_db, cortafuegos del conftest): idempotencia
  exacta sobre BD limpia y con historia, aditividad, fichero ausente o
  vacío con solo system_default y error determinista si es inválido.

DoD del issue #112, caso a caso:
- Idempotencia (N arranques = tabla idéntica, BD limpia y con historia):
  tests de integración de abajo.
- Aditividad (nada se modifica ni se borra): reclamo circunscrito +
  entidad desaparecida del YAML sigue presente.
- Sin YAML / YAML vacío -> solo system_default.
- YAML malformado -> error de arranque claro y determinista (BD intacta:
  la validación corre antes de cualquier DDL o INSERT).
- Charset del id validado al leer el YAML (unitarios del loader).
"""
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import text
from sqlalchemy.dialects import postgresql

from src.db.bootstrap import ensure_entities, ensure_relational_schema
from src.db.entities_config import (
    DECLARED_ROLE,
    ORIGIN_YAML,
    SYSTEM_DEFAULT_CAN_REGISTER,
    SYSTEM_DEFAULT_ROLE,
    SYSTEM_DEFAULT_SLUG,
    EntitiesProvisionError,
    load_entity_declarations,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _apuntar_entities_file(monkeypatch, tmp_path, contenido: str | None) -> str:
    """Hermetic: ENTITIES_FILE siempre explícito en el test (jamás ambient)."""
    if contenido is None:
        path = tmp_path / "entities_ausente.yaml"  # no se crea: fichero ausente
    else:
        path = tmp_path / "entities.yaml"
        path.write_text(contenido, encoding="utf-8")
    monkeypatch.setenv("ENTITIES_FILE", str(path))
    return str(path)


def _mock_conn(order: list) -> MagicMock:
    """Conn mockeada que registra el SQL del bootstrap de entidades."""
    conn = MagicMock()
    conn.dialect = postgresql.dialect()

    async def _execute(stmt, params=None, **kw):
        sql = str(stmt.compile(dialect=conn.dialect)) if hasattr(stmt, "compile") else str(stmt)
        order.append(sql)
        return []

    conn.execute = AsyncMock(side_effect=_execute)
    return conn


# ---------------------------------------------------------------------------
# Unitarios del loader (validación del YAML, fichero y razón en el error)
# ---------------------------------------------------------------------------


def test_loader_fichero_ausente_devuelve_lista_vacia(tmp_path):
    assert load_entity_declarations(str(tmp_path / "no_existe.yaml")) == []


def test_loader_fichero_vacio_devuelve_lista_vacia(tmp_path):
    path = tmp_path / "entities.yaml"
    path.write_text("", encoding="utf-8")
    assert load_entity_declarations(str(path)) == []


def test_loader_yaml_valido_preserva_orden_y_labels(tmp_path):
    path = tmp_path / "entities.yaml"
    path.write_text(
        "entities:\n  - id: coreai-worker\n    label: Lane worker\n  - id: coreai-cron\n",
        encoding="utf-8",
    )
    decls = load_entity_declarations(str(path))
    assert [(d.id, d.label) for d in decls] == [("coreai-worker", "Lane worker"), ("coreai-cron", None)]


def test_loader_raiz_lista_o_escalar_es_malformado(tmp_path):
    path = tmp_path / "entities.yaml"
    path.write_text("- id: coreai-worker\n", encoding="utf-8")
    with pytest.raises(EntitiesProvisionError, match="mapping"):
        load_entity_declarations(str(path))
    path.write_text("42\n", encoding="utf-8")
    with pytest.raises(EntitiesProvisionError, match="mapping"):
        load_entity_declarations(str(path))


def test_loader_clave_desconocida_en_la_raiz_es_malformado(tmp_path):
    path = tmp_path / "entities.yaml"
    path.write_text("entities: []\nroles: []\n", encoding="utf-8")
    with pytest.raises(EntitiesProvisionError, match="claves desconocidas"):
        load_entity_declarations(str(path))


def test_loader_entities_no_lista_es_malformado(tmp_path):
    path = tmp_path / "entities.yaml"
    path.write_text("entities:\n  coreai-worker: {}\n", encoding="utf-8")
    with pytest.raises(EntitiesProvisionError, match="lista"):
        load_entity_declarations(str(path))


def test_loader_direccion_en_vez_de_fichero_es_malformado(tmp_path):
    # La ruta apunta a un directorio: ilegible = determinista, jamás silencio.
    with pytest.raises(EntitiesProvisionError, match="ilegible"):
        load_entity_declarations(str(tmp_path))


def test_loader_charset_del_id_validado(tmp_path):
    path = tmp_path / "entities.yaml"
    for malformed in [
        "entities:\n  - id: David\n",       # mayúsculas
        "entities:\n  - id: 'coreai worker'\n",  # espacio
        "entities:\n  - id: worker@correo\n",  # charset prohibido
        "entities:\n  - id: ''\n",          # vacío
        "entities:\n  - label: sin-id\n",   # id ausente
        "entities:\n  - id: 42\n",          # no string
        "entities:\n  - {}\n",             # entrada vacía
        "entities:\n  - 'coreai-worker'\n",         # entrada no mapping
    ]:
        path.write_text(malformed, encoding="utf-8")
        with pytest.raises(EntitiesProvisionError, match=str(path)):
            load_entity_declarations(str(path))


def test_loader_id_y_label_demasiado_largos_son_malformados(tmp_path):
    path = tmp_path / "entities.yaml"
    path.write_text(f"entities:\n  - id: {'d' * 65}\n", encoding="utf-8")
    with pytest.raises(EntitiesProvisionError, match="excede 64"):
        load_entity_declarations(str(path))
    path.write_text(
        f"entities:\n  - id: coreai-worker\n    label: {'l' * 256}\n", encoding="utf-8"
    )
    with pytest.raises(EntitiesProvisionError, match="excede 255"):
        load_entity_declarations(str(path))


def test_loader_clave_desconocida_en_entrada_es_malformado(tmp_path):
    path = tmp_path / "entities.yaml"
    path.write_text("entities:\n  - id: coreai-worker\n    rol: user\n", encoding="utf-8")
    with pytest.raises(EntitiesProvisionError, match="claves desconocidas"):
        load_entity_declarations(str(path))


def test_loader_label_no_string_es_malformado(tmp_path):
    path = tmp_path / "entities.yaml"
    path.write_text("entities:\n  - id: coreai-worker\n    label: 42\n", encoding="utf-8")
    with pytest.raises(EntitiesProvisionError, match="label debe ser un string"):
        load_entity_declarations(str(path))


def test_loader_ids_duplicados_son_malformados(tmp_path):
    path = tmp_path / "entities.yaml"
    path.write_text("entities:\n  - id: coreai-worker\n  - id: coreai-worker\n", encoding="utf-8")
    with pytest.raises(EntitiesProvisionError, match="duplicado"):
        load_entity_declarations(str(path))


def test_loader_yaml_sintacticamente_roto_es_malformado(tmp_path):
    path = tmp_path / "entities.yaml"
    path.write_text("entities: [ {id: coreai-worker\n", encoding="utf-8")
    with pytest.raises(EntitiesProvisionError, match="YAML inválido"):
        load_entity_declarations(str(path))


def test_loader_el_error_lleva_fichero_y_razon(tmp_path):
    path = tmp_path / "entities.yaml"
    path.write_text("entities:\n  - id: David\n", encoding="utf-8")
    with pytest.raises(EntitiesProvisionError) as exc_info:
        load_entity_declarations(str(path))
    assert str(path) in str(exc_info.value)
    assert "charset" in str(exc_info.value)


def test_loader_flag_can_register_ausente_es_false(tmp_path):
    """D8: ausente = false (compat con YAMLs existentes)."""
    path = tmp_path / "entities.yaml"
    path.write_text("entities:\n  - id: coreai-worker\n", encoding="utf-8")
    (decl,) = load_entity_declarations(str(path))
    assert decl.can_register is False


def test_loader_flag_can_register_presente_se_carga(tmp_path):
    path = tmp_path / "entities.yaml"
    path.write_text(
        "entities:\n"
        "  - id: coreai-worker\n    can_register: true\n"
        "  - id: coreai-cron\n    can_register: false\n",
        encoding="utf-8",
    )
    decls = load_entity_declarations(str(path))
    assert [d.can_register for d in decls] == [True, False]


def test_loader_can_register_no_booleano_es_malformado(tmp_path):
    path = tmp_path / "entities.yaml"
    for malformed in [
        "entities:\n  - id: coreai-worker\n    can_register: 42\n",
        "entities:\n  - id: coreai-worker\n    can_register: 'true'\n",
    ]:
        path.write_text(malformed, encoding="utf-8")
        with pytest.raises(EntitiesProvisionError, match="booleano"):
            load_entity_declarations(str(path))


def test_loader_system_default_declarado_solo_para_la_llave(tmp_path):
    """#127: la entrada de system_default existe para REVOCAR (o confirmar) la
    puerta; es una declaración como cualquier otra — ensure_entities la
    consume como valor del implícito, nunca como fila aparte."""
    from src.db.entities_config import EntityDeclaration

    path = tmp_path / "entities.yaml"
    path.write_text(
        "entities:\n  - id: system_default\n    can_register: false\n",
        encoding="utf-8",
    )
    decls = load_entity_declarations(str(path))
    assert decls == [EntityDeclaration(id="system_default", label=None, can_register=False)]


def test_loader_system_default_con_label_es_malformado(tmp_path):
    path = tmp_path / "entities.yaml"
    path.write_text(
        "entities:\n  - id: system_default\n    label: la puerta\n",
        encoding="utf-8",
    )
    with pytest.raises(EntitiesProvisionError, match="solo admite can_register"):
        load_entity_declarations(str(path))


# ---------------------------------------------------------------------------
# Unitarios de ensure_entities (SQL emitido contra conn mockeada)
# ---------------------------------------------------------------------------


async def test_ensure_entities_clama_la_fila_legacy_e_inserta_en_orden():
    from src.db.entities_config import EntityDeclaration

    order: list = []
    conn = _mock_conn(order)

    declarations = [
        EntityDeclaration(id="coreai-worker", label="Lane worker"),
        EntityDeclaration(id="coreai-cron", label=None),
    ]
    await ensure_entities(conn, declarations)

    # Reclamo primero (la fila legacy de system_default existe antes que nada
    # más), luego system_default implícito, luego las declaradas en orden.
    assert order[0].startswith("UPDATE entities SET slug")
    # Los binds JAMÁS aparecen como :param en el SQL compilado (el dialecto
    # los reescribe a pyformat/format): se verifica como bound params.
    first_params = conn.execute.await_args_list[0].args[1]
    assert first_params == {"slug": SYSTEM_DEFAULT_SLUG, "role": SYSTEM_DEFAULT_ROLE}
    assert order[1].startswith("INSERT INTO entities")
    assert "ON CONFLICT (slug) DO NOTHING" in order[1]
    assert order[2].startswith("INSERT INTO entities")
    assert order[3].startswith("INSERT INTO entities")
    # [ADR-012-A-001] #127: tras los INSERT, el sello de gobernanza por cada
    # slug garantizado (system_default + dos declaradas), en el mismo orden.
    assert order[4].startswith("UPDATE entities SET origin")
    assert order[5].startswith("UPDATE entities SET origin")
    assert order[6].startswith("UPDATE entities SET origin")
    assert len(order) == 7

    # El reclamo está circunscrito: solo filas role='system_default' sin slug
    # y solo si ninguna ha reclamado aún.
    assert "slug IS NULL" in order[0]
    assert "NOT EXISTS" in order[0]


async def test_ensure_entities_roles_correctos_por_tipo_de_entidad():
    from src.db.entities_config import EntityDeclaration

    conn = _mock_conn([])
    declarations = [EntityDeclaration(id="coreai-worker", label=None)]
    await ensure_entities(conn, declarations)

    stmts = [c.args[0] for c in conn.execute.await_args_list]
    system_default_stmt = stmts[1]
    declared_stmt = stmts[2]
    compiled_params = [
        system_default_stmt.compile(dialect=postgresql.dialect()).params,
        declared_stmt.compile(dialect=postgresql.dialect()).params,
    ]
    assert compiled_params[0]["slug"] == SYSTEM_DEFAULT_SLUG
    assert compiled_params[0]["role"] == SYSTEM_DEFAULT_ROLE
    # [ADR-012-A-001] #127: los INSERT viajan sellados — origin='yaml' y el
    # flag según el YAML (system_default ABIERTO por defecto, D8 revisado).
    assert compiled_params[0]["origin"] == ORIGIN_YAML
    assert compiled_params[0]["can_register"] is SYSTEM_DEFAULT_CAN_REGISTER
    assert compiled_params[1]["slug"] == "coreai-worker"
    assert compiled_params[1]["role"] == DECLARED_ROLE
    assert compiled_params[1]["origin"] == ORIGIN_YAML
    assert compiled_params[1]["can_register"] is False


async def test_ensure_entities_sin_declaraciones_inserta_solo_system_default():
    conn = _mock_conn([])
    await ensure_entities(conn, [])
    stmts = [c.args[0] for c in conn.execute.await_args_list]
    assert len(stmts) == 3  # reclamo + system_default implícito + sello
    compiled_insert = str(stmts[1].compile(dialect=postgresql.dialect()))
    assert "ON CONFLICT (slug) DO NOTHING" in compiled_insert
    compiled_seal = str(stmts[2].compile(dialect=postgresql.dialect()))
    assert compiled_seal.startswith("UPDATE entities SET origin")
    assert "IS DISTINCT FROM" in compiled_seal


async def test_ensure_entities_system_default_declarado_revoca_y_no_duplica():
    """[ADR-012-A-001] #127: la entrada de system_default NO es una fila
    aparte — solo decide la llave del implícito (aquí: revocación) — y el
    sello re-sincroniza el flag declarado por slug (raíz de confianza)."""
    from src.db.entities_config import EntityDeclaration

    conn = _mock_conn([])
    declarations = [
        EntityDeclaration(id="system_default", label=None, can_register=False),
        EntityDeclaration(id="coreai-worker", label=None, can_register=True),
    ]
    await ensure_entities(conn, declarations)

    stmts = [c.args[0] for c in conn.execute.await_args_list]
    compiled = [str(s.compile(dialect=postgresql.dialect())) for s in stmts]
    inserts = [s for s, comp in zip(stmts, compiled) if comp.startswith("INSERT INTO entities")]
    seals = [comp for comp in compiled if comp.startswith("UPDATE entities SET origin")]

    assert len(inserts) == 2  # system_default + coreai-worker: sin doble INSERT
    assert len(seals) == 2
    implicito = inserts[0].compile(dialect=postgresql.dialect()).params
    declarada = inserts[1].compile(dialect=postgresql.dialect()).params
    assert implicito["slug"] == SYSTEM_DEFAULT_SLUG
    assert implicito["can_register"] is False  # REVOCADA por el YAML
    assert declarada["slug"] == "coreai-worker"
    assert declarada["can_register"] is True
    # El sello lleva el flag declarado por slug: el reclamo legacy va primero
    # (también 2 args), los sellos quedan detrás con sus valores.
    seal_params = [call.args[1] for call in conn.execute.await_args_list if len(call.args) == 2][1:]
    assert seal_params == [
        {"origin": ORIGIN_YAML, "flag": False, "slug": SYSTEM_DEFAULT_SLUG},
        {"origin": ORIGIN_YAML, "flag": True, "slug": "coreai-worker"},
    ]


# ---------------------------------------------------------------------------
# Integración (coreai_test_db — el cortafuegos del conftest fija la URL)
# ---------------------------------------------------------------------------


async def _limpiar_entidades():
    from src.db.database import engine

    async with engine.begin() as conn:
        # ondelete CASCADE en cadena: sessions -> tasks/messages, events,
        # llm_audit queda en entity_id NULL.
        await conn.execute(text("DELETE FROM entities"))


async def _slugs_presentes() -> dict[str, tuple]:
    from src.db.database import engine

    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text("SELECT slug, role, label, id FROM entities WHERE slug IS NOT NULL")
            )
        ).all()
    return {slug: (role, label, entity_id) for slug, role, label, entity_id in rows}


async def _gobernanza_presente() -> dict[str, tuple]:
    from src.db.database import engine

    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text("SELECT slug, origin, can_register, id FROM entities WHERE slug IS NOT NULL")
            )
        ).all()
    return {slug: (origin, flag, entity_id) for slug, origin, flag, entity_id in rows}


async def test_integracion_bd_limpia_con_dos_declaradas_y_idempotencia_exacta(
    monkeypatch, tmp_path
):
    """DoD: N arranques dejan la tabla idéntica (BD limpia)."""
    yaml_content = (
        "entities:\n"
        "  - id: coreai-worker\n    label: Lane worker\n"
        "  - id: coreai-cron\n"
    )
    _apuntar_entities_file(monkeypatch, tmp_path, yaml_content)

    await _limpiar_entidades()
    await ensure_relational_schema()

    primera = await _slugs_presentes()
    assert set(primera) == {"system_default", "coreai-worker", "coreai-cron"}
    assert primera["system_default"][0] == SYSTEM_DEFAULT_ROLE
    assert primera["coreai-worker"] == (DECLARED_ROLE, "Lane worker", primera["coreai-worker"][2])
    assert primera["coreai-cron"][0] == DECLARED_ROLE

    # Idempotencia exacta: mismos UUIDs tras re-garantizar (dos veces más).
    await ensure_relational_schema()
    await ensure_relational_schema()
    segunda = await _slugs_presentes()
    for slug in primera:
        assert primera[slug][2] == segunda[slug][2]
    assert set(primera) == set(segunda)


async def test_integracion_fichero_ausente_arranque_solo_system_default(monkeypatch, tmp_path):
    _apuntar_entities_file(monkeypatch, tmp_path, None)

    await _limpiar_entidades()
    await ensure_relational_schema()

    presentes = await _slugs_presentes()
    assert set(presentes) == {SYSTEM_DEFAULT_SLUG}


async def test_integracion_fichero_vacio_arranque_solo_system_default(monkeypatch, tmp_path):
    _apuntar_entities_file(monkeypatch, tmp_path, "entities: []\n")

    await _limpiar_entidades()
    await ensure_relational_schema()

    presentes = await _slugs_presentes()
    assert set(presentes) == {SYSTEM_DEFAULT_SLUG}


async def test_integracion_malformado_error_determinista_y_bd_intacta(monkeypatch, tmp_path):
    path = _apuntar_entities_file(monkeypatch, tmp_path, "entities: [ {id: David\n")

    await _limpiar_entidades()
    # La validación corre ANTES de cualquier DDL/INSERT: la mesa queda puesta
    # solo si algún arranque previo ya garantizó el esquema; aquí no importa:
    # un arranque fallido no deja cambios a medias.
    with pytest.raises(EntitiesProvisionError) as exc_info:
        await ensure_relational_schema()
    assert path in str(exc_info.value)

    presentes = await _slugs_presentes()
    assert presentes == {}  # BD intacta: cero INSERT a medias


async def test_integracion_reclama_la_fila_legacy_y_no_toca_a_los_demas(monkeypatch, tmp_path):
    """DoD: sobre BD con historia, la fila system_default auto-vivificada queda
    reclutada (mismo UUID, mismo role) y cualquier otra fila preexistente ni se
    toca ni se borra (aditividad explícita)."""
    from src.db.database import AsyncSessionLocal
    from src.repositories.relational import EntityRepository

    _apuntar_entities_file(monkeypatch, tmp_path, None)

    await ensure_relational_schema()  # esquema garantizado (despliegue limpio)
    await _limpiar_entidades()
    # LA fila legacy del despliegue con historia: auto-vivificada por la
    # frontera VIEJA (role='system_default', slug NULL) y NADA más — el
    # snapshot previo a la familia. El reclamo debe levantarla a identidad
    # declarativa SIN crear una segunda fila system_default.
    async with AsyncSessionLocal() as session:
        legacy_default = await EntityRepository(session).create(role="system_default")
        otra = await EntityRepository(session).create(role="test_historia")
        await session.commit()
        legacy_id = legacy_default.id
        otra_id = otra.id

    await ensure_relational_schema()

    presentes = await _slugs_presentes()
    assert set(presentes) == {SYSTEM_DEFAULT_SLUG}
    assert presentes[SYSTEM_DEFAULT_SLUG][2] == legacy_id  # MISMO UUID: reclamo, no fila nueva

    async with AsyncSessionLocal() as session:
        from src.db.models import Entity

        entidad_ajena = await session.get(Entity, otra_id)
        assert entidad_ajena is not None
        assert entidad_ajena.slug is None  # intacta: el reclamo solo toca system_default
        assert entidad_ajena.role == "test_historia"

    # Idempotencia del reclamo: un segundo arranque no crea ni duplica nada.
    await ensure_relational_schema()
    presentes2 = await _slugs_presentes()
    assert presentes2[SYSTEM_DEFAULT_SLUG][2] == legacy_id
    assert len(presentes2) == 1


async def test_integracion_aditividad_quitar_entidad_del_yaml_no_la_borra(monkeypatch, tmp_path):
    """DoD: nada UPDATEa ni borra filas declaradas preexistentes; quitar una
    entidad del YAML la deja viva (solo deja de garantizarse)."""
    _apuntar_entities_file(monkeypatch, tmp_path, "entities:\n  - id: coreai-worker\n")

    await _limpiar_entidades()
    await ensure_relational_schema()

    worker_id = (await _slugs_presentes())["coreai-worker"][2]

    # Nueva realidad del despliegue: el YAML ya no declara a coreai-worker.
    _apuntar_entities_file(monkeypatch, tmp_path, "entities: []\n")
    await ensure_relational_schema()

    presentes = await _slugs_presentes()
    assert "coreai-worker" in presentes  # sigue viva: la provisión jamás borra
    assert presentes["coreai-worker"][2] == worker_id  # ni se toca: mismo UUID


async def test_integracion_dos_arranques_no_duplican_jamas(monkeypatch, tmp_path):
    """El índice unique de slug + ON CONFLICT DO NOTHING hacen imposible la
    duplicación: dos arranques declarando lo mismo dejan exactamente las
    mismas filas. Idempotencia puntual del INSERT, DoD del issue."""
    _apuntar_entities_file(monkeypatch, tmp_path, "entities:\n  - id: coreai-worker\n")

    await _limpiar_entidades()
    await ensure_relational_schema()
    await ensure_relational_schema()

    from src.db.database import engine

    async with engine.connect() as conn:
        total = (
            await conn.execute(text("SELECT COUNT(*) FROM entities"))
        ).scalar()
    assert total == 2  # system_default + coreai-worker, ni uno más


async def test_integracion_flag_presente_y_ausente_y_origen_sellado(monkeypatch, tmp_path):
    """DoD #127: el flag viaja del YAML a la fila y origin queda sellado a
    'yaml' en todo lo garantizado. system_default nace ABIERTO (D8 revisado,
    David 30 nov): sin declararlo, la puerta de la instalación limpia funciona."""
    yaml_content = (
        "entities:\n"
        "  - id: coreai-worker\n    can_register: true\n"
        "  - id: coreai-cron\n"
    )
    _apuntar_entities_file(monkeypatch, tmp_path, yaml_content)

    await _limpiar_entidades()
    await ensure_relational_schema()

    gob = await _gobernanza_presente()
    assert set(gob) == {"system_default", "coreai-worker", "coreai-cron"}
    assert gob["coreai-worker"][:2] == ("yaml", True)
    assert gob["coreai-cron"][:2] == ("yaml", False)
    assert gob["system_default"][:2] == ("yaml", True)  # puerta abierta por defecto

    # Idempotencia del sello: re-garantizar no cambia nada.
    await ensure_relational_schema()
    assert (await _gobernanza_presente()) == gob


async def test_integracion_system_default_revocado_por_el_yaml(monkeypatch, tmp_path):
    """DoD #127: la entrada de system_default revoca la puerta implícita y
    NO crea una fila aparte; idempotente en el segundo arranque."""
    yaml_content = (
        "entities:\n"
        "  - id: system_default\n    can_register: false\n"
        "  - id: coreai-worker\n"
    )
    _apuntar_entities_file(monkeypatch, tmp_path, yaml_content)

    await _limpiar_entidades()
    await ensure_relational_schema()

    gob = await _gobernanza_presente()
    assert gob["system_default"][:2] == ("yaml", False)  # revocada
    assert gob["coreai-worker"][:2] == ("yaml", False)
    assert len(gob) == 2  # la declaración de system_default NO es fila aparte

    await ensure_relational_schema()
    assert (await _gobernanza_presente()) == gob


async def test_integracion_reclama_el_slug_runtime_ganado_por_el_yaml(monkeypatch, tmp_path):
    """DoD #127 (precedencia raíz, patrón D5 del #112): una fila runtime
    (la que mintará la tool del #128, aquí simulada con su discriminador)
    cuyo slug gana el YAML es RECLAMADA en el siguiente arranque — mismo
    UUID, origin='yaml', flag del YAML — y una runtime NO declarada queda
    intacta."""
    from src.db.database import AsyncSessionLocal
    from src.repositories.relational import EntityRepository

    _apuntar_entities_file(monkeypatch, tmp_path, "entities:\n  - id: coreai-worker\n")
    await _limpiar_entidades()
    await ensure_relational_schema()

    async with AsyncSessionLocal() as session:
        repo = EntityRepository(session)
        runtime_ganada = await repo.create(
            role="user", slug="nueva-identidad", origin="runtime", can_register=False
        )
        runtime_libre = await repo.create(
            role="user", slug="otra-runtime", origin="runtime", can_register=False
        )
        await session.commit()
        runtime_ganada_id = runtime_ganada.id
        runtime_libre_id = runtime_libre.id

    _apuntar_entities_file(
        monkeypatch, tmp_path,
        "entities:\n  - id: coreai-worker\n  - id: nueva-identidad\n    can_register: true\n",
    )
    await ensure_relational_schema()

    gob = await _gobernanza_presente()
    assert gob["nueva-identidad"] == ("yaml", True, runtime_ganada_id)  # MISMO UUID: reclamo
    assert gob["otra-runtime"] == ("runtime", False, runtime_libre_id)  # no declarada: intacta


async def test_integracion_el_yaml_cambia_el_flag_y_la_fila_lo_refleja(monkeypatch, tmp_path):
    """Raíz de confianza (D8): quitar o poner el flag en el YAML se refleja
    en la fila al siguiente arranque — el sello re-sincroniza SOLO
    gobernanza (label sigue aditivo como en el #112)."""
    _apuntar_entities_file(
        monkeypatch, tmp_path, "entities:\n  - id: coreai-worker\n    can_register: true\n"
    )
    await _limpiar_entidades()
    await ensure_relational_schema()
    assert (await _gobernanza_presente())["coreai-worker"][1] is True

    _apuntar_entities_file(monkeypatch, tmp_path, "entities:\n  - id: coreai-worker\n")
    await ensure_relational_schema()
    assert (await _gobernanza_presente())["coreai-worker"][1] is False


async def test_integracion_fila_historica_sin_slug_queda_sin_sello(monkeypatch, tmp_path):
    """El sello es circunscrito a los slugs garantizados: una fila histórica
    sin slug (pre-#112, auto-vivificada) conserva origin NULL — la
    procedencia no se inventa."""
    from src.db.database import AsyncSessionLocal, engine
    from src.repositories.relational import EntityRepository

    _apuntar_entities_file(monkeypatch, tmp_path, "entities:\n  - id: coreai-worker\n")
    await _limpiar_entidades()
    await ensure_relational_schema()

    async with AsyncSessionLocal() as session:
        await EntityRepository(session).create(role="test_historia")
        await session.commit()

    await ensure_relational_schema()

    async with engine.connect() as conn:
        origin = (
            await conn.execute(
                text("SELECT origin FROM entities WHERE role = 'test_historia'")
            )
        ).scalar_one()
    assert origin is None
