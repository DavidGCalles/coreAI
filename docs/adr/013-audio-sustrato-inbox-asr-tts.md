# ADR-013: Audio al sustrato con ingesta única por inbox, ASR/TTS locales, API HTTP y tools MCP

## Estado

Proposed (25 dic 2026). Documento versionado en la rama del issue para revisión. El paso a Accepted y el desglose de la implementación quedan pendientes.

**Posición en el árbol:** ADR independiente. Reutiliza como base implementada [ADR-010 #93](https://github.com/DavidGCalles/coreAI/issues/93) y [ADR-010-A #110](https://github.com/DavidGCalles/coreAI/issues/110), sin modificarlos. La ingesta de audio usa una única referencia, con ejecución síncrona o asíncrona según el consumo. El texto se formula en presente normativo y los puntos no cerrados se concentran en «Decisiones pendientes».

> **Integración con ADR-010/010-A:** el diseño reutiliza el inbox desde el principio. El alcance cubre la transferencia de inferencia ASR/TTS al sustrato y la transcripción por referencia, con persistencia opcional en memoria de texto. No incluye embeddings de audio.
>
> **Regla de consumo:** ASR/TTS se exponen mediante tools MCP para el camino del LLM y mediante API HTTP para edges deterministas o flujos web. HTTP y MCP son adaptadores del mismo flujo; una vía no sustituye a la otra ni define una ingesta diferente.
>
> **Transporte de audio:** el audio no viaja embebido en MCP ni se divide en flujos separados según la inmediatez. Existe una única ingesta por `audio_id`. La ejecución síncrona devuelve el texto sin escribir memoria; la asíncrona despacha una tarea y persiste la transcripción. El audio se deposita en el volumen compartido y los handlers lo transportan por HTTP binario interno hasta los servicios de inferencia. No hay fallback a APIs externas, providers remotos ni rutas alternativas.

## Índice

1. Contexto y planteamiento del problema
2. Factores de decisión
3. Opciones consideradas
4. Resultado de la decisión
5. Integración con ADR-010/010-A e inbox
6. Consecuencias
7. Fuera de alcance
8. Referencias
9. Decisiones pendientes

## Contexto y planteamiento del problema

En `main` @ `267dd7ad8ef222e7a4500394e2f9fc0eff0e8909`, coreAI dispone de LiteLLM, Infinity, PostgreSQL, Qdrant, core-mcp y worker-node, pero no tiene servicios ASR ni TTS. La superficie MCP actual es de 7 tools. [ADR-010 #93](https://github.com/DavidGCalles/coreAI/issues/93) y [ADR-010-A #110](https://github.com/DavidGCalles/coreAI/issues/110) están cerrados como Done: el volumen `data/` está montado en core-mcp y worker-node, y documentos e imágenes ya entran por `data/inbox/` mediante una referencia, no mediante bytes en el payload.

El [router actual de core-mcp](https://github.com/DavidGCalles/coreAI/blob/267dd7ad8ef222e7a4500394e2f9fc0eff0e8909/src/main.py) compone las familias tasks, recall y entidades, y devuelve las respuestas como `TextContent`. La [resolución de identidad](https://github.com/DavidGCalles/coreAI/blob/267dd7ad8ef222e7a4500394e2f9fc0eff0e8909/src/mcp/identity.py) ya existe. El catálogo exacto está defendido en [test_mcp_serving.py](https://github.com/DavidGCalles/coreAI/blob/267dd7ad8ef222e7a4500394e2f9fc0eff0e8909/tests/test_mcp_serving.py) y [test_recall.py](https://github.com/DavidGCalles/coreAI/blob/267dd7ad8ef222e7a4500394e2f9fc0eff0e8909/tests/test_recall.py).

La ingesta de audio reutiliza el inbox de ADR-010/010-A desde el principio. La convención de referencia es `data/inbox/<audio_id>.<ext>`: el edge deposita el WAV canónico y el consumidor transporta `audio_id`, nunca un path ni los bytes del audio.

El cierre de [ADR-010 #93](https://github.com/DavidGCalles/coreAI/issues/93) fija que, para archivos masivos, el canal por referencia es la vía correcta y que base64 o data URI en el payload de ingesta es un fallo determinista. Este ADR aplica el mismo principio a todo el transporte MCP de audio y a la estructura del flujo: no mantiene una ingesta con bytes embebidos para la atención síncrona y otra por referencia para la asíncrona.

Existen dos implementaciones reales con decisiones diferentes:

| Referencia | Entrada y normalización | Inferencia | Salida | Estado verificado |
|---|---|---|---|---|
| [ELIOS PR #18](https://github.com/DavidGCalles/elios-client/pull/18) | WAV PCM de 16 bits, mono o estéreo, por HTTP | Parakeet TDT 0.6B v3 int8, sherpa-onnx, solo CPU; Piper para TTS | Texto con duración y latencia; TTS devuelve WAV | Mergeada y validada en el edge de ELIOS |
| LifeOS heredado, `AudioDriver` en `main` | Nota de voz OGG/Opus de Telegram, convertida con FFmpeg a MP3 128k | MP3 en base64 como `input_audio` mediante LiteLLM `audio-model` | Texto prefijado como nota de voz, con metadatos de duración y formato | [LifeOS #98](https://github.com/DavidGCalles/lifeOS/issues/98) cerrada como completada |

La configuración heredada de LifeOS `litellm_config.yaml` asigna `audio-model` a `gemini/gemini-3-flash-preview`. Por tanto, esa segunda referencia no es un ASR local: depende de un modelo multimodal externo y del transporte base64. [LifeOS v3-FR-08 #158](https://github.com/DavidGCalles/lifeOS/issues/158) sigue abierto y describe la integración futura de voz de Telegram, no una implementación v3 ya disponible.

El fallback externo procedente del legacy de LifeOS queda eliminado. Solo se conserva como referencia histórica; no se traslada a coreAI ni se mantiene como alternativa, configuración o contingencia.

El bucle interactivo de ELIOS vive en el capturador edge, no en los servicios de inferencia, como muestran [ELIOS PR #18](https://github.com/DavidGCalles/elios-client/pull/18) y [ELIOS PR #20](https://github.com/DavidGCalles/elios-client/pull/20).

La inferencia ASR/TTS se traslada al sustrato mediante este ADR. TTS también se traslada. El LLM entrega texto que se audita y se mide; TTS es una salida sobre ese mismo texto. La memoria de audio será de transcripciones, no de embeddings de audio.

**Problema:** cada edge está resolviendo la voz con formatos, transportes, proveedores y métricas propios. coreAI no ofrece todavía una capacidad local reutilizable de ASR/TTS. Separar una atención síncrona por bytes de una ingesta asíncrona por referencia crearía dos contratos, dos validaciones y dos trazabilidades para la misma capacidad.

**Pregunta:** ¿cómo traslada coreAI el cómputo sin estado de ASR y TTS al sustrato, mantiene una única ingesta por inbox y ofrece HTTP y MCP como adaptadores del mismo flujo, con modos de ejecución síncrono y asíncrono, sin transferir captura, reproducción ni bucle interactivo?

## Factores de decisión

Los criterios de decisión son los siguientes.

- **Sustrato obligatorio:** el cliente pide ASR/TTS al sustrato y su edge consume esa capacidad. La inferencia de voz no se resuelve en una API externa.
- **Sin fallback:** no existirá provider remoto, ruta alternativa ni degradación a otra API. Si el servicio local no está disponible, se devuelve un error.
- **Doble superficie de consumo:** ASR y TTS deben ofrecerse como tools MCP para el camino del LLM y mediante API HTTP para edges deterministas o flujos web.
- **Una única ingesta:** todo audio de entrada se deposita en `data/inbox/` y se referencia mediante `audio_id`. No existe una ingesta binaria alternativa para edges.
- **Modos, no flujos separados:** la ejecución síncrona y la asíncrona comparten referencia, validación, handler de transcripción y servicio ASR. Cambian el dispatch y la persistencia, no el contrato de ingesta.
- **HTTP y MCP como adaptadores:** ambas superficies invocan los mismos handlers. No implementan caminos de inferencia independientes.
- **MCP sin bytes de audio:** las tools MCP transportan `audio_id`, texto y metadatos. No aceptan ni devuelven WAV, base64, data URI ni paths arbitrarios.
- **HTTP de control por referencia:** la API para edges transporta identificadores, texto y metadatos. El HTTP binario queda reservado a la comunicación interna con ASR/TTS.
- **Integración con ADR-010/010-A:** el modo asíncrono reutiliza el inbox, el dispatch de tareas existente y el writer de texto.
- **Sustrato, no cerebro:** captura, orquestación interactiva y reproducción permanecen en el edge.
- **Inferencia sin estado:** los servicios ASR/TTS transforman bytes o texto y no escriben en la capa de memoria. La persistencia de la transcripción pertenece al modo asíncrono.
- **Texto canónico:** el LLM produce texto auditable y medible; TTS no lo reinterpreta ni lo reescribe.
- **Generalización sobre implementaciones reales:** se comparan ELIOS y LifeOS heredado antes de fijar el contrato común.
- **Reutilización acotada:** se parten de Parakeet, sherpa-onnx y Piper ya probados, sin cambiar de modelo en la misma familia.
- **Despliegue autónomo:** la provisión de modelos es idempotente y verificable; la ejecución posterior no necesita red.
- **Superficie acotada:** se añaden solo las tools básicas de transcripción y síntesis. No se añaden tools de captura, reproducción, memoria ni administración de modelos.
- **Exposición mínima y explícita:** la API HTTP de control y el acceso a referencias deben ser accesibles para consumidores autorizados; la red, los puertos y la autenticación se deciden por despliegue.
- **Privacidad operativa:** no registrar audio, transcripciones ni texto completo en logs por defecto.
- **CPU por defecto:** no introducir contención de VRAM en la primera versión.

## Opciones consideradas

### Opción A: ingesta única por referencia con adaptadores HTTP/MCP

Servicios propios en compose, con contratos canónicos y modelos montados en solo lectura. El edge deposita el WAV en inbox. La API HTTP de control y las tools MCP reciben `audio_id` o texto y delegan en los mismos handlers. El modo síncrono devuelve el resultado directamente; el asíncrono despacha una tarea que reutiliza el mismo handler de transcripción y persiste el texto. La síntesis sigue un único flujo que devuelve una referencia a outbox.

- **A favor:** reutiliza la implementación probada de ELIOS; aísla dependencias pesadas; permite ejecución solo en CPU; evita bytes de audio en las superficies de consumo; mantiene una sola validación y trazabilidad; hereda inbox y writer de ADR-010/010-A; deja una base reutilizable por `include:`.
- **En contra:** añade dos servicios, sus modelos, dos tools, handlers compartidos y una referencia de salida para TTS; exige compartir código entre core-mcp y worker; hay que decidir identidad, idempotencia, retención y acceso remoto a las referencias.

### Opción B: exponer ASR y TTS mediante LiteLLM

Registrar los modelos de voz como providers del gateway y consumirlos como otras capacidades de inferencia.

- **A favor:** punto de entrada, métricas y configuración más centralizados.
- **En contra:** el soporte exacto de las modalidades necesarias está sin verificar. Convertirlo en dependencia bloquearía la entrega.
- Se descartan las variantes con provider externo o fallback. La implementación derivada de este ADR no añadirá enrutado de ASR/TTS por LiteLLM.

### Opción C: cargar los modelos ASR y TTS dentro de core-mcp o worker-node

Cargar los modelos en los procesos existentes, en lugar de mantener servicios de inferencia separados.

- **A favor:** menos contenedores.
- **En contra:** mezcla inferencia con frontera y cola; aumenta memoria y tiempo de arranque; contamina las dependencias del core; complica salud y escalado. Rechazada.

### Opción D: mantener ASR y TTS como sidecars de cada edge

Conservar el modelo actual de ELIOS y replicarlo en LifeOS.

- **A favor:** cero cambios en coreAI.
- **En contra:** cada cliente vuelve a resolver modelos, contratos, versiones, métricas y licencias. También se rechaza porque el cliente debe pedir ASR/TTS al sustrato.

### Opción E: aceptar y normalizar todos los formatos dentro del sustrato

ASR recibe OGG, MP3 y WAV, y el core ejecuta FFmpeg antes de transcribir.

- **A favor:** reduce código de normalización en los edges.
- **En contra:** amplía la superficie de validación y las dependencias de códecs antes de tener un contrato común probado. Se difiere; la v1 fija WAV canónico en la frontera de ingesta.

### Opción F: ofrecer ASR y TTS solo mediante HTTP

Mantener los servicios locales y su API HTTP, pero sin tools MCP.

- **A favor:** no cambia el catálogo MCP actual.
- **Rechazada como opción única:** el camino del LLM debe disponer de tools MCP. HTTP y MCP deben coexistir como adaptadores.

### Opción G: ofrecer ASR y TTS solo mediante tools MCP

Exponer únicamente la familia `voice` de core-mcp y ocultar la API HTTP a los demás consumidores.

- **A favor:** una sola frontera de interacción para los clientes.
- **Rechazada:** elimina la API HTTP necesaria para edges deterministas y flujos web.

### Opción H: separar la atención síncrona de la asíncrona en contratos distintos

Mantener una ingesta para obtener una respuesta inmediata y otra por inbox para persistencia posterior.

- **A favor:** parece simplificar cada caso de uso por separado.
- **Rechazada:** duplica contratos, validación y trazabilidad. La inmediatez es un modo de ejecución sobre la misma ingesta, no otra ingesta.

### Opción I: mantener audio base64 en la interacción síncrona MCP

Aceptar WAV codificado en base64 como entrada de ASR y devolver el WAV de TTS también en base64.

- **A favor:** parece simplificar una llamada MCP autocontenida.
- **Rechazada:** reintroduce las limitaciones de transporte que ADR-010 quiere eliminar y crea una excepción para la atención síncrona. La salida de TTS reproduce el mismo problema en sentido inverso.

### Opción J: mantener HTTP binario directo como atajo para edges

Permitir que un edge llame directamente a los endpoints binarios de ASR/TTS mientras MCP utiliza referencias.

- **A favor:** evita el depósito previo en inbox para una interacción inmediata.
- **Rechazada:** conserva una segunda vía de ingesta y hace que HTTP y MCP dejen de ser adaptadores del mismo flujo. Los endpoints binarios quedarán internos.

## Resultado de la decisión

La propuesta reutiliza ADR-010/010-A desde el principio, los bytes de audio quedan excluidos de las superficies de consumo y la atención síncrona y asíncrona comparten el mismo flujo. El resultado de este borrador es la opción A:

- **Ingesta única:** el edge normaliza el audio y deposita el WAV en `data/inbox/<audio_id>.wav`.
- **Modo síncrono:** HTTP o MCP reciben `audio_id`, invocan el handler común de transcripción y devuelven texto y metadatos sin crear una tarea ni escribir memoria.
- **Modo asíncrono:** HTTP o el dispatch de tareas existente reciben `audio_id`, crean `TRANSCRIBE_AUDIO_EVENT` y el worker reutiliza el mismo handler antes de persistir la transcripción.
- **Síntesis única:** HTTP y MCP reciben texto, invocan el mismo handler de síntesis y devuelven `audio_id`. El WAV se escribe en `data/outbox/<audio_id>.wav` y el edge lo recupera para reproducirlo.

La implementación comprende dos servicios locales de inferencia, una capa compartida de voz, una API HTTP de control, dos tools MCP nuevas y el dispatch asíncrono existente. WAV PCM será el contrato canónico de audio y texto UTF-8 el contrato canónico de entrada de TTS.

### Superficies y handlers compartidos

| Operación | Superficie MCP | Superficie HTTP de control | Ejecución compartida | Persistencia |
|---|---|---|---|---|
| Transcripción síncrona | `coreai_transcribe_audio` | `POST /voice/transcribe` | Handler común por `audio_id` | Ninguna |
| Transcripción asíncrona | Dispatch de tareas existente | `POST /voice/transcription-tasks` | `TRANSCRIBE_AUDIO_EVENT` y handler común | Transcripción en memoria |
| Síntesis de voz | `coreai_synthesize_speech` | `POST /voice/synthesize` | Handler común de síntesis | WAV en outbox, no memoria |

Los nombres de rutas y handlers quedan pendientes de confirmación. La capa compartida reside en coreAI y es utilizada por core-mcp y worker. core-mcp expone los adaptadores MCP y HTTP; no existe una segunda implementación para cada superficie.

### Plano de control y plano de datos

**HTTP de control y MCP son el plano de control.** Transportan `audio_id`, texto, identificadores de tarea y metadatos. Ningún argumento, resultado, recurso, log o error de estas superficies incluye audio, bytes, base64 o data URI.

**inbox, outbox y HTTP binario interno son el plano de datos.** El handler común lee el WAV desde inbox y lo envía al ASR por HTTP binario interno. Para síntesis, recibe el WAV binario interno de TTS, lo escribe de forma atómica en outbox y devuelve la referencia. Los endpoints binarios de ASR/TTS no se publican como vía alternativa para edges.

El depósito en inbox no crea por sí mismo una tarea ni escribe memoria. Es la invocación del modo asíncrono la que crea `TRANSCRIBE_AUDIO_EVENT`. La ejecución síncrona lee la misma referencia y devuelve el resultado sin persistir la transcripción.

La escritura de un WAV en outbox no es una escritura de memoria. Los servicios ASR/TTS siguen sin persistir contenido; el handler compartido de síntesis crea la referencia de salida. La retención de inbox y outbox queda pendiente de decisión.

No se implementa ni se deja configurada ninguna ruta a APIs externas. Si el servicio local falla, el consumidor recibe el error por la superficie utilizada. El LLM seguirá entregando texto mediante el camino actual; TTS no toma decisiones, no consulta memoria y no reescribe el texto.

### Transcripción: una ingesta, dos modos

```mermaid
flowchart LR
  subgraph EDGE["Consumidores"]
    CAP["Captura y normalización"]
    WEB["Edge o flujo web"]
    LLM["LLM"]
  end
  subgraph CORE["coreAI"]
    INBOX["data/inbox"]
    API["API HTTP de control"]
    MCP["Tools MCP"]
    SYNC["Modo síncrono"]
    TASK["Dispatch asíncrono"]
    WORKER["Worker"]
    HANDLER["Handler común de transcripción"]
    ASR["ASR local"]
    MEM["Memoria de transcripciones"]
  end
  CAP -->|"Deposita WAV"| INBOX
  WEB -->|"HTTP: audio_id"| API
  LLM -->|"MCP: audio_id"| MCP
  API --> SYNC
  MCP --> SYNC
  API -->|"HTTP: audio_id"| TASK
  MCP -->|"Dispatch: audio_id"| TASK
  SYNC --> HANDLER
  TASK --> WORKER
  WORKER --> HANDLER
  HANDLER -->|"Lee WAV"| INBOX
  HANDLER -->|"HTTP binario interno"| ASR
  ASR -->|"Texto"| HANDLER
  HANDLER -->|"Texto"| SYNC
  HANDLER -->|"Texto"| WORKER
  SYNC -->|"Texto"| API
  SYNC -->|"Texto"| MCP
  API -->|"Texto"| WEB
  MCP -->|"Texto"| LLM
  WORKER -->|"Texto y metadatos"| MEM
```

La validación de la referencia y la invocación de ASR son las mismas en ambos modos. En el modo asíncrono, el worker añade dispatch, reintentos según la clasificación de fallo y escritura en memoria.

### Síntesis: una salida por referencia

```mermaid
flowchart LR
  subgraph EDGE["Consumidores"]
    WEB["Edge o flujo web"]
    LLM["LLM"]
    PLAY["Reproducción"]
  end
  subgraph CORE["coreAI"]
    API["API HTTP de control"]
    MCP["Tools MCP"]
    SYNTH["Handler común de síntesis"]
    TTS["TTS local"]
    OUTBOX["data/outbox"]
  end
  WEB -->|"HTTP: texto"| API
  LLM -->|"MCP: texto"| MCP
  API --> SYNTH
  MCP --> SYNTH
  SYNTH -->|"HTTP texto interno"| TTS
  TTS -->|"WAV binario interno"| SYNTH
  SYNTH -->|"Escribe WAV"| OUTBOX
  SYNTH -->|"audio_id"| API
  SYNTH -->|"audio_id"| MCP
  API -->|"audio_id"| WEB
  MCP -->|"audio_id"| LLM
  OUTBOX -->|"WAV por referencia"| PLAY
```

### Límites de responsabilidad

| Capa | Responsabilidad |
|---|---|
| Edge determinista o flujo web | Capturar y convertir el formato de origen a WAV canónico; depositar el WAV en inbox para toda transcripción; invocar HTTP de control con `audio_id` o texto; recuperar el WAV de outbox; orquestar el bucle y reproducir |
| LLM / cliente MCP | Invocar las tools con `audio_id` o texto; nunca enviar ni recibir bytes de audio; usar el dispatch existente para el modo asíncrono |
| API HTTP de control | Validar autenticación, identidad y contratos; resolver la operación solicitada; invocar los mismos handlers que MCP; devolver texto, `task_id`, `audio_id` y metadatos |
| core-mcp | Exponer los adaptadores MCP; reutilizar la resolución de identidad; invocar la capa compartida de voz; propagar errores sin fallback |
| Capa compartida de voz | Validar referencias; leer inbox; invocar ASR/TTS por HTTP binario interno; ejecutar el modo síncrono; escribir outbox para síntesis; ser reutilizada por worker en el modo asíncrono |
| coreAI ASR | Exponer endpoints binarios internos; recibir WAV; validar y transcribir; devolver texto y métricas; no escribir memoria, inbox ni outbox |
| coreAI LiteLLM | Mantener el camino LLM actual y su texto auditable |
| coreAI TTS | Exponer endpoints internos; recibir texto y devolver WAV binario; emitir métricas; no escribir memoria, inbox ni outbox |
| Worker | Recibir `TRANSCRIBE_AUDIO_EVENT`; reutilizar el handler común; aplicar la política de reintento; usar el writer de texto existente para persistir la transcripción y sus metadatos |
| Memoria | El modo síncrono no escribe. El asíncrono persiste transcripciones de texto y su trazabilidad al audio original; no crea embeddings de audio |

### Tools MCP v1

Los nombres y contratos quedan pendientes de confirmación. La frontera MCP pasa de las 7 tools actuales a 9. La transcripción asíncrona utiliza el dispatch existente y no añade otra tool.

| Tool | Entrada JSON | Salida JSON | Responsabilidad |
|---|---|---|---|
| `coreai_transcribe_audio` | `audio_id`, `ext` opcional, `entity` opcional y `request_id` opcional | `request_id`, `text`, `duration_s`, `latency_s`, `model_id` y `audio_sha256` | Invocar el handler común en modo síncrono y devolver solo texto y metadatos |
| `coreai_synthesize_speech` | `text`, `entity` opcional y `request_id` opcional | `request_id`, `audio_id`, `duration_s`, `latency_s`, `model_id`, `voice` y `audio_sha256` | Invocar el handler común de síntesis y devolver solo la referencia y metadatos |

Reglas MCP:

- `request_id` se genera si falta y se propaga como `X-Request-Id` a los handlers y servicios internos.
- Se reutiliza la resolución de identidad existente: `entity` ausente sigue el comportamiento actual y una entidad no registrada produce un fallo determinista.
- Los contratos Pydantic usan `extra="forbid"`. Los identificadores tienen un charset restringido y no admiten separadores de path.
- La resolución de `ext` opcional exige un único archivo coincidente en inbox. La ausencia o ambigüedad produce un fallo determinista.
- La transcripción síncrona y la asíncrona aplican el mismo oráculo de existencia, extensión, tamaño y decodificación WAV completa. Un archivo inválido no llega a invocar ASR.
- Se rechazan de forma determinista los campos de audio embebido, incluidos `audio_wav_b64`, `audio_b64`, `data_uri`, bytes y paths arbitrarios. No existe una variante base64 para solicitudes pequeñas.
- Se mantiene `TextContent` con JSON serializado. Ese JSON contiene texto, identificadores y metadatos, nunca audio.
- `coreai_transcribe_audio` no crea una tarea ni escribe memoria. `coreai_synthesize_speech` tampoco escribe memoria; el handler compartido crea la referencia WAV en outbox.
- El handler de síntesis genera `audio_id` y crea el archivo sin sobrescribir una referencia existente. La política de reintento y colisión debe fijarse antes de cerrar la capa compartida de síntesis. La retención se decide aparte.
- Los errores devuelven `isError=true` y un payload explícito con `error.code`. `503` y `504` significan capacidad local no disponible o timeout; nunca activan otro provider.
- No se registran `arguments`, audio, texto ni respuestas completas. Solo `request_id`, tool, entidad, `audio_id`, hashes, estado y latencia.
- `tools/list` debe exponer exactamente las 9 tools en HTTP y STDIO, y las dos guardas actuales deben actualizarse de 7 a 9.

### Contrato común de la API HTTP de control

- La API HTTP de control es una superficie para edges deterministas y flujos web autorizados. Acepta las mismas operaciones por referencia que MCP y delega en los mismos handlers.
- `POST /voice/transcribe` recibe `audio_id`, `ext`, `entity` y `request_id` opcionales según el schema acordado, y devuelve texto y metadatos en modo síncrono.
- `POST /voice/transcription-tasks` recibe la misma referencia y metadatos de ingesta, crea `TRANSCRIBE_AUDIO_EVENT` y devuelve `task_id`.
- `POST /voice/synthesize` recibe texto y metadatos opcionales, ejecuta el handler común y devuelve `audio_id` con metadatos. No devuelve el WAV embebido.
- Los schemas usan `extra="forbid"` y rechazan bytes, base64, data URI y paths arbitrarios. No existe un endpoint binario público alternativo.
- `request_id` correlaciona logs y métricas y se propaga como `X-Request-Id`.
- Los errores se devuelven en JSON explícito: `400` para entrada inválida, `413` para límites superados, `503` para modelo no disponible y `504` para timeout.
- `503` o `504` se propagan como fallo local; nunca activan una API externa ni otro provider.
- Los endpoints de control no escriben memoria en modo síncrono. El modo asíncrono persiste mediante worker; la síntesis escribe outbox mediante el handler compartido.

### Contrato interno ASR v1

| Endpoint | Entrada | Salida |
|---|---|---|
| `GET /health` | Sin cuerpo | Estado `ready` solo cuando el modelo está cargado; `503` si faltan pesos o falla la carga |
| `POST /transcribe` | Cuerpo binario `audio/wav`, PCM de 16 bits, mono o estéreo | JSON con `text`, `duration_s`, `latency_s`, `model_id` y `audio_sha256` |

Reglas ASR:

- `POST /transcribe` es interno y solo lo invoca la capa compartida de voz. No es una API alternativa de ingesta para edges.
- El servicio remuestrea a 16 kHz y mezcla estéreo a mono, reproduciendo el comportamiento probado en ELIOS.
- Las frecuencias aceptadas y el remuestreador se fijan durante la implementación, con pruebas; una frecuencia no soportada devuelve `400`.
- La v1 devuelve texto plano, sin marcas temporales, diarización ni identificación de hablantes.
- WAV vacío, códec no soportado, anchura distinta de 16 bits o canales no soportados son fallos deterministas `400`.
- El tamaño máximo y la duración máxima se validan antes de invocar el modelo.
- La transcripción no se registra en logs por defecto; sí se registran hash, duración, latencia, modelo y estado.

### Contrato interno TTS v1

| Endpoint | Entrada | Salida |
|---|---|---|
| `GET /health` | Sin cuerpo | Estado `ready` solo cuando la voz está cargada; `503` si faltan pesos o falla la carga |
| `GET /info` | Sin cuerpo | JSON con `model_id`, `voice`, `sample_rate` y estado de la voz |
| `POST /synthesize` | JSON `{"text": "..."}` en UTF-8 | Cuerpo binario `audio/wav` |

Reglas TTS:

- `POST /synthesize` es interno y solo lo invoca el handler compartido de síntesis. HTTP de control y MCP devuelven una referencia, no el cuerpo binario.
- La voz se fija por despliegue mediante `TTS_VOICE`; la v1 no acepta selección arbitraria de voces por solicitud.
- Texto vacío o superior al máximo configurado es un fallo determinista.
- TTS no modifica el texto recibido ni invoca al LLM.
- El handler compartido escribe el WAV en outbox. Los logs guardan `request_id`, hashes del texto y del WAV, voz, modelo, latencia y estado.
- La recuperación de la referencia y la reproducción pertenecen al edge.

## Integración con ADR-010/010-A e inbox

El inbox forma parte del contrato desde la primera versión y constituye la única ingesta de audio, compartida por los modos síncrono y asíncrono.

La base ADR-010/010-A está implementada y cerrada; la propuesta de audio de este ADR sigue siendo Proposed, no una capacidad de audio ya mergeada.

### Contrato común de referencia y modo asíncrono

| Elemento | Diseño |
|---|---|
| Referencia | `data/inbox/<audio_id>.<ext>`; el cliente nunca envía un path y la resolución de `ext` por glob único sigue ADR-010/010-A |
| Modo síncrono | HTTP o MCP invocan el handler común con `audio_id`; devuelven texto y metadatos sin crear tarea ni escribir memoria |
| TaskType asíncrono | `TRANSCRIBE_AUDIO_EVENT`, registrado mediante ADR-006; utiliza el dispatch existente y no añade una tool MCP |
| Payload asíncrono | `audio_id` obligatorio con charset restringido, `ext` opcional y metadatos de proyecto, dominio y visibilidad; `extra="forbid"` |
| Validación común | Existencia, extensión `.wav`, tamaño máximo y decodificación WAV completa, con el mismo oráculo en frontera, handler síncrono y worker |
| Handler común | Lee el archivo, calcula SHA-256 e invoca ASR por HTTP binario interno |
| Persistencia asíncrona | El worker reutiliza el writer de texto existente; la transcripción enlaza `audio_id`, hash, modelo, duración, latencia, `task_id` y metadatos acordados |
| Recall | La transcripción se recupera como texto mediante el recall existente; no se crea un embedding de audio ni una tool de búsqueda nueva |
| Fallo local | Si ASR no está disponible, la operación síncrona devuelve error y la tarea asíncrona falla según su clasificación; nunca se activa un provider externo |

La identidad del punto y la idempotencia del modo asíncrono requieren una decisión expresa. La convergencia por hash de documentos o la multiplicidad por tarea de imagen no se heredan automáticamente. Ese comportamiento y los metadatos mínimos deben fijarse antes del handler asíncrono.

El depósito físico sigue siendo responsabilidad del edge. Un flujo remoto que no comparta el volumen necesitará mecanismos autorizados de subida y recuperación de referencias. No se inventa una API pública de upload o download dentro de este ADR.

### Compose y despliegue

Estructura inicial:

- `voice/asr/` y `voice/tts/`, cada uno con Dockerfile y requirements propios. Esto evita instalar sherpa-onnx o Piper en core-mcp/worker.
- `src/voice/` contendrá la capa compartida de validación, transcripción y síntesis, reutilizada por core-mcp y worker.
- Imágenes explícitas `coreai/asr:local` y `coreai/tts:local`, para que las compilaciones funcionen mediante `include:`.
- Contenedores `coreai_asr` y `coreai_tts`, con `restart: unless-stopped` y `logging: *loki-logging`.
- core-mcp, worker y Prometheus acceden a los servicios de voz por `coreai_backend`. ASR/TTS no se publican directamente a edges.
- core-mcp expone los adaptadores MCP y la API HTTP de control. El compose base no publica puertos; cualquier acceso remoto exigirá decisión expresa de exposición y autenticación.
- Volúmenes específicos en solo lectura: `./data/models/voice/asr` y `./data/models/voice/tts`. ASR/TTS no montan inbox ni outbox.
- core-mcp y worker-node montan `./data:/data` por ADR-010. La capa compartida lee inbox y escribe outbox; worker reutiliza esa capa en modo asíncrono.
- `permisos-volumenes` garantiza los directorios inbox/outbox y los permisos reales de lectura y escritura.
- core-mcp registra las tools sin un `depends_on` bloqueante. Si faltan modelos, los endpoints responden `503`, las tools devuelven `isError=true`, la operación asíncrona falla de forma explícita y el resto del stack sigue operativo.

Variables previstas para `.envExample`:

- `ASR_MODEL_DIR`, `ASR_THREADS`, `ASR_URL`.
- `TTS_MODEL_DIR`, `TTS_VOICE`, `TTS_URL`.
- `AUDIO_MAX_BYTES`, `AUDIO_MAX_DURATION_S`, `TTS_MAX_CHARS`.
- `TTS_MAX_AUDIO_BYTES`.

No se declaran URLs de APIs externas, API keys, credenciales ni configuraciones de fallback. La configuración de inferencia solo apunta a los servicios ASR/TTS del sustrato. `.env` permanece gitignored y no se versionan credenciales, pesos ni artefactos de modelos.

### Modelos, versiones fijadas y provisión

| Capacidad | Punto de partida verificado | Decisión |
|---|---|---|
| ASR | Parakeet TDT 0.6B v3 int8, exportación k2-fsa; `sherpa-onnx==1.13.8` | Solo CPU; modelo cargado una vez al arranque; versiones propias de FastAPI/uvicorn revisadas |
| TTS | `piper-tts[http]==1.8.0`; voz `es_ES-davefx-medium` | Solo CPU; voz fijada por despliegue; verificar licencias antes de distribuir |

La provisión se realiza mediante `scripts/prepare_voice_models.py`:

1. Descargar una sola vez desde URLs canónicas.
2. Verificar SHA-256 esperado antes de extraer o activar cada artefacto.
3. No volver a descargar lo ya válido.
4. Registrar modelo, versión, URL, hash y licencia en un documento de procedencia.
5. No necesitar red durante el arranque ni la inferencia.

El script actual de ELIOS imprime los SHA-256, pero no los verifica contra valores esperados. La implementación en coreAI debe cerrar ese hueco. Los hashes quedan pendientes de cálculo desde las fuentes canónicas y de revisión antes del merge.

### Observabilidad y medición

- Logs mediante el ancla de Loki existente, con `request_id`, `audio_id`, superficie, modo, modelo, estado y latencias.
- Métricas Prometheus para solicitudes, errores, latencia, duración de audio y caracteres sintetizados.
- Entradas `asr`, `tts` y `core-mcp` en `src/config/prometheus.yml`, más las métricas de tareas necesarias, usando solo la red backend y sin nuevos puertos del host.
- El texto canónico del LLM sigue auditado por el camino existente. TTS añade medición de síntesis, no otra historia de contenido.
- Métricas mínimas: `coreai_asr_requests_total`, `coreai_asr_latency_seconds`, `coreai_tts_requests_total`, `coreai_tts_latency_seconds` y `coreai_tts_characters_total`.
- Las métricas de control distinguen superficie HTTP/MCP y modo síncrono/asíncrono, sin convertir esas etiquetas en historias de contenido separadas.
- Métricas MCP: `coreai_mcp_voice_requests_total` y `coreai_mcp_voice_latency_seconds`, etiquetadas por tool y estado, sin audio ni texto.
- El modo asíncrono añade métricas por TaskType, estado, reintentos y latencia. Los logs conservan identificadores, hashes, modelo y estado, nunca WAV, base64 ni transcripción completa por defecto.
- La validación E2E registra texto esperado, texto obtenido, latencias y duración en su artefacto de validación, no en los logs operativos.
- La inteligibilidad se mide con WER entre el texto esperado y el obtenido. La línea base se mide durante la implementación de ASR/TTS y los umbrales se fijan antes de validar los flujos E2E.

### Definición de Done del ADR

- `docker compose config` es válido y las imágenes ASR/TTS compilan.
- Sin modelos, core-mcp sigue sirviendo el catálogo, los endpoints responden `503`, las tools devuelven `isError=true` y el modo asíncrono falla sin provider alternativo.
- Con modelos provisionados, los endpoints de salud responden `ready` y ambos modos transcriben desde inbox sin red externa.
- Existe una única ingesta por `audio_id` para los modos síncrono y asíncrono. No hay endpoint binario alternativo para edges.
- HTTP y MCP invocan los mismos handlers y aplican el mismo oráculo de validación para una misma referencia.
- La operación síncrona devuelve texto y metadatos sin crear tarea ni escribir memoria.
- La operación asíncrona transporta `audio_id`, reutiliza el handler común y persiste mediante el writer existente.
- La síntesis por HTTP y MCP invoca el mismo handler, escribe el WAV en outbox y devuelve `audio_id` y metadatos, nunca audio embebido.
- Se rechazan base64, data URI, bytes y paths arbitrarios en todas las superficies de control.
- `tools/list` expone exactamente 9 tools: las 7 actuales más 2 nuevas. El modo asíncrono no añade una tool.
- La identidad, idempotencia o multiplicidad del punto de transcripción asíncrono está decidida y probada antes de cerrar el worker.
- La política de colisión y reintento de outbox está decidida y probada antes de cerrar la capa compartida de síntesis.
- La retención de inbox/outbox está decidida y documentada antes de cerrar la familia. El borrado automático queda fuera de alcance.
- La exposición de puertos y el acceso remoto a inbox/outbox requieren una decisión expresa; no se abre acceso público por inercia.
- Se prueban HTTP y MCP en modo síncrono, el dispatch asíncrono y la síntesis por referencia sobre la misma ingesta.
- No hay código, variables, credenciales ni configuración para llamar a APIs externas como fallback. Con ASR/TTS caídos se comprueba error explícito y cero llamadas salientes de inferencia.
- Se ejecutan las comprobaciones aplicables de `repo-templates`: `ruff check`, `ruff format --check`, `mypy` si está configurado, `pytest`, validación de compose y compilación de imágenes.
- Prometheus recibe métricas de ASR/TTS, superficies de control y modo asíncrono. Los logs no contienen audio, base64, transcripciones, `arguments`, respuestas completas ni texto completo por defecto.
- El E2E síncrono debe invocar HTTP y MCP con `audio_id`, comprobar la referencia outbox de TTS y verificar que ambos adaptadores usan el mismo handler. También debe cubrir OGG/Opus normalizado en edge, ida y vuelta TTS/ASR y ausencia de bytes en superficies de control.
- El E2E asíncrono debe depositar un WAV en inbox, despachar solo `audio_id`, esperar por `task_id`, comprobar recall y verificar trazabilidad, idempotencia y ausencia de bytes en cola y logs.
- Los umbrales de calidad acordados se superan o las desviaciones quedan explícitamente aceptadas en revisión.
- README y documentación de procedencia de modelos quedan actualizados.
- El paso a Accepted requiere revisión expresa sobre el documento versionado; el merge es manual.

## Consecuencias

### Positivas

- coreAI gana una capacidad local de voz reutilizable por varios edges.
- ASR y TTS quedan aislados del bucle interactivo y de la capa de memoria.
- Existe una única ingesta y una única validación para audio, independientemente de la inmediatez o la superficie utilizada.
- HTTP y MCP son adaptadores del mismo flujo, sin implementaciones paralelas de inferencia.
- Los modos síncrono y asíncrono comparten handler y ASR; solo cambian dispatch y persistencia.
- MCP no vuelve a trasladar las limitaciones de transporte al audio.
- La integración con ADR-010/010-A queda explícita: inbox, dispatch por referencia, handler común y memoria de transcripciones forman una base coherente.
- La ingesta por referencia evita bytes en payload, cola, DLQ y logs, y conserva trazabilidad hasta el WAV original.
- Los clientes por `include:` heredan una capacidad común en lugar de replicar sidecars.

### Negativas y costes operativos

- Si el servicio local de voz no está disponible, el consumidor recibe un error; no hay continuidad mediante una API externa.
- Se añaden dos servicios, dos imágenes, artefactos de modelo, dos tools MCP, handlers compartidos y una referencia outbox para TTS.
- La capa compartida debe empaquetarse y versionarse correctamente para core-mcp y worker.
- Toda transcripción, incluso la síncrona, requiere depositar previamente el WAV en inbox o utilizar un mecanismo autorizado equivalente.
- Los edges que no compartan el volumen necesitan mecanismos autorizados de subida y recuperación; esto amplía el diseño de exposición y autenticación.
- inbox y outbox acumularán WAV mientras no exista una política de borrado.
- Hay que mantener alineados los adaptadores HTTP/MCP y la capa compartida, con pruebas de paridad para evitar deriva.
- La superficie MCP pasa de 7 a 9 tools, pero no aumenta por payloads de audio embebido.
- El script de ELIOS indica un archivo de Parakeet int8 de aproximadamente 640 MB; no es una medida de RAM. Hay que presupuestar disco, RAM y arranque en CPU mediante medición.
- La conversión de formatos de origen sigue en el edge durante la v1.
- Las licencias de Piper y de la voz quedan pendientes de verificación antes de distribuir.
- La provisión inicial de modelos sigue requiriendo una descarga con red y hashes revisados.

## Fuera de alcance

- Borrado automático de inbox/outbox, cuotas agregadas e inbox por inquilino. La decisión de retención mínima, la ingesta y la persistencia de transcripciones sí están dentro de este ADR.
- Embeddings de audio, búsqueda por similitud sonora, diarización, identificación de hablantes y marcas temporales.
- Captura de micrófonos, cámaras o Telegram; reproducción en dispositivos; palabra de activación; transmisión en continuo; duplex completo; interrupción del hablante.
- Normalización de OGG, MP3 y otros códecs dentro del sustrato en la v1.
- Selección dinámica de voces, clonación de voz, traducción y síntesis multiparlante.
- Integración de ASR/TTS en LiteLLM o enrutado de audio por gateway.
- Tools MCP adicionales más allá de transcripción y síntesis; captura, reproducción o administración de modelos por MCP; cambios de RBAC o multitenancy no requeridos por la identidad existente.
- Transporte de audio mediante HTTP de control o MCP en bytes, base64 o data URI, tanto en solicitudes como en respuestas.
- Endpoints binarios de ASR/TTS publicados como vía alternativa para edges.
- Contratos de ingesta separados para ejecución síncrona y asíncrona.
- Migración o reescritura de ELIOS y LifeOS. Solo se usan como referencias y patrones de validación.
- La implementación de ASR/TTS y los cambios resultantes en compose, contratos, tools, worker, tests y despliegue; este issue se limita a proponer y revisar la arquitectura.

## Referencias

- [repo-templates](https://github.com/DavidGCalles/repo-templates): `SOP.md`, `.github/ISSUE_TEMPLATE/adr.md` y `.github/PULL_REQUEST_TEMPLATE.md`.
- [ELIOS PR #18](https://github.com/DavidGCalles/elios-client/pull/18): ASR Parakeet y TTS Piper en sidecars con ejecución solo en CPU.
- [ELIOS PR #20](https://github.com/DavidGCalles/elios-client/pull/20): bucle de voz en el capturador edge.
- [LifeOS #98](https://github.com/DavidGCalles/lifeOS/issues/98): AudioDriver heredado de Telegram.
- [LifeOS v3-FR-08 #158](https://github.com/DavidGCalles/lifeOS/issues/158): integración futura de foto y voz, todavía abierta.
- [coreAI #131](https://github.com/DavidGCalles/coreAI/issues/131): higiene de puertos. El diseño es coherente con exposición mínima, sin convertirla en prohibición de HTTP para edges autorizados.
- [coreAI #93](https://github.com/DavidGCalles/coreAI/issues/93) y [coreAI #110](https://github.com/DavidGCalles/coreAI/issues/110): ADR-010/010-A implementados y cerrados; aportan el montaje de `data/`, el inbox por referencia, la validación en frontera y la trazabilidad.

## Decisiones pendientes

1. **Formato canónico:** definir si se exige WAV PCM en inbox para ambos modos o si la v1 admite OGG/MP3 en el sustrato. Recomendación: WAV y normalización en el edge.
2. **Exposición y referencias remotas:** definir la exposición de la API HTTP de control y el depósito o recuperación de referencias cuando el edge no comparte el volumen. Recomendación: exposición mínima y ninguna API pública de upload o download por inercia.
3. **Modelos y licencias:** revisar procedencias, hashes y licencias de Piper y de la voz antes de cerrar la familia.
4. **Criterios de calidad:** medir la línea base durante la implementación de ASR/TTS y fijar los umbrales de inteligibilidad y latencia antes de validar los flujos E2E.
5. **Persistencia diferenciada:** confirmar que el modo síncrono no escribe memoria, que el asíncrono persiste la transcripción y que la síntesis crea solamente la referencia outbox.
6. **Contratos de control:** definir los nombres de las tools, las rutas HTTP, el catálogo 7→9, los schemas por `audio_id` y la semántica de outbox. La exclusión de base64 y de ingestas separadas queda fijada.
7. **Identidad e idempotencia:** definir antes de implementar el worker asíncrono si el re-dispatch converge por hash o crea multiplicidad, junto con los metadatos mínimos. Antes de cerrar la capa compartida de síntesis deben definirse colisión y reintento de las referencias outbox.
8. **Retención:** decidir entre acumular inicialmente WAV en inbox/outbox por trazabilidad o exigir una política de borrado antes de implementar. Recomendación: documentar la acumulación en v1 y tratar el borrado automático como una decisión separada.

Si se habilita acceso remoto, se limitará a invocar la API HTTP de control, usar MCP o el mecanismo de tareas, y depositar o recuperar referencias mediante mecanismos autorizados. No se autorizarán APIs externas ni fallback.

**Siguiente paso:** revisar estos ocho puntos y resolver los que bloquean el paso a Accepted.

**Documento canónico:** `docs/adr/013-audio-sustrato-inbox-asr-tts.md`. Las revisiones se realizan sobre el archivo versionado en la rama del issue.
