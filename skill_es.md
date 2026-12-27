---
name: sync-conversations-antigravity
description: Sincroniza y fusiona los historiales locales, memorias (brain) y bases de datos de Antigravity CLI entre diferentes dispositivos, permitiendo continuar las sesiones sin interrupciones.
---

# Sincronización Arquitectónica de Antigravity CLI

## Direccionalidad: Sincronización Bidireccional Real (Espejo)
Esta skill realiza una **sincronización bidireccional real**. Cuando se ejecuta, extrae el historial del equipo remoto, lo fusiona de manera inteligente con el historial local sin borrar nada, y finalmente sube el estado combinado y las bases de datos de vuelta al equipo remoto. Como agente, debes saber que ejecutar este script convierte instantáneamente a ambos equipos en un espejo perfecto.

## Casos de Uso Principales
- **Desarrolladores Nómadas:** Profesionales que inician un proyecto complejo en un PC de escritorio potente y necesitan continuar exactamente donde lo dejaron en su portátil.
- **Respaldos de Sesión:** Salvaguardar y restaurar contextos de agentes de IA sin depender exclusivamente de la nube.
- **Sincronización de Entorno:** Sincronizar el ID de instalación para mantener la continuidad de la sesión en computadoras físicamente distintas.

## Arquitectura y Funcionamiento
Antigravity CLI tiene una arquitectura de cliente descentralizada. Para lograr una transición fluida y mantener la continuidad de la sesión, esta skill sincroniza los siguientes componentes críticos:

1. **`history.jsonl` (El Índice):** El archivo maestro leído por el historial de la CLI. Se fusiona cronológicamente y se deduplica por marca de tiempo y ID de conversación.
2. **`brain/` (La Memoria):** Almacena archivos estáticos, registros, artefactos y transcripciones de cada paso ejecutado por la IA.
3. **`conversations/` (Bases de Datos de Sesión):** Cada sesión genera su propio archivo SQLite (`.db`). Contiene la trayectoria requerida por `GetConversationDetail` al retomar una sesión.
4. **`annotations/` (Anotaciones):** Archivos Protobuf (`.pbtxt`) con metadatos y anotaciones de la sesión.
5. **`conversation_summaries.db` (Resúmenes Globales e Índice FTS):** Base de datos SQLite global que usa `agy` para listar sesiones en `/resume` y búsquedas. La sincronización completa genera snapshots seguros para WAL (`sqlite3.Connection.backup()`) y fusiona fila a fila `conversation_summaries`, `conversations_fts` y `conversation_parents` usando intersección de columnas (compatible entre distintas versiones de esquema de `agy`), conservando el registro más reciente con estado (`CASCADE_RUN_STATUS_IDLE`) y marcas de tiempo válidas.
6. **`media_cas/` (Adjuntos):** Se sincroniza en la sincronización completa cuando existe.
7. **Compatibilidad SSH con Windows y WSL:** Ejecuta comandos remotos con escape seguro para WSL (`wsl -e bash -c "<cmd>"`) y scripts Python en base64 (sin problemas de comillas simples entre bash, PowerShell y CMD). Cuando se ejecuta dentro de WSL y un host `.local` no resuelve por DNS de Linux, usa automáticamente `ssh.exe` como respaldo.

## Onboarding / Configuración Inicial (Agente)
Esta skill se distribuye **sin hosts, usuarios ni rutas personales**. Si el usuario todavía no indicó un equipo remoto y no hay un alias obvio en `~/.ssh/config`, el agente debe hacer un breve onboarding antes de sincronizar:
1. Preguntar al usuario:
   - **Host o alias SSH remoto** (ej. `pc`, `notebook` o `usuario@host`).
   - **Entorno remoto:** si el destino es Linux/macOS nativo o Windows con WSL (el script detecta WSL automáticamente con `wsl --status`, pero confirmarlo evita sorpresas).
   - **Acceso SSH:** si ya tiene configurada autenticación por clave SSH sin contraseña (`ssh <alias>` o `ssh.exe <alias>` desde WSL).
   - **Preferencias opcionales:** si desea guardar los alias en su `~/.ssh/config` local o anotar sus propios alias en su copia local de la skill (sin subir datos personales al repositorio público).
2. Verificar la conectividad antes de ejecutar una sincronización completa y guardar los datos específicos únicamente en la configuración local del usuario.

## Regla del Workspace
Las conversaciones están estrictamente ancladas al directorio del proyecto. Una vez sincronizadas, el desarrollador **debe abrir la terminal dentro del mismo directorio del proyecto** (ej. `~/MisProyectos/App`) para verlas usando `/resume`.

## Script Dedicado: `scripts/sync_antigravity.py`
Para garantizar que el historial local no se sobrescriba al obtener el historial remoto, esta skill incluye un script de Python robusto que transfiere de forma segura los datos por SSH y fusiona inteligentemente los archivos JSONL (ordenando por marca de tiempo y eliminando duplicados).

### Seguridad y Transparencia de la Lógica de Fusión
Para responder a las auditorías de seguridad de análisis estático, ten en cuenta que `scripts/sync_antigravity.py` opera en su totalidad utilizando únicamente librerías estándar de Python (`json`, `subprocess`, `tarfile`).
**Lógica Exacta de Fusión:** Obtiene el archivo `history.jsonl` remoto a través de una tubería SSH segura, sanitiza cada objeto JSON para prevenir inyecciones en el prompt, los almacena en memoria, elimina los registros duplicados en función de `timestamp` y `conversationId`, y realiza un reemplazo atómico del archivo antes de transferir de forma segura los archivos comprimidos mediante Python a través de tu túnel SSH privado. No se llama a APIs de terceros y las credenciales nunca salen de tu red privada.

## Cómo ejecutar como Agente
Cuando el usuario solicite sincronizar Antigravity, el agente debe:
1. Identificar el alias del host remoto o dirección IP (ej. `pc`, `notebook`, `usuario@host_remoto`) basándose en la solicitud del usuario o inspeccionando la configuración SSH en `~/.ssh/config`.
2. Determinar si el usuario desea sincronizar una conversación específica por su nombre/título (ej. "sincroniza la conversación sobre refactorización de código").
   - Si se solicita una conversación específica, el agente **debe inspeccionar primero el historial local o remoto** para resolver y encontrar el título exacto (nombre a mostrar) que coincida con esa conversación, resolviendo de forma inteligente coincidencias parciales o errores tipográficos.
   - Pasar este título exacto al script mediante el parámetro `--name`.
3. Invocar el script estableciendo la variable de entorno `ACTIVE_CONVERSATION_ID` con tu ID de conversación actual (ID de sesión). **Esto es fundamental porque le indica al script que excluya tu base de datos SQLite activa y tus archivos de memoria (brain) de ser sobrescritos, evitando que tu sesión actual se corrompa o finalice abruptamente.** Pasa el host remoto y los argumentos opcionales:
   - **Sincronización Completa:**
     `ACTIVE_CONVERSATION_ID=<current_conversation_id> python ~/.agents/skills/sync-conversations-antigravity/scripts/sync_antigravity.py <remote_host>`
   - **Sincronización de Conversación Específica:**
     `ACTIVE_CONVERSATION_ID=<current_conversation_id> python ~/.agents/skills/sync-conversations-antigravity/scripts/sync_antigravity.py <remote_host> --name "<exact_conversation_title>"`
