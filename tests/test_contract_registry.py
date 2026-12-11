"""
Tests del Registro Central de Contratos de Tarea (ADR-006-001, Issue #43).

Valida:
- validate() acepta/rechaza payload por tipo (vectorize_event, consolidate_memory, vectorize_image_event)
- schema() coincide con model_json_schema() del modelo (cero duplicación)
- list() devuelve el catálogo contratado (stubs excluidos)
- Negativo de frontera: dispatch de un tipo sin contrato → isError explícito
  (no silent pass-through); los tipos contratados siguen despachables.
- ADR-006-003 (#44): el loader vive en la clase del contrato y contract_uri()
  es la única fuente del patrón de URI (placeholder hasta #42).
- Imagen por referencia, contrato v2 (ADR-010-A-001, #144): image_id sustituye
  a image — el data URI muere por completo (extra="forbid" lo rechaza en la
  frontera como veneno) y el oráculo PIL de #61 (stub de 99 bytes,
  decodificación COMPLETA) se aplica sobre los bytes del archivo del inbox.
- Descripción textual opcional en el contrato de imagen (BUG-009 #84):
  content legible que persiste en el punto y el recall devuelve; sin él,
  el payload actual valida idéntico (retrocompatible).
- Contrato de documento (ADR-010-002, #138): identificadores, jamás paths.
"""

import io

import pytest
from pydantic import ValidationError
from PIL import Image

from src.schemas.tasks import TaskType
from src.contracts import (
    task_contract_registry,
    AmendMemoryPointPayload,
    ContractNotRegisteredError,
    CONTRACT_URI_TEMPLATE,
    ConsolidateMemoryPayload,
    VectorizeDocumentEventPayload,
    VectorizeEventPayload,
    VectorizeImageEventPayload,
    contract_uri,
)
from src.mcp.tools.task_tools import handle_task_tool


@pytest.fixture
def inbox(tmp_path, monkeypatch):
    """Inbox monkeypatheado a un tmp_path: la validación de documento (#139)
    y de imagen (#144) en frontera hace I/O real sobre el volumen, así que
    los tests que despachan escriben aquí sus fixtures."""
    monkeypatch.setattr("src.contracts.registry.DOCUMENT_INBOX_DIR", tmp_path)
    monkeypatch.setattr("src.contracts.registry.IMAGE_INBOX_DIR", tmp_path)
    return tmp_path


def _imagen_real(inbox, nombre: str, formato: str):
    """Imagen RASTER real generada con PIL y escrita en el inbox: la frontera
    exige decodificabilidad COMPLETA sobre el archivo (#61 → #144), y un
    fixture inventado ('hello' en bytes) ya no pasa."""
    imagen = Image.new("RGB", (2, 2), (255, 0, 0))
    path = inbox / nombre
    imagen.save(path, format=formato)
    return path


class TestRegistryValidateVectorizeImageEvent:
    """validate() acepta/rechaza el contrato v2 de vectorize_image_event (ADR-010-A-001, #144).

    Cambio rompiente deliberado: `image_id` sustituye a `image` — el data URI
    muere por completo, sin coexistencia de claves: extra="forbid" rechaza la
    clave `image` en frontera como veneno determinista. Path por convención
    data/inbox/<image_id>.<ext>: el charset excluye el path traversal por
    construcción y el cliente jamás manda un path. El evento sigue
    AUTO-ANCLADO (rework 22 oct): SIN text_event_id — la correlación
    texto↔imagen la da la sesión. project (FR-3 #51) viaja en el propio
    evento, no en un registro textual.
    """

    def test_validate_accepts_canonical_payload(self, inbox):
        """Canon mínimo: solo image_id; ext resuelta por glob único
        (foto-1.png → 'png') y defaults materializados."""
        _imagen_real(inbox, "foto-1.png", "PNG")
        validated = task_contract_registry.validate(
            TaskType.VECTORIZE_IMAGE_EVENT, {"image_id": "foto-1"}
        )
        assert validated == {
            "image_id": "foto-1",
            "ext": "png",
            "content": None,
            "project": None,
            "domain": "system",
            "visibility": "private",
        }

    def test_validate_accepts_content(self, inbox):
        """BUG-009 (#84): descripción textual legible opcional — mimetiza el
        contrato del evento de texto. Qué texto mete y quién lo dice es del
        edge client del inquilino: aquí solo se transporta."""
        _imagen_real(inbox, "foto-1.png", "PNG")
        validated = task_contract_registry.validate(
            TaskType.VECTORIZE_IMAGE_EVENT,
            {"image_id": "foto-1", "content": "Catalepsis de la pieza 7"},
        )
        assert validated["content"] == "Catalepsis de la pieza 7"

    def test_validate_rejects_empty_content(self, inbox):
        """Content opcional pero no vacío: "" no es una descripción legible."""
        _imagen_real(inbox, "foto-1.png", "PNG")
        with pytest.raises(ValidationError):
            task_contract_registry.validate(
                TaskType.VECTORIZE_IMAGE_EVENT,
                {"image_id": "foto-1", "content": ""},
            )

    def test_validate_accepts_explicit_project(self, inbox):
        """FR-3 (#51): el proyecto viaja en el propio contrato de imagen."""
        _imagen_real(inbox, "foto-1.png", "PNG")
        validated = task_contract_registry.validate(
            TaskType.VECTORIZE_IMAGE_EVENT,
            {"image_id": "foto-1", "project": "elios-workshop"},
        )
        assert validated["project"] == "elios-workshop"

    def test_validate_rejects_empty_project(self, inbox):
        _imagen_real(inbox, "foto-1.png", "PNG")
        with pytest.raises(ValidationError):
            task_contract_registry.validate(
                TaskType.VECTORIZE_IMAGE_EVENT,
                {"image_id": "foto-1", "project": ""},
            )

    def test_validate_rejects_missing_image_id(self):
        with pytest.raises(ValidationError):
            task_contract_registry.validate(TaskType.VECTORIZE_IMAGE_EVENT, {})

    @pytest.mark.parametrize(
        "bad",
        ["", "con/slash", "..", "../etc/passwd", "con espacio", "punto.interno", "a" * 129],
        ids=["vacio", "slash", "dotdot", "traversal", "espacio", "punto", "129chars"],
    )
    def test_validate_rejects_image_id_fuera_de_charset(self, bad):
        """El charset restringido excluye el path traversal por construcción."""
        with pytest.raises(ValidationError):
            task_contract_registry.validate(
                TaskType.VECTORIZE_IMAGE_EVENT, {"image_id": bad}
            )

    def test_validate_rejects_data_uri_key_como_veneno(self, inbox):
        """Cambio rompiente (#144): la clave `image` ya no existe en el
        contrato — extra="forbid" rechaza el data URI en frontera como
        veneno determinista, sin tarea creada y sin reintento."""
        _imagen_real(inbox, "foto-1.png", "PNG")
        with pytest.raises(ValidationError):
            task_contract_registry.validate(
                TaskType.VECTORIZE_IMAGE_EVENT,
                {
                    "image_id": "foto-1",
                    "image": (
                        "data:image/png;base64,"
                        "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAYAAABytg0kAAAADUlEQVR42mPk"
                        "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
                    ),
                },
            )

    def test_validate_rejects_path_instead_of_image_id(self):
        """Un path local NO viaja: el path se construye por convención desde
        el image_id (el charset lo excluye por construcción)."""
        with pytest.raises(ValidationError):
            task_contract_registry.validate(
                TaskType.VECTORIZE_IMAGE_EVENT,
                {"image_id": "/home/dev/coreAI/scratch/gatos_coco.jpg"},
            )

    def test_validate_rejects_text_event_id_as_ghost_key(self, inbox):
        """text_event_id es clave fantasma: el evento de imagen es auto-anclado
        (la correlación texto↔imagen la da la sesión, no otra tarea)."""
        _imagen_real(inbox, "foto-1.png", "PNG")
        with pytest.raises(ValidationError):
            task_contract_registry.validate(
                TaskType.VECTORIZE_IMAGE_EVENT,
                {
                    "image_id": "foto-1",
                    "text_event_id": "11111111-1111-1111-1111-111111111111",
                },
            )


class TestRegistryValidateAmendMemoryPoint:
    """validate() acepta/rechaza el contrato de amend_memory_point (ADR-009, #89).

    Corrección de metadata de un punto YA almacenado: point_id (UUID tal
    como lo expone el hit del recall) + project corregido. Sin re-embedding,
    idempotente por diseño, punto inexistente = fallo explícito.
    """

    PUNTO = "7c60755c-02a3-4158-b8e4-6600b7650c17"

    def test_validate_accepts_canonical_payload(self):
        validated = task_contract_registry.validate(
            TaskType.AMEND_MEMORY_POINT,
            {"point_id": self.PUNTO, "project": "elios-workshop"},
        )
        assert validated == {"point_id": self.PUNTO, "project": "elios-workshop"}

    def test_validate_normalizes_point_id_to_string(self):
        """El loader normaliza el UUID a su forma canónica en string: el
        motor (y el JSONB) solo reciben payloads canónicos."""
        validated = task_contract_registry.validate(
            TaskType.AMEND_MEMORY_POINT,
            {"point_id": self.PUNTO.upper(), "project": "elios-workshop"},
        )
        assert validated["point_id"] == self.PUNTO
        assert isinstance(validated["point_id"], str)

    def test_validate_rejects_missing_point_id(self):
        with pytest.raises(ValidationError):
            task_contract_registry.validate(
                TaskType.AMEND_MEMORY_POINT, {"project": "elios-workshop"}
            )

    def test_validate_rejects_missing_project(self):
        with pytest.raises(ValidationError):
            task_contract_registry.validate(
                TaskType.AMEND_MEMORY_POINT, {"point_id": self.PUNTO}
            )

    def test_validate_rejects_non_uuid_point_id(self):
        """El point_id viene del hit del recall: un UUID fantasma rebota
        en la frontera, no muere asíncrono en el worker."""
        with pytest.raises(ValidationError):
            task_contract_registry.validate(
                TaskType.AMEND_MEMORY_POINT,
                {"point_id": "no-es-un-uuid", "project": "elios-workshop"},
            )

    def test_validate_rejects_empty_project(self):
        with pytest.raises(ValidationError):
            task_contract_registry.validate(
                TaskType.AMEND_MEMORY_POINT,
                {"point_id": self.PUNTO, "project": ""},
            )

    def test_validate_rejects_extra_keys(self):
        """Clave fantasma: la corrección v1 corrige SOLO project — más
        campos son cambio local posterior, no payload liberal."""
        with pytest.raises(ValidationError):
            task_contract_registry.validate(
                TaskType.AMEND_MEMORY_POINT,
                {"point_id": self.PUNTO, "project": "x", "content": "fantasma"},
            )


class TestRegistryValidateVectorizeDocumentEvent:
    """validate() acepta/rechaza el contrato de vectorize_document_event (ADR-010-002, #138).

    El cliente manda IDENTIFICADORES, jamás paths: el path se construye por
    convención (data/inbox/<document_id>.<ext>) — el path traversal queda
    excluido por construcción (el charset del document_id no admite '/' ni '.').
    """

    def test_validate_accepts_canonical_payload(self, inbox):
        """Canon mínimo: solo document_id; defaults materializados (title/project None).

        La ext la materializa la frontera leyendo el inbox (#139): con un único
        informe-2026_q4.md presente, ext vuelve 'md'."""
        (inbox / "informe-2026_q4.md").write_bytes("# Informe Q4\n".encode("utf-8"))
        validated = task_contract_registry.validate(
            TaskType.VECTORIZE_DOCUMENT_EVENT, {"document_id": "informe-2026_q4"}
        )
        assert validated == {
            "document_id": "informe-2026_q4",
            "title": None,
            "ext": "md",
            "project": None,
            "domain": "system",
            "visibility": "private",
        }

    def test_validate_accepts_title_ext_project_domain_visibility(self, inbox):
        (inbox / "doc-1.pdf").write_bytes(b"%PDF-1.4\n%%EOF")
        validated = task_contract_registry.validate(
            TaskType.VECTORIZE_DOCUMENT_EVENT,
            {
                "document_id": "doc-1",
                "title": "Informe Q4",
                "ext": "pdf",
                "project": "elios-workshop",
                "domain": "conversation",
                "visibility": "shared",
            },
        )
        assert validated["document_id"] == "doc-1"
        assert validated["title"] == "Informe Q4"
        assert validated["ext"] == "pdf"
        assert validated["project"] == "elios-workshop"
        assert validated["domain"] == "conversation"
        assert validated["visibility"] == "shared"

    def test_validate_rejects_missing_document_id(self):
        with pytest.raises(ValidationError):
            task_contract_registry.validate(TaskType.VECTORIZE_DOCUMENT_EVENT, {})

    @pytest.mark.parametrize(
        "bad",
        ["", "con/slash", "..", "../etc/passwd", "con espacio", "punto.interno", "a" * 129],
        ids=["vacio", "slash", "dotdot", "traversal", "espacio", "punto", "129chars"],
    )
    def test_validate_rejects_document_id_fuera_de_charset(self, bad):
        """El charset restringido excluye el path traversal por construcción."""
        with pytest.raises(ValidationError):
            task_contract_registry.validate(
                TaskType.VECTORIZE_DOCUMENT_EVENT, {"document_id": bad}
            )

    def test_validate_rejects_empty_title(self):
        with pytest.raises(ValidationError):
            task_contract_registry.validate(
                TaskType.VECTORIZE_DOCUMENT_EVENT,
                {"document_id": "doc-1", "title": ""},
            )

    def test_validate_rejects_ext_con_punto(self):
        """La extensión viaja SIN el punto: '.pdf' es forma inválida."""
        with pytest.raises(ValidationError):
            task_contract_registry.validate(
                TaskType.VECTORIZE_DOCUMENT_EVENT,
                {"document_id": "doc-1", "ext": ".pdf"},
            )

    def test_validate_rejects_extra_keys(self):
        """Clave fantasma: no hay base64 de documento en el payload (ADR-010)."""
        with pytest.raises(ValidationError):
            task_contract_registry.validate(
                TaskType.VECTORIZE_DOCUMENT_EVENT,
                {"document_id": "doc-1", "content_base64": "JVBERi0..."},
            )


class TestFrontierValidaDocumentoInbox:
    """Validación de documento en frontera leyendo del volumen (ADR-010-003, #139).

    El inbox se monkeypathea a un tmp_path: la validación es I/O real sobre
    archivos, igual que la de imagen con PIL (#61). Lo que pasa el dispatch,
    parsea: todo incumplimiento es fallo de contrato determinista.
    """

    def _escribe(self, inbox, nombre: str, contenido: bytes):
        p = inbox / nombre
        p.write_bytes(contenido)
        return p

    def test_acepta_pdf_y_materializa_ext_resuelta(self, inbox):
        """Sin 'ext' en el payload: glob único sobre doc-1.* → ext materializada."""
        self._escribe(inbox, "doc-1.pdf", "%PDF-1.4 contenido mínimo\n%%EOF".encode("utf-8"))
        validated = task_contract_registry.validate(
            TaskType.VECTORIZE_DOCUMENT_EVENT, {"document_id": "doc-1"}
        )
        assert validated["document_id"] == "doc-1"
        assert validated["ext"] == "pdf"

    def test_acepta_ext_explicita(self, inbox):
        self._escribe(inbox, "doc-1.md", "# Título\ntexto utf-8: áéíóú ñ".encode("utf-8"))
        validated = task_contract_registry.validate(
            TaskType.VECTORIZE_DOCUMENT_EVENT, {"document_id": "doc-1", "ext": "md"}
        )
        assert validated["ext"] == "md"

    @pytest.mark.parametrize("nombre", ["a.md", "a.markdown", "a.txt"])
    def test_acepta_textos_utf8(self, inbox, nombre):
        self._escribe(inbox, nombre, "contenido utf-8 áéíóú ñ".encode("utf-8"))
        doc_id = nombre.rsplit(".", 1)[0]
        validated = task_contract_registry.validate(
            TaskType.VECTORIZE_DOCUMENT_EVENT, {"document_id": doc_id}
        )
        assert validated["document_id"] == doc_id

    def test_rechaza_documento_ausente(self, inbox):
        with pytest.raises(ValidationError) as exc_info:
            task_contract_registry.validate(
                TaskType.VECTORIZE_DOCUMENT_EVENT, {"document_id": "fantasma"}
            )
        assert "no hay ningún archivo" in str(exc_info.value)

    def test_rechaza_ambigüedad_de_glob(self, inbox):
        self._escribe(inbox, "doc-1.pdf", b"%PDF-1.4 x")
        self._escribe(inbox, "doc-1.txt", b"hola")
        with pytest.raises(ValidationError) as exc_info:
            task_contract_registry.validate(
                TaskType.VECTORIZE_DOCUMENT_EVENT, {"document_id": "doc-1"}
            )
        assert "ambigüedad" in str(exc_info.value)

    def test_rechaza_extension_no_permitida(self, inbox):
        self._escribe(inbox, "doc-1.exe", b"MZ...")
        with pytest.raises(ValidationError) as exc_info:
            task_contract_registry.validate(
                TaskType.VECTORIZE_DOCUMENT_EVENT, {"document_id": "doc-1"}
            )
        assert "no está permitida" in str(exc_info.value)

    def test_rechaza_mas_de_25mb(self, inbox):
        p = inbox / "grande.pdf"
        p.write_bytes(b"%PDF-1.4")
        # r+b y no ab: con O_APPEND el write ignora el seek y el archivo
        # quedaría de 10 bytes; así el seek posiciona de verdad.
        with p.open("r+b") as f:
            f.seek(25 * 1024 * 1024)  # archivo sparse: 25 MB + 1 byte sin ocupar disco real
            f.write(b"x")
        with pytest.raises(ValidationError) as exc_info:
            task_contract_registry.validate(
                TaskType.VECTORIZE_DOCUMENT_EVENT, {"document_id": "grande"}
            )
        assert "25 MB" in str(exc_info.value)

    def test_rechaza_pdf_sin_magic_bytes(self, inbox):
        self._escribe(inbox, "falso.pdf", b"esto no es un pdf de verdad")
        with pytest.raises(ValidationError) as exc_info:
            task_contract_registry.validate(
                TaskType.VECTORIZE_DOCUMENT_EVENT, {"document_id": "falso"}
            )
        assert "%PDF" in str(exc_info.value)

    def test_rechaza_texto_no_utf8(self, inbox):
        self._escribe(inbox, "roto.txt", b"\xff\xfe\x00\x01 no es utf-8")
        with pytest.raises(ValidationError) as exc_info:
            task_contract_registry.validate(
                TaskType.VECTORIZE_DOCUMENT_EVENT, {"document_id": "roto"}
            )
        assert "UTF-8" in str(exc_info.value)


class TestFrontierValidaImagenInbox:
    """Validación de imagen en frontera leyendo del volumen (ADR-010-A-001, #144).

    El oráculo PIL de #61 (hallazgo E2E 22 oct: el stub de 99 bytes con
    cabecera JPEG válida murió asíncrono en Infinity con ImageCorruption)
    vive ahora sobre el ARCHIVO del inbox, igual que el de documentos
    (#139): lo que pasa el dispatch, decodifica por completo. Todo
    incumplimiento es fallo de contrato determinista (ImageInboxError ⊂
    ValueError) — reintentarlo solo quema cola y devuelve lo mismo.
    """

    def _escribe(self, inbox, nombre: str, contenido: bytes):
        p = inbox / nombre
        p.write_bytes(contenido)
        return p

    @pytest.mark.parametrize(
        "nombre, formato",
        [
            ("a.jpg", "JPEG"),
            ("a.jpeg", "JPEG"),
            ("a.png", "PNG"),
            ("a.webp", "WEBP"),
            ("a.gif", "GIF"),
            ("a.bmp", "BMP"),
        ],
        ids=["jpg", "jpeg", "png", "webp", "gif", "bmp"],
    )
    def test_formatos_raster_reales_pasan(self, inbox, nombre, formato):
        """Las seis extensiones del contrato, con imágenes reales de PIL,
        pasan y materializan la ext resuelta."""
        _imagen_real(inbox, nombre, formato)
        validated = task_contract_registry.validate(
            TaskType.VECTORIZE_IMAGE_EVENT, {"image_id": "a"}
        )
        assert validated["ext"] == nombre.rsplit(".", 1)[1]

    def test_acepta_ext_explicita(self, inbox):
        _imagen_real(inbox, "a.png", "PNG")
        validated = task_contract_registry.validate(
            TaskType.VECTORIZE_IMAGE_EVENT, {"image_id": "a", "ext": "png"}
        )
        assert validated["ext"] == "png"

    def test_rechaza_imagen_ausente(self, inbox):
        with pytest.raises(ValidationError) as exc_info:
            task_contract_registry.validate(
                TaskType.VECTORIZE_IMAGE_EVENT, {"image_id": "fantasma"}
            )
        assert "no hay ningún archivo" in str(exc_info.value)

    def test_rechaza_ambigüedad_de_glob(self, inbox):
        _imagen_real(inbox, "a.png", "PNG")
        _imagen_real(inbox, "a.bmp", "BMP")
        with pytest.raises(ValidationError) as exc_info:
            task_contract_registry.validate(
                TaskType.VECTORIZE_IMAGE_EVENT, {"image_id": "a"}
            )
        assert "ambigüedad" in str(exc_info.value)

    def test_rechaza_extension_no_permitida(self, inbox):
        self._escribe(inbox, "a.exe", b"MZ...")
        with pytest.raises(ValidationError) as exc_info:
            task_contract_registry.validate(
                TaskType.VECTORIZE_IMAGE_EVENT, {"image_id": "a"}
            )
        assert "no está permitida" in str(exc_info.value)

    def test_rechaza_mas_de_25mb(self, inbox):
        _imagen_real(inbox, "grande.png", "PNG")
        # r+b y no ab: con O_APPEND el write ignora el seek y el archivo
        # quedaría pequeño; así el seek posiciona de verdad.
        with (inbox / "grande.png").open("r+b") as f:
            f.seek(25 * 1024 * 1024)  # archivo sparse: 25 MB + 1 byte sin ocupar disco real
            f.write(b"x")
        with pytest.raises(ValidationError) as exc_info:
            task_contract_registry.validate(
                TaskType.VECTORIZE_IMAGE_EVENT, {"image_id": "grande"}
            )
        assert "25 MB" in str(exc_info.value)

    def test_stub_truncado_de_99_bytes_rebota(self, inbox):
        """LA clase del hallazgo E2E de #61, ahora por referencia: JPEG real
        cortado a 99 bytes (cabecera válida, sin final del archivo). Rebota
        CON el diagnóstico de bytes que delata al truncador."""
        buffer = io.BytesIO()
        Image.new("RGB", (64, 64), (0, 0, 255)).save(buffer, format="JPEG")
        assert buffer.tell() > 99  # fixture válida para el corte
        self._escribe(inbox, "stub.jpeg", buffer.getvalue()[:99])
        with pytest.raises(ValidationError) as exc_info:
            task_contract_registry.validate(
                TaskType.VECTORIZE_IMAGE_EVENT, {"image_id": "stub"}
            )
        mensaje = str(exc_info.value)
        assert "99 bytes" in mensaje
        assert ("truncad" in mensaje.lower()) or ("decodificable" in mensaje.lower())

    def test_imagen_truncada_por_la_mitad_rebota(self, inbox):
        """PNG cortado por la mitad: load() revienta en frontera, no en el lane."""
        buffer = io.BytesIO()
        Image.new("RGB", (64, 64), (0, 255, 0)).save(buffer, format="PNG")
        raw = buffer.getvalue()
        self._escribe(inbox, "mitad.png", raw[: len(raw) // 2])
        with pytest.raises(ValidationError) as exc_info:
            task_contract_registry.validate(
                TaskType.VECTORIZE_IMAGE_EVENT, {"image_id": "mitad"}
            )
        assert "decodificable" in str(exc_info.value)

    def test_extension_mentirosa_rebota(self, inbox):
        """PNG real renombrado a .jpg: el formato PIL debe casar con la
        extensión del archivo, igual que el mime casaba en #61."""
        _imagen_real(inbox, "mentira.jpg", "PNG")
        with pytest.raises(ValidationError) as exc_info:
            task_contract_registry.validate(
                TaskType.VECTORIZE_IMAGE_EVENT, {"image_id": "mentira"}
            )
        assert "declara" in str(exc_info.value)

    def test_svg_renominado_rebota(self, inbox):
        """Semántica anti-SVG (22 oct) hecha CONTRATO, intacta en v2: un SVG
        renombrado a .png no decodifica con PIL (no produce embedding
        numérico) — rebota en la frontera, no en el lane."""
        self._escribe(
            inbox, "vector.png", b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'
        )
        with pytest.raises(ValidationError) as exc_info:
            task_contract_registry.validate(
                TaskType.VECTORIZE_IMAGE_EVENT, {"image_id": "vector"}
            )
        assert "no son una imagen raster decodificable" in str(exc_info.value)


class TestRegistrySchemaAndList:
    """schema() coincide con el modelo; list() devuelve el catálogo contratado."""

    def test_schema_matches_model_json_schema(self):
        """La misma definición que valida es la que se sirve: cero duplicación."""
        assert task_contract_registry.schema(TaskType.VECTORIZE_EVENT) == VectorizeEventPayload.model_json_schema()
        assert task_contract_registry.schema(TaskType.CONSOLIDATE_MEMORY) == ConsolidateMemoryPayload.model_json_schema()
        assert task_contract_registry.schema(TaskType.VECTORIZE_IMAGE_EVENT) == VectorizeImageEventPayload.model_json_schema()
        assert task_contract_registry.schema(TaskType.AMEND_MEMORY_POINT) == AmendMemoryPointPayload.model_json_schema()
        assert task_contract_registry.schema(TaskType.VECTORIZE_DOCUMENT_EVENT) == VectorizeDocumentEventPayload.model_json_schema()

    def test_list_returns_only_contracted_catalog(self):
        """Solo los tipos con lógica real; los stubs no son despachables."""
        assert set(task_contract_registry.list()) == {
            "vectorize_event",
            "consolidate_memory",
            "vectorize_image_event",
            "amend_memory_point",
            "vectorize_document_event",
        }

    def test_schema_of_unregistered_type_raises(self):
        with pytest.raises(ContractNotRegisteredError):
            task_contract_registry.schema(TaskType.DUMMY_TEST_TASK)

    def test_validate_of_unregistered_type_raises(self):
        with pytest.raises(ContractNotRegisteredError):
            task_contract_registry.validate(TaskType.INIT_SESSION, {})


class TestDispatchFrontierContracts:
    """Negativo de frontera (ADR-006-001): sin contrato no hay despacho."""

    @pytest.mark.asyncio
    async def test_dispatch_stub_type_returns_explicit_error(self):
        for stub_type in ("init_session", "dummy_test_task", "extract_entities", "follow_up"):
            response = await handle_task_tool(
                "coreai_dispatch_task",
                {"task_type": stub_type, "task_payload": {}},
            )
            assert response["isError"] is True, f"{stub_type} pasó la frontera sin contrato"
            text = response["content"][0]["text"]
            assert stub_type in text
            assert "contrato" in text.lower()
            # El catálogo contratado viaja en el mensaje (autocorrección del agente)
            assert "vectorize_event" in text
            assert "consolidate_memory" in text

    def test_contracted_types_are_dispatchable(self):
        """Los tipos con lógica real tienen contrato: la frontera los deja pasar.

        La persistencia E2E de un tipo contratado la valida el test de integración
        migrado (test_mcp_task_tools) con su limpieza de BD correspondiente.
        """
        assert task_contract_registry.has_contract(TaskType.VECTORIZE_EVENT)
        assert task_contract_registry.has_contract(TaskType.CONSOLIDATE_MEMORY)
        assert task_contract_registry.has_contract(TaskType.VECTORIZE_IMAGE_EVENT)
        assert task_contract_registry.has_contract(TaskType.AMEND_MEMORY_POINT)
        assert task_contract_registry.has_contract(TaskType.VECTORIZE_DOCUMENT_EVENT)


class TestContractLoader:
    """ADR-006-003 (#44): el loader vive en la clase del contrato, no en la frontera."""

    def test_load_returns_normalized_dict(self):
        loaded = VectorizeEventPayload.load({"content": "x"})
        assert loaded == {
            "content": "x",
            "project": None,
            "domain": "system",
            "visibility": "private",
        }

    def test_load_rejects_violating_payload(self):
        with pytest.raises(ValidationError):
            VectorizeEventPayload.load({"purpose": "clave inventada"})

    def test_registry_validate_delegates_to_loader(self):
        """validate() del registro es una delegación fina sobre load() del contrato."""
        assert task_contract_registry.validate(
            TaskType.VECTORIZE_EVENT, {"content": "x"}
        ) == VectorizeEventPayload.load({"content": "x"})


class TestContractUri:
    """contract_uri(): única fuente del patrón de URI (placeholder hasta #42)."""

    def test_uri_accepts_enum_and_string(self):
        assert contract_uri(TaskType.VECTORIZE_EVENT) == "coreai://contracts/tasks/vectorize_event"
        assert contract_uri("consolidate_memory") == "coreai://contracts/tasks/consolidate_memory"

    def test_uri_matches_template(self):
        assert contract_uri(TaskType.CONSOLIDATE_MEMORY) == CONTRACT_URI_TEMPLATE.format(
            task_type="consolidate_memory"
        )

