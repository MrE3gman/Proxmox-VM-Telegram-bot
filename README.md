# Telegram Proxmox Minecraft VM Bot

Bot de Telegram para controlar una máquina virtual (VM) de servidor Minecraft alojada en **Proxmox VE** mediante botones interactivos, con auto-apagado programado y ajuste dinámico de horas de sesión.

## Características

- **Control de la VM desde Telegram** (`/start` o `/vm`):
  - **Iniciar / Reanudar** con sesión base de 8 horas (configurable).
  - **Modificar horas de sesión** una vez encendida (`-6h`, `-4h`, `-2h`, `+2h`, `+4h`, `+6h`, `+8h`, `+12h`).
  - **Pausar / Suspender** en RAM sin perder la partida activa.
  - **Apagar limpiamente (ACPI Shutdown)**.
  - **Consultar estado en tiempo real** con hora estimada de auto-apagado y tiempo restante.
- **Control de acceso privado**:
  - Lista de IDs autorizados en `allowed_users.txt` con recarga automática en caliente (sin reiniciar el bot) y/o mediante `ALLOWED_USERS` en `.env`.
- **Seguridad y privacidad**:
  - Todos los tokens, IPs, credenciales de Proxmox e IDs de usuarios se almacenan en archivos locales excluidos en `.gitignore`.

## Requisitos

- Python 3.10 o superior
- Un bot creado con `@BotFather` en Telegram
- Un API Token de Proxmox VE con permisos sobre la VM objetivo

## Instalación

1. Clona el repositorio e instala las dependencias:

   ```bash
   pip install -r requirements.txt
   ```

2. Crea tu archivo local de secretos a partir de la plantilla:

   ```bash
   cp .env.example .env
   ```

   Edita `.env` y completa tus credenciales (`TELEGRAM_BOT_TOKEN`, `PROXMOX_HOST`, `PROXMOX_USER`, `PROXMOX_TOKEN_NAME`, `PROXMOX_TOKEN_VALUE`, `NODE_NAME`, `VM_ID`, etc.).

3. Crea tu archivo de usuarios autorizados a partir de la plantilla:

   ```bash
   cp allowed_users.example.txt allowed_users.txt
   ```

   Añade un ID numérico de Telegram por línea (si un usuario no autorizado escribe `/start`, el bot le mostrará su ID para que el administrador pueda aprobarlo).

4. Ejecuta el bot:

   ```bash
   python bot_simple.py
   ```

## Archivos sensibles (no incluidos en el repositorio)

Los siguientes archivos contienen información privada y están ignorados automáticamente en `.gitignore`:

- `.env` — Tokens de Telegram y Proxmox, IP/host, usuario, nodo, ID de VM y configuración privada.
- `allowed_users.txt` — IDs de usuarios de Telegram autorizados.

**Nunca subas `.env` ni `allowed_users.txt` a un repositorio público.**
