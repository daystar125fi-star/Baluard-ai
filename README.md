# Baluard AI · 0.4.2

Servicio independiente de inferencia visual de eventos de cámaras. Ejecuta
YOLOX-L mediante ONNX Runtime local y CPU por defecto, sin GPU ni API de IA externa.
Gemma 3/Ollama se conserva como alternativa explícita, desactivada por defecto.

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
  descripción determinista y limitaciones. YOLOX conserva hasta 4096 px de lado,
  analiza la escena completa y cuatro recortes solapados; devuelve recuadros
  normalizados y puntuaciones. Se eliminan metadatos y se conserva la referencia
  al evento original. Ollama mantiene el tratamiento anterior.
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

## Migración 0.3.x / 0.4.x → 0.4.2 (YOLOX-L y archivo de desarrollo)

Se conservan los YAML privados: `ai.yaml` mantiene `events.kinds`,
`events.cameras`, `snapshots`, `publishing` y `runtime`; el bloque
`ollama` se conserva como configuración del motor alternativo y no se usa
en ejecución YOLOX. No hace falta modificar `services.yaml` de Core.
`profiles/camera-context.yaml` y los prompts se conservan, pero solo se
usan cuando el motor elegido es Ollama. No se escanean otros ficheros.

Desde el directorio AI existente (conservar .env y ai.yaml):
```bash
git pull --ff-only
# Antes de sustituir el contenedor Gemma existente:
sh preserve_legacy_history.sh
# Si la copia indica un error, revisar antes de continuar.
sh download_yolox.sh
docker compose build baluard-ai
docker compose stop baluard-ai
docker compose --profile gemma stop ollama
docker compose up -d --no-deps baluard-ai
docker compose ps
docker compose logs --tail=80 baluard-ai
```
Si la instalación ya existía, no recrear/redimensionar volúmenes externos ni
editar credenciales. La descarga comprueba SHA-256 del archivo oficial
YOLOX-L de la versión 0.1.1rc0. Para instalar también una variante anterior, ejecutar `sh download_yolox.sh s` o `sh download_yolox.sh m` y ajustar `detector.path` explícitamente. Si el YAML ya fija la ruta a YOLOX-S, se respeta esa elección. Los pesos se guardan fuera de Git y se montan
solo lectura. ONNX Runtime desactiva su API de telemetría y usa solo CPU.

Opcional: añadir al nivel raíz de `ai.yaml` el contenido de
`config.examples/detector.example.yaml` y reiniciar AI para aplicar cambios.
Sin esas claves se usan los mismos valores por defecto. Los umbrales
0.60/0.25 son conservadores e iniciales, ajustados en una muestra pequeña;
no están calibrados como probabilidades de presencia. Las detecciones de confianza intermedia no confirman presencia. Incluso una captura con una persona correctamente detectada puede contener otros recuadros erróneos; no se ha validado la identificación de intrusiones dentro de una finca. Esta versión es de supervisión y evaluación, no para activar ni vetar sirenas.
`person` e `intrusion_person` buscan personas; `vehicle` busca bicicletas,
coches, motocicletas, autobuses y camiones. La consulta manual `general`
busca personas por defecto. Una puntuación entre ambos umbrales es
`uncertain`; por debajo no se ha detectado el sujeto, lo que **no demuestra
su ausencia**. `detections` contiene clase, puntuación, confirmación y
bbox [x1,y1,x2,y2] normalizado a la imagen. Los recuadros pueden contener
duplicados residuales por el solapamiento. No hay aún clasificación por
zonas ni dibujo sobre las imágenes; no se usa para la sirena.

Para volver a Gemma sin descargar sus pesos de nuevo: añadir
`engine: ollama` en la raíz de la configuración, conservar el bloque
`ollama` existente, ejecutar `docker compose --profile gemma up -d ollama`
y `docker compose up -d --no-deps --force-recreate baluard-ai`.
El volumen de modelos Ollama no se elimina.

## Prompts y contexto por cámara (solo motor Ollama)

Desde 0.3.2, las tareas empiezan describiendo la ubicación visible de la
persona o vehículo respecto a una referencia fija del contexto de cámara,
antes de describir su aspecto. Si no se distingue el lugar, el modelo
debe expresar la limitación; el contexto no demuestra la presencia ni
la ubicación del sujeto. Se conservan el esquema de respuesta, los límites
de longitud y las reglas de incertidumbre. Las respuestas siguen siendo
orientativas y requieren validación visual.

Para aplicar los prompts 0.3.2 en caliente en un contenedor 0.3.x ya
desplegado, después del git pull copia los cuatro prompts de tarea de
`baluard_ai/prompts/` al directorio privado `profiles/prompts/`, haciendo
antes copia de seguridad de cualquier override personalizado. No se
necesita reiniciar el contenedor. Si existen overrides propios, revisa
y combina sus cambios en lugar de sobrescribirlos sin copia.


Las tareas por defecto están en `baluard_ai/prompts/`. Las reglas comunes de
seguridad permanecen versionadas en `system.txt`. Los prompts de persona e
intrusión priorizan ropa, colores, postura, calzado, accesorios, objetos
visibles en las manos, pelo, barba y bigote cuando son discernibles. Se detecta
por píxeles la presencia de cromaticidad o la baja saturación; si la imagen es
monocroma o muy desaturada, se ordena usar tonos aparentes y se añade una
limitación explícita. No se infiere que es de noche o IR solo por ese resultado.
El campo opcional `image_color_mode` permite evaluar esta heurística. Una imagen insuficiente debe producir una limitación
explícita, nunca una identificación inventada. No infiere movimiento ni intención.

El directorio privado `profiles/` está montado en solo lectura en el contenedor
y se ignora en Git. **No se cambia tu `ai.yaml` habitual.** Se lee un nuevo
perfil por inferencia: no hace falta reiniciar para cambiar un prompt o contexto.
Para empezar, desde este repositorio:

```bash
mkdir -p profiles/prompts
cp -n config.examples/camera-context.example.yaml profiles/camera-context.yaml
cp -n baluard_ai/prompts/person.txt profiles/prompts/person.txt
cp -n baluard_ai/prompts/intrusion_person.txt profiles/prompts/intrusion_person.txt
```

Editar `profiles/camera-context.yaml` y sustituir la cámara ficticia por una
real o eliminar esa entrada. Las opciones de cámara sobreescriben los valores
por defecto. `environment`, `description` y `focus` son metadatos: no se
confunden con lo observado. `max_side` y `num_predict` permiten experimentar
con latencia y calidad. Un perfil inválido produce `outcome=invalid_profile`;
no publica una interpretación. Editar y guardar de forma atómica.

Los prompts personalizables son `general.txt`, `person.txt`,
`intrusion_person.txt` y `vehicle.txt`. Basta con copiar la tarea que se
desea adaptar a `profiles/prompts/`. El evento conserva el mismo esquema
de análisis v1, con metadatos adicionales `profile_revision`, `max_side` y
`num_predict`. No se transmite el contenido privado del contexto.

## Inferencia manual e imágenes de evaluación

Desde Admin, el nuevo script recibe solo una ruta absoluta del host:

```bash
sh administracion/admin_linux/ai_infer.sh /ruta/absoluta/imagen.jpg
```

JPEG, PNG o WebP estático, hasta 12 MiB. La imagen se lee por stdin en el
contenedor de AI, se normaliza en memoria y se devuelve JSON estructurado con
descripción, limitaciones, modelo, revisión del perfil, hash y latencia.
En YOLOX, usa el objetivo persona por defecto; en Ollama, utiliza el prompt general. No se guarda ni publica
el resultado manual, ni se contacta con RabbitMQ o Telegram. Si hay una
inferencia activa, termina con código 75 (ocupado); volver a intentarlo después.
Si se inicia una manual antes de que llegue una automática, esta última puede
esperar; el flujo original de alarmas sigue siendo independiente.

Para evaluar imágenes reales ya etiquetadas, copiar
`config.examples/evaluation.example.jsonl` a un directorio privado externo,
introducir las imágenes y etiquetas correctas, y usar el script de Admin
`ai_eval.sh /ruta/absoluta/manifest.jsonl`. El evaluador usa el mismo motor y
perfiles por cámara/entorno, conserva un SQLite privado al lado del manifiesto
con las evaluaciones y calcula concordancia de etiquetas, tasa no concluyente,
precisión/recall de la etiqueta visible con verdad binaria y latencia.
No es un entrenamiento; las etiquetas no se usan como instrucciones al modelo.
La evaluación puede tardar minutos; detener si hay carga o eventos relevantes.
No subir imágenes, manifiestos privados ni bases de datos a Git.

**Futuro:** calibrar zonas de propiedad y validar el detector en imágenes
etiquetadas de forma independiente. Esta versión no activa ni veta sirenas.

## Histórico de desarrollo (activado por defecto desde 0.4.2)

Cada captura disponible que se procesa automáticamente, con cualquiera de los
dos motores, se conserva en un archivo privado junto al journal, normalmente
en `/data-ai/ai-history` (volumen ya existente `ai_state`):

```text
ai-history/
  CAM-EXAMPLE/
    2026-01-01/
      source-event-id-analysis-id/
        original.jpg
        result.json
        annotated.jpg
```

- `original.jpg` conserva los bytes exactos del JPEG de Reolink, sin modificar
  el fichero original ni su volumen de solo lectura.
- `result.json` incluye hash de la imagen, hash del fotograma preparado,
  dispositivo, fecha UTC, IDs de evento, motor, modelo, revisión, configuración
  del detector, resultado completo, coordenadas y latencia. Un fallo de
  inferencia conserva el JPEG y el estado de fallo, no una etiqueta negativa.
- `annotated.jpg` es un JPEG separado sobre el fotograma preparado con los
  recuadros reales de YOLOX (verde confirmado, naranja no concluyente).
  También se guardan las escenas sin detecciones; Ollama no genera recuadros.
- El archivo es append-only: no hay purga automática ni se sobrescriben
  inferencias previas. La retención de siete días de SQLite no se aplica al
  dataset. Las reentregas confirmadas no vuelven a inferir ni archivar.
- No se puede archivar un evento cuya captura no exista, ni recuperar eventos
  descartados previamente por la cola, ni reconstruir JPEG antiguos eliminados.
  La salida del modelo no es una etiqueta humana.
- Ante falta de espacio (reserva inicial de 10 GiB) o error de escritura, se
  conserva todo el histórico ya grabado y el circuito normal de eventos sigue
  funcionando. Se registra `history=low_disk` / `history=archive_failed` y la
  métrica `baluard_ai_history_total{outcome="..."}`. No es una garantía contra
  fallos de disco; realizar copias periódicas al almacenamiento privado de backup.
  Una parada abrupta puede dejar directorios ocultos `.partial-*`, que deben
  excluirse de los datasets y revisarse antes de limpiarlos.

Config opcional en el nivel raíz del ai.yaml privado (no hace falta añadirla
para conservar los casos):

```yaml
history:
  enabled: true
  annotated: true
  min_free_mib: 10240
```

Antes de actualizar un contenedor existente, `sh preserve_legacy_history.sh`
crea una copia SQLite consistente mediante su API de backup y copia las
capturas JPEG todavía disponibles en `/data-ai/legacy-history/<fecha-id>`.
No ejecuta el modelo, ni accede a MQ o Telegram; registra el número de fotos
copiadas y omitidas. Ejecutar una vez antes de la migración y comprobar el
resumen. Si ya no existe el contenedor anterior o un fichero fue purgado, no
se puede recuperar con este script. Los JPEG y el SQLite se conservan por
separado; no se inventan asociaciones entre fotografías y predicciones.
La reserva de espacio también se aplica a esta copia.

No cambiar el nombre del proyecto o del volumen AI al actualizar, ni ejecutar
`docker compose down -v`. El archivo se guarda en el volumen existente, no
dentro de la imagen Docker ni en GitHub. Si ya hay exportaciones históricas
de Gemma (ZIP), conservarlas aparte; no se modifican. Las inferencias manuales
siguen sin persistir de oficio: usar `ai_infer_old_events.sh --export ...`
para guardar una revisión manual con sus imágenes y JSON.

Localizar el almacenamiento real desde el host:

```bash
docker inspect baluard-pro-ai --format '{{range .Mounts}}{{if eq .Destination "/data-ai"}}{{println .Source}}{{end}}{{end}}'
docker exec baluard-pro-ai du -sh /data-ai/ai-history
docker exec baluard-pro-ai df -h /data-ai
docker logs --tail 100 baluard-pro-ai 2>&1 | grep 'history='
```

Al llegar a producción se puede desactivar la captura de muestras o diseñar
una política de retención/selección; este cambio no elimina datos existentes.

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
    "model": "yolox_l",
    "inference_ms": 1500,
    "analysis": {
      "subject_visible": "uncertain",
      "description": "Possible detecció de persones, amb confiança insuficient.",
      "limitations": "Una sola captura i detecció probabilística; no confirma identitat, intenció ni si és dins la finca."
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
sh download_yolox.sh
docker compose up -d --build baluard-ai
docker compose ps
docker compose logs -f --tail=100 baluard-ai
```

No se expone el puerto de Ollama opcional ni el de métricas al host.
El límite de AI es 4 CPU y 2 GiB; una sola inferencia en paralelo.
Se puede reducir `detector.threads` en `ai.yaml` y ajustar `cpus` si hay impacto en Core. El tiempo real depende del hardware; es necesario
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
docker stats --no-stream baluard-pro-ai
# Métricas locales (sin modificar Prometheus):
docker compose exec baluard-ai python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:9105/metrics').read().decode())"
# Suspender exclusivamente el servicio AI y Ollama:
docker compose stop baluard-ai
# Si también se había arrancado la alternativa: docker compose --profile gemma stop ollama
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
