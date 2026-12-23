# Baluard AI · 0.1.0

Servicio experimental independiente de interpretación visual de detecciones de cámaras.
Ejecuta Gemma mediante Ollama local y CPU, sin GPU ni API de IA externa. No genera
acciones automáticas: no cambia alarmas, luces, cámaras, notificaciones originales,
bases de datos operativas ni políticas de Core. No requiere actualizar otros repositorios.

## Flujo y compatibilidad

- Consume exclusivamente `security.reolink.detection` del exchange topic existente
  `baluard.events`, en **su propia cola** `baluard.ai.reolink.v1`.
- El contrato v1 lleva dos identificadores: el de entrega y el del evento de origen
  (en `payload.event_id`). Se deduplica por el ID de origen, o por el de entrega si
  aquel no existe. Solo interpreta transiciones activas de tipos configurados.
- RabbitMQ **no incluye el JPEG ni una ruta**. La identidad de la imagen se deriva de
  la cámara, la cadena temporal original, el tipo y el origen de la detección.
  El listener puede publicar antes de terminar de guardar la foto; se espera hasta
  20 segundos por la captura **de ese mismo evento**. Jamás se obtiene otro fotograma
  ni se llama a las cámaras. Si falta, está corrupta o es demasiado antigua se omite.
- El paso de visión produce JSON validado: objeto visible (sí/no/no concluyente),
  descripción y limitaciones. Se reduce el JPEG a un máximo de 1280 px de lado,
  se elimina metadatos y se conserva la referencia al evento original.
- Telegram recibe un informe en catalán, no la imagen. Se envía directamente al bot
  y chat configurados, sin cambiar el servicio de notificaciones. Una inferencia
  negativa no equivale a falsa alarma y nunca cancela el aviso original.
- Cola clásica durable, un consumidor activo, prefetch 1, TTL 5 min, máximo
  100 mensajes y 2 MiB de pendientes, descartando los más antiguos al saturarse.
  Es analítica *best effort*: no se reutilizan colas operativas, no se publica
  nada en el exchange y no se envía al dead-letter operativo. La saturación del
  consumidor no debe provocar NACK al publicador por esta cola. Una avería global
  del broker sigue siendo una dependencia compartida.
- SQLite privada conserva resultados y estados durante siete días (purgados al
  registrar otros trabajos). Una confirmación perdida de AMQP no repite un
  informe ya enviado. Si la petición a Telegram queda sin confirmación, registra
  `telegram_unknown` y no la repite: podría haberse recibido; es preferible
  perder un informe no crítico a enviar avisos duplicados. Un fallo de inferencia
  admite un único reintento acotado y queda registrado sin avisar a Telegram.

## Arranque independiente en el host Docker actual

Requisitos: Docker Engine y Compose que admitan `volume.subpath`, red interna de
RabbitMQ accesible y volumen de estado con el subdirectorio de capturas ya creado.
La primera descarga del modelo necesita Internet; la inferencia posterior no.

Desde este repositorio:

```bash
cp .env.example .env
chmod 600 .env
# Editar .env LOCALMENTE, nunca subir secretos al repositorio.
# RABBITMQ_USER / RABBITMQ_PASSWORD: credenciales del broker.
# TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID: los del chat de destino.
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
a declarar/leer su cola y enlazarla al exchange existente, sin permisos sobre
colas de otros servicios. No publicar el broker ni credenciales fuera de la LAN.

**Importante:** solo llegan al exchange los eventos que la política existente ya
registra. Debe estar activado también su almacenamiento de capturas, no basta
con que se envíe una foto por Telegram. Si no se genera o guarda la detección,
AI no puede interpretarla. No modifica la configuración existente.

## Validación y activar Telegram

Por defecto `telegram.dry_run: true` en `ai.yaml`. La inferencia se guarda en el
journal y no envía nada. Deja que ocurra una detección normal (no hace falta simular
una alarma sobre el broker de producción). Los logs deben mostrar `outcome=dry_run`.

Ver los últimos resultados en el journal privado local, solo para el administrador:

```bash
docker compose exec -T baluard-ai python -c "import sqlite3; c=sqlite3.connect('/data-ai/jobs.sqlite'); print(*c.execute('SELECT event_id,state,result FROM jobs ORDER BY updated DESC LIMIT 5').fetchall(),sep=chr(10))"
```

Cuando la calidad y latencia resulten aceptables, editar `ai.yaml`:
```yaml
telegram:
  dry_run: false
  timezone: Europe/Madrid
```

Configurar el token y chat en `.env` y recrear **solo** este contenedor:

```bash
docker compose up -d --force-recreate baluard-ai
docker compose logs -f --tail=100 baluard-ai
```

Solo nuevos eventos recibirán mensajes; los del modo de prueba no se reenvían.
Ejemplo ficticio de aviso:

```
🤖 BALUARD IA · INTERPRETACIÓ

Dispositiu: CAM-EXAMPLE
Detecció original: Persona
Data: 02/01/2026 22:30:00 CET
Objecte visible: No concloent

Observació: S'observa una silueta parcial al fons.
Limitacions: Imatge fosca; no es pot confirmar el contorn complet.

Model: gemma3:4b
Referència: example-event-id
Anàlisi orientativa d'una captura; no modifica l'alerta original.
```

La IA no identifica personas ni infiere intenciones. No es un sistema de validación
de alarmas ni de valoración de peligrosidad.

## Operación

```bash
docker compose ps
docker compose logs --tail=100 baluard-ai
docker stats --no-stream baluard-pro-ai baluard-pro-ollama
# Métricas locales (sin modificar Prometheus):
docker compose exec baluard-ai python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:9105/metrics').read().decode())"
# Suspender exclusivamente el servicio AI y Ollama:
docker compose stop baluard-ai ollama
```

No ejecutar `docker compose down -v` sobre el proyecto principal. Las colas
existentes no se tocan, y la cola AI conserva pendientes durante su TTL.
`/healthz` refleja la conexión del consumidor a AMQP, no una prueba continua
del modelo o de Telegram. Métricas: conexión, ocupación y resultados por estado.
Prometheus/Grafana podrán integrarse posteriormente sin afectar esta versión.

## Pruebas y evolución

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

Las pruebas usan mensajes y JPEG sintéticos; no contactan con producción ni
envían mensajes reales. Se valida el contrato, la ruta de captura, el tiempo de
espera, filtrado, deduplicación, resultados, errores y recuperación del journal.
Que las pruebas pasen no confirma el tiempo de inferencia ni la integración real
del host.

Fase futura, **no publicada en AMQP en 0.1.0**: un contrato de evento de
interpretación independiente con identificador propio, ID de detección de origen,
dispositivo, fecha observada y analizada, modelo, interpretación y prioridad
operativa alta configurable. La prioridad indicará que existe una interpretación
que revisar; no es una decisión autónoma de peligro. Después, correlación
multi-dispositivo, integración web/Core y observabilidad central.
