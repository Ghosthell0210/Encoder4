# Despliegue de Telegram Mini App — HydroCompress

Guía operativa para activar la Mini App de HydroCompress integrada en el mismo servidor `aiohttp` del bot Python (`DirectLinkStore`), sin crear servidores paralelos ni exponer archivos privados.

---

## 1. Variables de entorno (`.env`)

Configura únicamente las variables necesarias en `bot_source/telegram-bot/.env` (no incluyas tokens en URLs, logs ni capturas):

```env
DIRECT_LINK_ENABLED=1
DIRECT_LINK_HOST=0.0.0.0
DIRECT_LINK_PORT=8080

WEBAPP_ENABLED=1
WEBAPP_URL=https://tu-dominio.example/webapp
WEBAPP_INITDATA_MAX_AGE=3600
WEBAPP_DIST_DIR=
WEBAPP_MENU_BUTTON_TEXT=HydroCompress
```

Reglas de validación:
- `WEBAPP_URL` debe usar **`https://` estricto**, sin usuario/contraseña, sin espacios, sin `?query` ni `#fragmento`.
- `WEBAPP_DIST_DIR` es opcional. Si se deja vacío, el servidor busca en `<bot_dir>/dist`, `<repo_root>/dist` y `./dist`.
- `WEBAPP_INITDATA_MAX_AGE` acepta entre `60` y `86400` segundos (por defecto `3600`).
- `WEBAPP_MENU_BUTTON_TEXT` admite hasta 32 caracteres (por defecto `HydroCompress`).
- `DIRECT_LINK_ENABLED=1` es obligatorio para que el servidor `aiohttp` escuche tanto `/dl/`, `/health`, `/webapp` como `/webapp/api/*`.

---

## 2. Compilación del frontend (`dist/`)

Desde la raíz del proyecto (donde está `package.json`):

```bash
npm install
npm run build
npm run lint
```

Esto genera el directorio `dist/` con `index.html` y los recursos compilados bajo `dist/assets/`.

Si el bot corre en un servidor distinto (por ejemplo `panel.plugged.host` / Pelican / Pterodactyl):
- Sube la carpeta `dist/` al directorio del bot (junto a `bot.py`) **o** a una ruta privada y define `WEBAPP_DIST_DIR=/ruta/a/dist`.
- No coloques `data/`, `.env`, `bot.db*`, `*.session*` ni logs dentro de `dist/`, `public/` ni `assets/`.

---

## 3. Configuración HTTPS (obligatoria para Telegram)

Telegram exige HTTPS público con certificado TLS válido. El servidor `aiohttp` del bot escucha en HTTP local/interno (`DIRECT_LINK_HOST:DIRECT_LINK_PORT`) y debe quedar detrás de un proxy inverso o túnel HTTPS. No desactives la verificación TLS ni publiques puertos administrativos innecesarios.

Opciones compatibles (elige la que soporte tu hosting):

### Opción A — Reverse proxy con Nginx + Let's Encrypt (VPS)
Reenvía `/` (o `/webapp`, `/assets/`, `/webapp/api/`, `/dl/`, `/health`) al puerto interno del bot (ej. `127.0.0.1:8080`). Para SSE (`/webapp/api/events`) desactiva el buffering:

```nginx
location /webapp/api/events {
    proxy_pass http://127.0.0.1:8080;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_buffering off;
    proxy_cache off;
    proxy_read_timeout 3600s;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
}

location / {
    proxy_pass http://127.0.0.1:8080;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

### Opción B — Caddy (TLS automático en VPS)
```caddyfile
tu-dominio.example {
    reverse_proxy 127.0.0.1:8080 {
        flush_interval -1
    }
}
```

### Opción C — Hosting gestionado / Pelican sin puerto 443 propio
Usa el proxy HTTPS proporcionado por tu proveedor o un túnel HTTPS con certificado válido que reenvíe al `SERVER_PORT` asignado por el panel. Configura `WEBAPP_URL=https://<tu-dominio-o-tunel>/webapp`.

---

## 4. Activación y botón de menú en Telegram

Al arrancar `bot.py` con `WEBAPP_ENABLED=1`:
1. Valida `WEBAPP_URL` (HTTPS estricto, sin secretos ni query string).
2. Comprueba la existencia de `dist/index.html` (si falta, registra advertencia clara y mantiene el bot tradicional funcionando).
3. Registra las rutas en el **mismo servidor `aiohttp`** en este orden:
   - `/health`, `/dl/{token}/{filename}`, `/agent/*` (si está activo)
   - `/webapp/api/*` (autenticación HMAC-SHA256, lectura, acciones y SSE)
   - `/webapp`, `/webapp/`, `/assets/*`, `/webapp/assets/*`, `/webapp/{tail:.*}` (fallback SPA solo para rutas virtuales de la Mini App)
4. Sincroniza el botón de menú de Telegram (`MenuButtonWebApp` + `WebAppInfo`):
   - Primero comprueba en tiempo de ejecución si la versión real instalada de Hydrogram ofrece `set_chat_menu_button`, `MenuButtonWebApp` y `WebAppInfo`.
   - Si no los ofrece, usa el fallback oficial de Telegram Bot API `POST /setChatMenuButton` vía `aiohttp` con TLS estricto (`ssl=True`) y redacción total de `BOT_TOKEN` en logs.
5. Si ocurre un error en la Mini App o en el botón de menú, se registra un `WARNING` redactado y **el bot tradicional continúa arrancando con normalidad**.

---

## 5. Arranque del bot y verificación de salud

```bash
cd bot_source/telegram-bot
bash start.sh
```

Comprobaciones rápidas:
1. Salud HTTP: `curl -sS https://tu-dominio.example/health` -> debe devolver `{"status": "ok", ...}`.
2. Página Mini App: abrir `https://tu-dominio.example/webapp` -> debe cargar la interfaz (fuera de Telegram mostrará el aviso de abrir dentro de Telegram).
3. API protegida: `curl -i https://tu-dominio.example/webapp/api/me` -> debe devolver **HTTP 401** (`missing_init_data`).
4. Archivos privados bloqueados: `/webapp/.env`, `/webapp/bot.db` y `/assets/../.env` deben devolver **403/404**.
5. Pruebas en el servidor real con dependencias instaladas:
   ```bash
   python3 -m compileall core bot.py config.py
   python3 -m unittest tests/test_webapp_api.py tests/test_webapp_actions.py tests/test_webapp_deploy.py -v
   ```

---

## 6. Pruebas manuales en Telegram Android

1. Abre el chat del bot como **owner** y pulsa el botón de menú `HydroCompress`.
2. Verifica que se carga la interfaz, detecta el tema claro/oscuro, respeta safe areas y botón Atrás.
3. Confirma las 4 secciones (`Panel`, `Operaciones`, `Archivos`, `Admin`) y la conexión SSE en vivo.
4. Repite con un usuario **authorized** (no debe ver `Admin` ni tareas/enlaces ajenos).
5. Repite con un usuario **no autorizado** (debe ver pantalla de acceso denegado).
6. Prueba una operación básica (crear carpeta/renombrar, cancelar tarea propia, descargar respaldo como owner) y verifica `data/webapp_audit.log` sin tokens ni credenciales.

---

## 7. Solución de problemas

- **`WEBAPP_ENABLED=1 pero no se encontró dist/index.html`**: ejecuta `npm run build` y copia `dist/` junto a `bot.py` o define `WEBAPP_DIST_DIR`.
- **`HTTP 401 / init_data_expired`**: la sesión de Telegram superó `WEBAPP_INITDATA_MAX_AGE` o el reloj del servidor está desfasado (sincroniza NTP).
- **`HTTP 401 / invalid_signature`**: el `BOT_TOKEN` del servidor no coincide con el bot desde el que abriste la Mini App.
- **`SSE se desconecta cada pocos segundos`**: en Nginx/proxy añade `proxy_buffering off;` y `proxy_read_timeout 3600s;` en `/webapp/api/events`.
- **No aparece el botón de menú en Telegram**: revisa el log de arranque buscando `MenuButtonWebApp` / `setChatMenuButton` y confirma que `WEBAPP_URL` empieza por `https://` sin `?query`.

---

## 8. Desactivación segura

Para desactivar la Mini App sin afectar al bot tradicional:
1. Cambia `WEBAPP_ENABLED=0` en `.env`.
2. Reinicia el bot.
   - No se registrarán rutas `/webapp`, `/assets/*` ni `/webapp/api/*`.
   - Si existía el marcador `data/.webapp_menu_active`, el bot restaurará automáticamente el botón de menú a `commands`.
   - `/health`, `/dl/*`, `/agent/*` y todos los comandos tradicionales del bot siguen operando igual.
