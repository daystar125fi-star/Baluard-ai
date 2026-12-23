# Baluard AI · 0.2.0

Servicio independiente de inferencia visual de eventos de cámaras. Ejecuta
Gemma 3 mediante Ollama local y CPU, sin GPU ni API de IA externa.

**AI consume y produce eventos AMQP. No conoce Telegram, el estado de la alarma,
las políticas de Core ni los actuadores. No cambia ni bloquea el flujo original.**

## Flujo y compatibilidad

- Consume exclusivamente `security.reolink.detection` del exchange topic existente
  `baluard.events`, en su propia cola `baluard.ai.reolink.v1`.
- El contrato v1 lleva dos identificadores: el de entrega y el del evento de
  origen (en `payload.event_id`). Se deduplica por el de origen, o por el de
  entrega si aquel no existe. Solo interpreta transiciones activas de tipos
  y dispositivos configurados.
- RabbitMQ **no incluye el JPEG ni una ruta**. La identidad de la imagen se deriva
  de la cámara, la cadena temporal original, el tipo y el origen de la detección.
  El listener puede publicar antes de terminar de guardar la foto; se espera hasta
  20 segundos por la captura **de ese mismo evento**. Jamás se obtiene otro fotograma
  ni se llama a las cámaras. Si falta, está corrupta o es demasiado antigua se omite.
- El paso de visión produce JSON validado: objeto visible (sí/no/no concluyente),
  descripción y limitaciones. Se reduce el JPEG a un máximo de 1280 px de lado,
  se elimina metadatos y se conserva la referencia al evento original.
- Publica un evento propio v1 en `security.ai.camera.interpretation`, con su
  propio UUIDv4, referencia al evento de origen, imagen interpretada como texto,
  fecha, modelo y prioridad semántica `high`. Sin imagen en MQ, sin instrucciones
  para sirenas o alarmas. No es prioridad AMQP ni una decisión de peligro.
- Storage recibe la interpretación por el binding normal `security.#`. El
  consumidor opcional de Core recibe una copia en su propia cola, valida y
  evalúa la política `ai` de Core y, si corresponde, solicita notificación al relay
  existente. AI no tiene credenciales ni código de Telegram.
- Cola clásica durable, un consumidor activo, prefetch 1, TTL 5 min, máximo
  100 mensajes y 2 MiB de pendientes, descartando los más antiguos al saturarse.
  Es analítica *best effort*: no reutiliza colas operativas ni el dead-letter
  operativo, y no genera NACK al publicador original por esta cola. Una avería global
  del broker sigue siendo una dependencia compartida.
- SQLite privada conserva resultados y estados durante siete días (purgados al
  registrar otros trabajos). El UUID y la interpretación quedan persistidos
  antes de publicar; se confirma la publicación obligatoriamente antes de ACK
  al evento original. Si la confirmación se pierde, se reintenta con el mismo ID
  y sin repetir inferencia al reentregarse la entrada. Reintento acotado por la
  caducidad; los eventos viejos no se publican. Storage y Core deduplican por ID.
  Un fallo de inferencia admite un único reintento acotado.

## Dos controles independientes

En AI, `ai.yaml`:

```yaml
publishing:
  enabled: true
```

Con `false` se ejecuta inferencia local (`dry_run`) y no se publica el resultado.
Los resultados anteriores de este modo no se publican retroactivamente.

En Core, la configuración privada existente `services.yaml` tiene una sección
opcional `ai` (nivel raíz). Con `ai.enabled: false`, Core no acepta interpretaciones
como entrada para decisiones, aunque Storage conserve los eventos brutos. Con
`true` y `ai.telegram.enabled: false`, Core acepta sin notificar. Con ambos
`true`, aplica también la configuración normal de Telegram y el inventario.
El diseño y la puesta en marcha de la entrada Core están en el repositorio Admin.

## Ejemplo ficticio de contrato publicado

```json
{
  "schema_version": 1,
  "event_id": "8016ab29-d083-42c6-8ca0-19ea54136ec0",
  "routing_key": "security.ai.camera.interpretation",
  "published_at": "2026-01-02T21:30:12+00:00",
  "payload": {
    "event_type": "camera_interpretation",
    "source": "baluard-ai",
    "camera": "CAM-EXAMPLE",
    "kind": "person",
    "priority": "high",
    "observed_at": "2026-01-02T21:30:00+00:00",
    "analyzed_at": "2026-01-02T21:30:12+00:00",
    "parent_event_id": "example-detection",
    "parent_delivery_id": "example-delivery",
    "model": "gemma3:4b",
    "inference_ms": 12000,
    "analysis": {
      "subject_visible": "uncertain",
      "description": "Silueta poc clara.",
      "limitations": "Imatge fosca."
    }
  }
}
```

## Arranque independiente en el host Docker actual

Requisitos: Docker Engine y Compose que admitan `volume.subpath`, red interna de
RabbitMQ accesible y volumen de estado con el subdirectorio de capturas ya creado.
La primera descarga del modelo necesita Internet; la inferencia posterior no.

Arrancar primero el consumidor opcional de Core según la documentación de Admin,
para que se materialice su cola antes de publicar nuevas interpretaciones.
El flujo normal de Storage puede persistir resultados aunque Core no esté activo,
pero los avisos no se reconstruyen si la cola de Core aún no existía.

Desde este repositorio:

```bash
cp .env.example .env
chmod 600 .env
# Editar .env LOCALMENTE, nunca subir secretos al repositorio.
# RABBITMQ_USER / RABBITMQ_PASSWORD: credenciales del broker.
# Opcional: ajustar red/volumen si el despliegue no usa los nombres por defecto.
docker network inspect baluard-pro_data --format '{{.Name}}'
docker volume inspect baluard-pro-state --format '{{.Name}}'
docker compose config --quiet
docker compose up -d ollama
docker compose exec ollama ollama pull gemma3:4b
docker compose exec ollama ollama list
docker compose up -d --build baluard-ai
docker compose ps
docker compose logs -f --tail=100 baluard-ai
```

La imagen Ollama usa un tag configurable; fijar un tag/digest compatible antes de
un despliegue permanente. No se expone el puerto de Ollama ni el de métricas al host.
El límite de Ollama es 6 CPU y 8 GiB; el consumidor tiene 1 CPU y 512 MiB;
una sola inferencia en paralelo. Se puede reducir `threads` en `ai.yaml` y ajustar
`cpus` si hay impacto en Core. El tiempo real depende del hardware; es necesario
medirlo. Si se amplía el timeout, revisar también `stop_grace_period`.

**Capturas:** AI monta solo el subdirectorio `event-snapshots` del volumen existente
en modo lectura, no todo el volumen. Tiene que existir antes del arranque; esperar
a una detección con foto almacenada si aún no existe. No modificar permisos del
volumen ni recrearlo. Las imágenes del listener se escriben con permisos privados;
por compatibilidad el contenedor lector usa el UID del listener (root por defecto,
sin capacidades Linux, filesystem de contenedor solo lectura). Si el host usa otro
UID, ajustar localmente `SNAPSHOT_UID_GID` y permisos del volumen AI nuevo. El journal
tiene un volumen exclusivo. No se monta el fichero de credenciales de Core ni se
usa PostgreSQL. Recomendable un usuario de RabbitMQ específico para AI con acceso
a declarar/leer su cola y publicar solo en el routing key de salida mediante
permisos de topic, sin permisos de consumo sobre colas de otros servicios. No
publicar broker ni credenciales fuera de la LAN.

**Importante:** solo llegan al exchange los eventos que la política existente ya
registra. Debe estar activado también su almacenamiento de capturas, no basta
con que se envíe una foto por Telegram. Si no se genera o guarda la detección,
AI no puede interpretarla. No modifica la configuración existente.

## Validación y operación

En el primer arranque, se recomienda mantener activada la publicación pero
deshabilitar las notificaciones de AI en Core. Verificar `outcome=published` en
AI y `outcome=accepted` en el consumidor Core. Habilitar sus notificaciones
solo al validar la calidad y latencia. AI no identifica personas ni infiere
intenciones y no es un sistema de validación de alarmas.

Ver los últimos resultados en el journal privado local, solo para el administrador:

```bash
docker compose exec -T baluard-ai python -c "import sqlite3; c=sqlite3.connect('/data-ai/jobs.sqlite'); print(*c.execute('SELECT event_id,state,output_event FROM jobs ORDER BY updated DESC LIMIT 5').fetchall(),sep=chr(10))"
docker compose ps
docker compose logs --tail=100 baluard-ai
docker stats --no-stream baluard-pro-ai baluard-pro-ollama
# Métricas locales (sin modificar Prometheus):
docker compose exec baluard-ai python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:9105/metrics').read().decode())"
# Suspender exclusivamente el servicio AI y Ollama:
docker compose stop baluard-ai ollama
```

Para cambiar `publishing.enabled`, editar `ai.yaml` y reiniciar solo AI.
No ejecutar `docker compose down -v` sobre el proyecto principal. Las colas
existentes no se tocan, y la cola AI conserva pendientes durante su TTL.
`/healthz` refleja la conexión del consumidor a AMQP, no una prueba continua
del modelo o de la publicación. Métricas: conexión, ocupación y resultados por estado.
Prometheus/Grafana podrán integrarse posteriormente sin afectar esta versión.

## Pruebas y evolución

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

Las pruebas usan mensajes y JPEG sintéticos; no contactan con producción ni
envían eventos reales. Se valida el contrato, la ruta de captura, el tiempo de
espera, filtrado, deduplicación, resultados, errores y recuperación del journal.
Que las pruebas pasen no confirma el tiempo de inferencia ni la integración real
del host.
Fase futura: correlación multi-dispositivo, integración web y observabilidad central.
