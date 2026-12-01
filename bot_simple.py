# ==============================================================================
# BOT DE TELEGRAM PARA GESTIÓN DE SERVIDOR MINECRAFT (PROXMOX VE)
# ==============================================================================
# Permite encender, pausar, apagar, modificar horas de sesión y consultar el
# estado de una máquina virtual (VM) en Proxmox VE mediante botones interactivos
# de Telegram, con auto-apagado programado y control de acceso mediante archivos
# locales de secretos (.env y allowed_users.txt).
# ==============================================================================

import os
import sys
import time
from datetime import datetime, timedelta
import logging
import asyncio
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest
from telegram.ext import ApplicationBuilder, CommandHandler, CallbackQueryHandler, ContextTypes
from proxmoxer import ProxmoxAPI
import urllib3

# ==============================================================================
# CARGA DE SECRETOS Y CONFIGURACIÓN (.env)
# ==============================================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(BASE_DIR, ".env")
USERS_FILE = os.path.join(BASE_DIR, "allowed_users.txt")

def load_env_file(env_path: str) -> None:
    """
    Carga variables desde un archivo .env local sin depender de librerías externas.
    Las variables ya definidas en el entorno del sistema tienen prioridad.
    """
    if not os.path.exists(env_path):
        return

    with open(env_path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            if "=" not in line:
                continue

            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()

            # Quitar comillas envolventes simples o dobles si existen
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            elif " #" in value:
                value = value.split(" #", 1)[0].strip()

            if key:
                os.environ.setdefault(key, value)

def _get_int_env(name: str, default: int = None):
    """Lee una variable de entorno entera de forma segura."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"La variable de entorno '{name}' debe ser un número entero (valor actual: {raw!r}).") from exc

def _get_bool_env(name: str, default: bool = False) -> bool:
    """Lee una variable de entorno booleana ('true'/'false', '1'/'0', 'yes'/'no')."""
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on", "si", "sí")

# Cargar archivo .env local antes de leer la configuración
load_env_file(ENV_FILE)

# Token del bot proporcionado por @BotFather en Telegram
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

# Datos de conexión con la API de Proxmox VE
PROXMOX_HOST = os.getenv("PROXMOX_HOST", "").strip()
PROXMOX_PORT = _get_int_env("PROXMOX_PORT", 8006)
PROXMOX_USER = os.getenv("PROXMOX_USER", "").strip()
PROXMOX_TOKEN_NAME = os.getenv("PROXMOX_TOKEN_NAME", "").strip()
PROXMOX_TOKEN_VALUE = os.getenv("PROXMOX_TOKEN_VALUE", "").strip()
PROXMOX_VERIFY_SSL = _get_bool_env("PROXMOX_VERIFY_SSL", False)

# Identificadores de la infraestructura Proxmox
NODE_NAME = os.getenv("NODE_NAME", "").strip()
VM_ID = _get_int_env("VM_ID", None)

# ID opcional del administrador para auto-crear allowed_users.txt si no existe
ADMIN_TELEGRAM_ID = os.getenv("ADMIN_TELEGRAM_ID", "").strip()

# Configuración del temporizador de seguridad (auto-apagado para ahorrar energía)
MAX_HOURS_ON = _get_int_env("MAX_HOURS_ON", 8)    # Horas máximas de encendido continuo (sesión base)
AUTO_SHUTDOWN_SECONDS = MAX_HOURS_ON * 3600       # Conversión a segundos para el timer de asyncio
TIME_ADJUST_OPTIONS = (-6, -4, -2, 2, 4, 6, 8, 12)  # Opciones en horas para modificar la sesión activa

# Desactivar avisos de certificados SSL autofirmados solo cuando VERIFY_SSL es False
if not PROXMOX_VERIFY_SSL:
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

def validate_config() -> None:
    """Verifica que todas las variables secretas obligatorias estén configuradas."""
    required = {
        "TELEGRAM_BOT_TOKEN": TELEGRAM_BOT_TOKEN,
        "PROXMOX_HOST": PROXMOX_HOST,
        "PROXMOX_USER": PROXMOX_USER,
        "PROXMOX_TOKEN_NAME": PROXMOX_TOKEN_NAME,
        "PROXMOX_TOKEN_VALUE": PROXMOX_TOKEN_VALUE,
        "NODE_NAME": NODE_NAME,
        "VM_ID": VM_ID,
    }
    missing = [key for key, value in required.items() if value in (None, "")]
    if missing:
        raise ValueError(
            "Faltan variables obligatorias en el archivo .env (o en el entorno): "
            + ", ".join(missing)
            + ".\nCopia '.env.example' como '.env' y rellena tus credenciales."
        )
# ==============================================================================

# Configuración del registro de logs en consola
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)

# ------------------------------------------------------------------------------
# GESTIÓN DINÁMICA DE USUARIOS AUTORIZADOS
# ------------------------------------------------------------------------------
_cached_users = set()  # Almacena en memoria el conjunto de IDs autorizados del archivo
_last_mtime = 0        # Marca de tiempo de la última modificación del archivo

def _parse_env_allowed_users() -> set:
    """Devuelve IDs de Telegram configurados opcionalmente en la variable ALLOWED_USERS."""
    raw = os.getenv("ALLOWED_USERS", "")
    return {uid.strip() for uid in raw.split(",") if uid.strip()}

def load_allowed_users() -> set:
    """
    Lee y devuelve el conjunto de IDs de Telegram autorizados desde allowed_users.txt
    y opcionalmente desde la variable de entorno ALLOWED_USERS.

    Características clave:
    1. Recarga en caliente (Hot-Reload): Comprueba la fecha de modificación del archivo
       (mtime). Si el archivo fue editado, lo vuelve a leer en el acto sin reiniciar el bot.
    2. Eficiencia: Si el archivo no ha cambiado, devuelve directamente la copia en memoria.
    3. Auto-recuperación: Si el archivo no existe, lo crea usando ADMIN_TELEGRAM_ID del .env
       (si está definido) o vacío con instrucciones, sin exponer IDs en el código fuente.
    4. Limpieza: Ignora líneas vacías y comentarios que empiecen con '#'.
    """
    global _cached_users, _last_mtime

    # Auto-recuperación: si el archivo fue eliminado o aún no existe, se crea automáticamente
    if not os.path.exists(USERS_FILE):
        try:
            with open(USERS_FILE, "w", encoding="utf-8") as f:
                f.write("# Lista de IDs de Telegram autorizados\n")
                f.write("# Escribe un ID por linea. Puedes usar '#' para comentarios.\n")
                if ADMIN_TELEGRAM_ID:
                    f.write(f"{ADMIN_TELEGRAM_ID}  # Admin\n")
            logging.info(f"Archivo {os.path.basename(USERS_FILE)} no existía y fue creado.")
        except Exception as e:
            logging.error(f"Error creando archivo {USERS_FILE}: {e}")

    # Comprobación de cambios en el archivo
    try:
        current_mtime = os.path.getmtime(USERS_FILE)
        if current_mtime != _last_mtime:
            new_users = set()
            with open(USERS_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    # Descartar cualquier comentario tras '#' y quitar espacios en blanco
                    clean_line = line.split("#")[0].strip()
                    if clean_line:
                        new_users.add(clean_line)
            _cached_users = new_users
            _last_mtime = current_mtime
            logging.info(f"Lista de usuarios recargada: {len(_cached_users)} usuarios en archivo.")
    except Exception as e:
        logging.error(f"Error al leer {USERS_FILE}: {e}")

    return _cached_users | _parse_env_allowed_users()

def is_authorized(update: Update) -> bool:
    """
    Verifica si el usuario que envió el mensaje o pulsó un botón está autorizado.
    Extrae el ID numérico de Telegram del remitente y lo busca en la lista permitida.
    """
    user = update.effective_user
    return user is not None and str(user.id) in load_allowed_users()

# ------------------------------------------------------------------------------
# CONEXIÓN CON PROXMOX
# ------------------------------------------------------------------------------
def get_proxmox_client() -> ProxmoxAPI:
    """
    Crea e inicializa un cliente de conexión a la API REST de Proxmox VE
    usando autenticación por API Token (sin requerir contraseñas de root).
    """
    return ProxmoxAPI(
        PROXMOX_HOST,
        port=PROXMOX_PORT,
        user=PROXMOX_USER,
        token_name=PROXMOX_TOKEN_NAME,
        token_value=PROXMOX_TOKEN_VALUE,
        verify_ssl=PROXMOX_VERIFY_SSL
    )

# ------------------------------------------------------------------------------
# TEMPORIZADOR DE AUTO-APAGADO (AHORRO ENERGÉTICO)
# ------------------------------------------------------------------------------
# Variable global que guarda la referencia a la tarea asíncrona del temporizador
shutdown_task = None
# Timestamp UNIX objetivo del apagado automático
shutdown_target_timestamp = None
# Nombre o identificador del usuario que encendió la VM
vm_started_by = None

def escape_markdown(text: str) -> str:
    """Escapa caracteres especiales de Markdown v1 (_ y *) para evitar errores de sintaxis en Telegram."""
    if not text:
        return ""
    return str(text).replace("_", "\\_").replace("*", "\\*").replace("`", "\\`")

def is_vm_running(current_data: dict) -> bool:
    """Devuelve True si la VM está encendida y activa (no pausada ni detenida)."""
    return current_data.get("status") == "running" and current_data.get("qmpstatus") != "paused"

def format_remaining_time(seconds: int) -> str:
    """Formatea una cantidad de segundos en formato legible: 'Xh Ym', 'Ym' o '<1m'."""
    if seconds <= 0:
        return "0m"
    if seconds < 60:
        return "<1m"
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    if hours > 0:
        return f"{hours}h {minutes:02d}m"
    return f"{minutes}m"

def format_shutdown_time(shutdown_dt: datetime) -> str:
    """Formatea la hora objetivo de apagado como 'HH:MM' o 'HH:MM (DD/MM)' si es otro día."""
    if shutdown_dt.date() == datetime.now().date():
        return shutdown_dt.strftime("%H:%M")
    return shutdown_dt.strftime("%H:%M (%d/%m)")

def build_timer_info_text(remaining_sec: int, title: str = "Auto-apagado programado") -> str:
    """Construye el bloque de texto con la hora estimada de apagado y tiempo restante."""
    if remaining_sec is not None and remaining_sec > 0:
        shutdown_dt = datetime.now() + timedelta(seconds=remaining_sec)
        hora_str = format_shutdown_time(shutdown_dt)
        tiempo_str = format_remaining_time(remaining_sec)
        quien_encendio = f"\n• Encendida por: *{escape_markdown(vm_started_by)}*" if vm_started_by else ""
        return (
            f"\n\n⏳ *{title}:*\n"
            f"• Se apagará a las: *{hora_str}*\n"
            f"• Tiempo restante: *{tiempo_str}*"
            f"{quien_encendio}"
        )
    return "\n\n⚠️ La VM lleva más tiempo encendida del límite configurado."

def get_main_keyboard(is_running: bool = False) -> InlineKeyboardMarkup:
    """
    Construye el panel de control principal.
    - Si la VM está detenida/pausada: muestra '▶️ Iniciar' (sesión de 8h).
    - Si la VM está encendida: sustituye la opción de encendido por '⏱ Modificar horas'.
    """
    first_button = (
        InlineKeyboardButton("⏱ Modificar horas", callback_data="time_menu")
        if is_running
        else InlineKeyboardButton("▶️ Iniciar", callback_data="start_vm")
    )
    keyboard = [
        [
            first_button,
            InlineKeyboardButton("⏸ Pausar / Suspender", callback_data="suspend_vm")
        ],
        [
            InlineKeyboardButton("⏹ Apagar (Shutdown)", callback_data="stop_vm"),
            InlineKeyboardButton("🔄 Estado actual", callback_data="status_vm")
        ]
    ]
    return InlineKeyboardMarkup(keyboard)

def get_time_menu_keyboard() -> InlineKeyboardMarkup:
    """Construye el menú interactivo para añadir o restar horas a la sesión actual."""
    keyboard = [
        [
            InlineKeyboardButton("-6 horas", callback_data="adjust_time_-6"),
            InlineKeyboardButton("-4 horas", callback_data="adjust_time_-4")
        ],
        [
            InlineKeyboardButton("-2 horas", callback_data="adjust_time_-2"),
            InlineKeyboardButton("+2 horas", callback_data="adjust_time_2")
        ],
        [
            InlineKeyboardButton("+4 horas", callback_data="adjust_time_4"),
            InlineKeyboardButton("+6 horas", callback_data="adjust_time_6")
        ],
        [
            InlineKeyboardButton("+8 horas", callback_data="adjust_time_8"),
            InlineKeyboardButton("+12 horas", callback_data="adjust_time_12")
        ],
        [
            InlineKeyboardButton("⬅️ Volver", callback_data="main_menu")
        ]
    ]
    return InlineKeyboardMarkup(keyboard)

def get_remaining_shutdown_seconds(current_data: dict = None) -> int:
    """
    Calcula los segundos que faltan hasta el auto-apagado.
    1. Si hay un timestamp objetivo activo en el bot, lo usa directamente.
    2. Si el bot se reinició o la VM fue encendida fuera del bot, calcula el tiempo
       restante en base al tiempo que lleva encendida en Proxmox (uptime).
    """
    global shutdown_target_timestamp

    if shutdown_target_timestamp is not None:
        remaining = round(shutdown_target_timestamp - time.time())
        return max(0, remaining)

    # Si la VM está corriendo en Proxmox pero no tenemos timestamp en memoria
    if current_data and is_vm_running(current_data):
        uptime = current_data.get("uptime", 0)
        if uptime >= 0:
            remaining = AUTO_SHUTDOWN_SECONDS - uptime
            return max(0, int(remaining))

    return None

def ensure_running_timer_synced(bot, chat_id: int, current_data: dict) -> int:
    """
    Obtiene el tiempo restante y, si la VM está corriendo sin un timer activo en memoria
    (ej. tras reinicio del bot o encendido externo), sincroniza el temporizador.
    """
    remaining_sec = get_remaining_shutdown_seconds(current_data)
    if (shutdown_task is None or shutdown_task.done()) and remaining_sec is not None and remaining_sec > 0:
        schedule_auto_shutdown(
            bot,
            chat_id,
            user_name=vm_started_by or "Otro usuario / Externo",
            duration_seconds=remaining_sec
        )
    return remaining_sec

async def auto_shutdown_worker(bot, chat_id: int, duration_seconds: int):
    """
    Tarea asíncrona de fondo que espera los segundos correspondientes.
    Al cumplirse el tiempo, verifica si la VM sigue encendida y, en caso
    afirmativo, envía la orden de apagado limpio (ACPI) y notifica por Telegram.
    """
    global shutdown_task, shutdown_target_timestamp, vm_started_by
    try:
        logging.info(f"Temporizador de auto-apagado iniciado: {duration_seconds}s ({round(duration_seconds/3600, 1)}h).")
        await asyncio.sleep(duration_seconds)
        
        proxmox = get_proxmox_client()
        vm_api = proxmox.nodes(NODE_NAME).qemu(VM_ID)
        vm_status = vm_api.status.current.get()

        # Solo apagar si la VM sigue en ejecución activa
        if is_vm_running(vm_status):
            vm_api.status.shutdown.post()
            logging.info(f"Auto-apagado ejecutado con éxito para la VM {VM_ID}.")
            await bot.send_message(
                chat_id=chat_id,
                text=f"⏰ *Auto-apagado ejecutado*:\nLa VM {VM_ID} ha alcanzado el tiempo límite de la sesión y se ha apagado automáticamente para ahorrar energía.",
                parse_mode="Markdown"
            )
        else:
            logging.info(f"Temporizador concluido, pero la VM {VM_ID} ya no estaba encendida.")
    except asyncio.CancelledError:
        logging.info("Temporizador de apagado cancelado.")
    except Exception as e:
        logging.error(f"Error en auto_shutdown_worker: {e}")
    finally:
        # Solo limpiar el estado global si esta tarea sigue siendo la activa
        # (evita que una tarea recién cancelada borre los datos de un temporizador nuevo)
        if shutdown_task is asyncio.current_task():
            shutdown_task = None
            shutdown_target_timestamp = None
            vm_started_by = None

def schedule_auto_shutdown(bot, chat_id: int, user_name: str = None, duration_seconds: int = AUTO_SHUTDOWN_SECONDS):
    """
    Programa un nuevo temporizador de apagado automático con el tiempo indicado.
    Guarda el timestamp objetivo y el nombre de quien lo encendió.
    """
    global shutdown_task, shutdown_target_timestamp, vm_started_by
    cancel_auto_shutdown()
    shutdown_target_timestamp = time.time() + duration_seconds
    if user_name:
        vm_started_by = user_name
    shutdown_task = asyncio.create_task(auto_shutdown_worker(bot, chat_id, duration_seconds))

def cancel_auto_shutdown():
    """
    Cancela el temporizador activo en segundo plano y resetea las variables de sesión.
    """
    global shutdown_task, shutdown_target_timestamp, vm_started_by
    if shutdown_task and not shutdown_task.done():
        shutdown_task.cancel()
    shutdown_task = None
    shutdown_target_timestamp = None
    vm_started_by = None

# ------------------------------------------------------------------------------
# CONTROLADORES DE TELEGRAM (COMANDOS Y BOTONES)
# ------------------------------------------------------------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Manejador para los comandos /start y /vm.
    - Si el usuario NO está autorizado: Le muestra un aviso con su ID para que pueda
      proporcionárselo al administrador.
    - Si el usuario SÍ está autorizado: Despliega el panel de control con botones interactivos.
      Si la VM ya está encendida, la opción de encendido permite abrir el menú de modificación de horas.
    """
    user = update.effective_user
    user_id_recibido = str(user.id) if user else "None"

    # Verificación de seguridad
    if not is_authorized(update):
        await update.message.reply_text(
            f"⛔ Acceso no autorizado.\nTu ID detectado es: `{user_id_recibido}`",
            parse_mode="Markdown"
        )
        return

    # Detectar si la VM ya está encendida para adaptar el botón principal
    vm_running = False
    try:
        proxmox = get_proxmox_client()
        current_data = proxmox.nodes(NODE_NAME).qemu(VM_ID).status.current.get()
        vm_running = is_vm_running(current_data)
        if vm_running:
            ensure_running_timer_synced(context.bot, update.effective_chat.id, current_data)
    except Exception as e:
        logging.warning(f"No se pudo consultar el estado inicial de la VM en /start: {e}")

    reply_markup = get_main_keyboard(is_running=vm_running)
    await update.message.reply_text(
        f"Panel de control - VM {VM_ID} (Límite base: {MAX_HOURS_ON}h):",
        reply_markup=reply_markup
    )

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Manejador de eventos para los botones del teclado interactivo.
    Procesa las acciones:
    - 'status_vm':     Consulta el estado en tiempo real (RUNNING, PAUSED, STOPPED) con temporizador.
    - 'start_vm':      Reanuda si estaba en pausa, arranca en frío (8h) si estaba apagada,
                       o abre el menú de modificación de horas si la VM ya está encendida.
    - 'time_menu':     Abre el menú para añadir o sustraer horas (-6h a +12h) a la sesión actual.
    - 'adjust_time_*': Aplica el ajuste de horas seleccionado a la sesión activa.
    - 'main_menu':     Vuelve al panel de control principal.
    - 'suspend_vm':    Congela la VM en RAM (sin perder la partida de Minecraft) y cancela el timer.
    - 'stop_vm':       Envía un apagado ordenado por ACPI a la VM y cancela el timer.
    """
    query = update.callback_query
    await query.answer()  # Confirma a Telegram la recepción del clic para quitar el reloj de carga

    # Verificación de seguridad en cada pulsación
    if not is_authorized(update):
        await query.edit_message_text("⛔ Acceso no autorizado.")
        return

    action = query.data
    chat_id = update.effective_chat.id
    user = update.effective_user
    user_display = f"{user.first_name} (@{user.username})" if (user and user.username) else (user.first_name if user else "Usuario")
    clean_user_display = escape_markdown(user_display)

    proxmox = get_proxmox_client()
    vm_api = proxmox.nodes(NODE_NAME).qemu(VM_ID)

    try:
        # Consulta los datos actuales de la máquina virtual en Proxmox
        current_data = vm_api.status.current.get()
        # 'qmpstatus' permite saber si la CPU está pausada ('paused') o corriendo ('running')
        qmp_status = current_data.get("qmpstatus", "")
        raw_status = current_data.get("status", "desconocido")
        vm_running = is_vm_running(current_data)
        name = current_data.get("name", "N/A")
        clean_name = escape_markdown(name)

        # 1. Consultar estado actual
        if action == "status_vm":
            estado_real = "PAUSED" if qmp_status == "paused" else raw_status.upper()

            info_timer = ""
            if vm_running:
                remaining_sec = ensure_running_timer_synced(context.bot, chat_id, current_data)
                info_timer = build_timer_info_text(remaining_sec)
            elif estado_real == "PAUSED":
                info_timer = "\n\n⏸ La VM está en pausa (temporizador detenido)."

            await query.edit_message_text(
                f"ℹ️ VM {VM_ID} ({clean_name}): *{estado_real}*{info_timer}",
                reply_markup=get_main_keyboard(is_running=vm_running),
                parse_mode="Markdown"
            )

        # 2. Iniciar, reanudar o abrir el menú de horas si ya está encendida
        elif action == "start_vm":
            # Calcular la hora en la que se ejecutará el apagado automático (sesión base de 8h)
            shutdown_time_dt = datetime.now() + timedelta(seconds=AUTO_SHUTDOWN_SECONDS)
            shutdown_hour_str = format_shutdown_time(shutdown_time_dt)

            if qmp_status == "paused":
                # Si estaba pausada/suspendida, se reanuda al instante con sesión base de 8h
                vm_api.status.resume.post()
                schedule_auto_shutdown(context.bot, chat_id, user_name=user_display, duration_seconds=AUTO_SHUTDOWN_SECONDS)
                await query.edit_message_text(
                    f"▶️ Solicitud de *reanudación (resume)* enviada para la VM {VM_ID}.\n\n"
                    f"⏰ *Auto-apagado programado:*\n"
                    f"• Se apagará a las: *{shutdown_hour_str}*\n"
                    f"• Tiempo límite: *{MAX_HOURS_ON}h 00m*",
                    reply_markup=get_main_keyboard(is_running=True),
                    parse_mode="Markdown"
                )
            elif vm_running:
                # Ya encendida: abrir directamente el menú de modificación de horas de la sesión
                remaining_sec = ensure_running_timer_synced(context.bot, chat_id, current_data)
                info_timer = build_timer_info_text(remaining_sec, title="Auto-apagado actual")
                await query.edit_message_text(
                    f"⏱ *Modificar tiempo de sesión - VM {VM_ID}*{info_timer}\n\n"
                    f"Selecciona cuánto tiempo añadir o restar a la sesión actual:",
                    reply_markup=get_time_menu_keyboard(),
                    parse_mode="Markdown"
                )
            else:
                # Si estaba detenida, se arranca en frío con sesión base de 8h
                vm_api.status.start.post()
                schedule_auto_shutdown(context.bot, chat_id, user_name=user_display, duration_seconds=AUTO_SHUTDOWN_SECONDS)
                await query.edit_message_text(
                    f"🚀 Solicitud de *inicio* enviada para la VM {VM_ID}.\n\n"
                    f"⏰ *Auto-apagado programado:*\n"
                    f"• Se apagará a las: *{shutdown_hour_str}*\n"
                    f"• Tiempo límite: *{MAX_HOURS_ON}h 00m*",
                    reply_markup=get_main_keyboard(is_running=True),
                    parse_mode="Markdown"
                )

        # 2b. Menú de modificación de horas (cuando la VM ya está encendida)
        elif action == "time_menu":
            if vm_running:
                remaining_sec = ensure_running_timer_synced(context.bot, chat_id, current_data)
                info_timer = build_timer_info_text(remaining_sec, title="Auto-apagado actual")
                await query.edit_message_text(
                    f"⏱ *Modificar tiempo de sesión - VM {VM_ID}*{info_timer}\n\n"
                    f"Selecciona cuánto tiempo añadir o restar a la sesión actual:",
                    reply_markup=get_time_menu_keyboard(),
                    parse_mode="Markdown"
                )
            else:
                estado_real = "PAUSED" if qmp_status == "paused" else raw_status.upper()
                await query.edit_message_text(
                    f"⚠️ La VM {VM_ID} no está encendida actualmente (*{estado_real}*).\n"
                    f"Iníciala primero para modificar las horas de sesión.",
                    reply_markup=get_main_keyboard(is_running=False),
                    parse_mode="Markdown"
                )

        # 2c. Aplicar ajuste de horas seleccionado (-6h, -4h, -2h, +2h, +4h, +6h, +8h, +12h)
        elif action.startswith("adjust_time_"):
            try:
                delta_hours = int(action.replace("adjust_time_", ""))
            except ValueError:
                delta_hours = None

            if delta_hours not in TIME_ADJUST_OPTIONS:
                await query.edit_message_text(
                    "⚠️ Opción de ajuste de tiempo no válida.",
                    reply_markup=get_main_keyboard(is_running=vm_running)
                )
            elif not vm_running:
                estado_real = "PAUSED" if qmp_status == "paused" else raw_status.upper()
                await query.edit_message_text(
                    f"⚠️ La VM {VM_ID} ya no está encendida (*{estado_real}*). No se modificó el temporizador.",
                    reply_markup=get_main_keyboard(is_running=False),
                    parse_mode="Markdown"
                )
            else:
                current_remaining = ensure_running_timer_synced(context.bot, chat_id, current_data)
                if current_remaining is None:
                    current_remaining = AUTO_SHUTDOWN_SECONDS

                new_remaining = current_remaining + (delta_hours * 3600)
                if new_remaining <= 0:
                    info_timer = build_timer_info_text(current_remaining, title="Auto-apagado actual")
                    await query.edit_message_text(
                        f"⚠️ No se pueden restar *{abs(delta_hours)} horas* porque superan el tiempo restante de la sesión.{info_timer}\n\n"
                        f"Elige otra opción o usa *Apagar (Shutdown)* en el panel principal si quieres apagarla ahora.",
                        reply_markup=get_time_menu_keyboard(),
                        parse_mode="Markdown"
                    )
                else:
                    starter = vm_started_by or "Otro usuario / Externo"
                    schedule_auto_shutdown(
                        context.bot,
                        chat_id,
                        user_name=starter,
                        duration_seconds=new_remaining
                    )
                    delta_str = f"+{delta_hours} horas" if delta_hours > 0 else f"{delta_hours} horas"
                    info_timer = build_timer_info_text(new_remaining, title="Nuevo auto-apagado programado")
                    await query.edit_message_text(
                        f"⏱ Tiempo de sesión modificado (*{delta_str}*) por *{clean_user_display}*.{info_timer}",
                        reply_markup=get_main_keyboard(is_running=True),
                        parse_mode="Markdown"
                    )

        # 2d. Volver al panel principal desde submenús
        elif action == "main_menu":
            await query.edit_message_text(
                f"Panel de control - VM {VM_ID} (Límite base: {MAX_HOURS_ON}h):",
                reply_markup=get_main_keyboard(is_running=vm_running)
            )

        # 3. Pausar / Suspender la VM
        elif action == "suspend_vm":
            if raw_status == "stopped":
                await query.edit_message_text(
                    f"⚠️ La VM {VM_ID} ya está apagada (no se puede pausar).",
                    reply_markup=get_main_keyboard(is_running=False)
                )
            elif qmp_status == "paused":
                await query.edit_message_text(
                    f"⚠️ La VM {VM_ID} ya se encuentra en pausa.",
                    reply_markup=get_main_keyboard(is_running=False)
                )
            else:
                vm_api.status.suspend.post()
                cancel_auto_shutdown()
                await query.edit_message_text(
                    f"⏸ Solicitud de *pausa/suspensión* enviada para la VM {VM_ID}.",
                    reply_markup=get_main_keyboard(is_running=False),
                    parse_mode="Markdown"
                )

        # 4. Apagar limpiamente la VM
        elif action == "stop_vm":
            if raw_status == "stopped":
                await query.edit_message_text(
                    f"⚠️ La VM {VM_ID} ya se encuentra apagada.",
                    reply_markup=get_main_keyboard(is_running=False)
                )
            else:
                vm_api.status.shutdown.post()
                cancel_auto_shutdown()
                await query.edit_message_text(
                    f"⏹ Solicitud de *apagado limpio* enviada para la VM {VM_ID}.",
                    reply_markup=get_main_keyboard(is_running=False),
                    parse_mode="Markdown"
                )

    except BadRequest as e:
        # Telegram lanza esta excepción si el usuario pulsa repetidamente y el texto no cambia
        if "Message is not modified" in str(e):
            pass
        else:
            logging.error(f"Error de Telegram en botón: {e}")
            try:
                await query.edit_message_text(f"❌ Error de Telegram: `{e}`", parse_mode="Markdown")
            except Exception:
                pass
    except Exception as e:
        logging.error(f"Error gestionando la VM: {e}")
        try:
            await query.edit_message_text(f"❌ Error al ejecutar la acción: `{e}`", parse_mode="Markdown")
        except Exception:
            pass

# ------------------------------------------------------------------------------
# PUNTO DE ENTRADA PRINCIPAL
# ------------------------------------------------------------------------------
if __name__ == "__main__":
    # Verificar que los secretos y configuración obligatorios estén presentes
    try:
        validate_config()
    except ValueError as config_error:
        logging.error(str(config_error))
        sys.exit(1)

    # Construcción de la aplicación de Telegram con el token
    app = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).build()

    # Registro de comandos de chat
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("vm", start))

    # Registro del gestor de clics en botones interactivos
    app.add_handler(CallbackQueryHandler(button_handler))

    # Carga preliminar de la lista de usuarios autorizados
    initial_users = load_allowed_users()
    print(f"Bot en ejecución... Auto-apagado base configurado a {MAX_HOURS_ON}h.")
    print(f"Usuarios autorizados cargados: {len(initial_users)}")

    # Inicia el bucle de escucha de mensajes (polling)
    app.run_polling()