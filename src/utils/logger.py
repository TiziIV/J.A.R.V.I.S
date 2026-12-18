"""
Módulo de registro y logging centralizado de J.A.R.V.I.S.

Configura el logger del sistema con salida dual (archivo de registro 'jarvis_system.log' en la raíz
y consola estándar). Resuelve la ruta del archivo de log de forma absoluta al mismo nivel que 'main.py'
y fuerza la codificación UTF-8 para garantizar la compatibilidad con tildes y caracteres especiales en Windows.
"""

import logging
import os
import sys
from typing import Any, Optional, Union

# Determinamos la ruta absoluta a la raíz del proyecto (donde reside main.py).
# ¿Por qué se hace así?
# - Si la aplicación está empaquetada con PyInstaller, sys.executable apunta a la carpeta de ejecución.
# - En modo desarrollo normal, este archivo está en <RAIZ>/src/utils/logger.py, por lo que retroceder
#   dos niveles (con '..', '..') nos sitúa de manera exacta e invariable en la raíz del proyecto.
if getattr(sys, "frozen", False):
    PROJECT_ROOT: str = os.path.dirname(os.path.abspath(sys.executable))
else:
    _CURRENT_FILE_DIR: str = os.path.dirname(os.path.abspath(__file__))
    PROJECT_ROOT: str = os.path.abspath(os.path.join(_CURRENT_FILE_DIR, "..", ".."))

# Ruta absoluta estricta del archivo de registro al mismo nivel que main.py
LOG_FILE_PATH: str = os.path.abspath(os.path.join(PROJECT_ROOT, "jarvis_system.log"))

STANDARD_LOG_FORMAT: str = "%(asctime)s - [%(levelname)s] - %(message)s"
STANDARD_LOG_DATEFMT: str = "%Y-%m-%d %H:%M:%S"
_UNSET_STREAM: Any = object()


def build_standard_formatter() -> logging.Formatter:
    """Construye el formateador estándar UTF-8 utilizado por J.A.R.V.I.S."""
    return logging.Formatter(fmt=STANDARD_LOG_FORMAT, datefmt=STANDARD_LOG_DATEFMT)


def create_file_handler(
    log_file: Union[str, os.PathLike[str]],
    *,
    level: int = logging.INFO,
    encoding: str = "utf-8",
    delay: bool = True,
) -> logging.FileHandler:
    """Crea un `FileHandler` UTF-8 con formato estándar y apertura diferida (`delay=True`).

    Usar `delay=True` evita abrir el archivo en disco durante la mera importación del módulo:
    el archivo se abre únicamente cuando se emite el primer registro real, preservando el
    comportamiento productivo y facilitando el aislamiento en pruebas antes de emitir logs.
    """
    target_path = os.path.abspath(os.fspath(log_file))
    file_handler = logging.FileHandler(target_path, encoding=encoding, delay=delay)
    file_handler.setLevel(level)
    file_handler.setFormatter(build_standard_formatter())
    return file_handler


def setup_logger(
    name: str = "JARVIS",
    *,
    log_file: Optional[Union[str, os.PathLike[str]]] = None,
    stream: Any = _UNSET_STREAM,
    level: int = logging.INFO,
    propagate: bool = False,
    replace_handlers: bool = False,
    delay: bool = True,
) -> logging.Logger:
    """
    Configura y retorna una instancia de Logger con manejador de archivo UTF-8 y consola.

    Args:
        name (str): Nombre identificador del logger.
        log_file (str | os.PathLike[str] | None): Ruta explícita opcional del archivo de log.
            Si es `None`, utiliza `LOG_FILE_PATH` (`jarvis_system.log` en la raíz del proyecto).
        stream (Any): Flujo de consola opcional (`sys.stdout` por defecto, `None` para omitir consola).
        level (int): Nivel mínimo de registro (`logging.INFO` por defecto).
        propagate (bool): Propaga o no al root logger (`False` por defecto para evitar duplicados).
        replace_handlers (bool): Si es `True`, limpia los handlers previos antes de reconfigurar.
        delay (bool): Retrasa la apertura física del archivo hasta el primer `emit()` (`True` por defecto).

    Returns:
        logging.Logger: Instancia del logger lista para escribir eventos.
    """
    custom_logger = logging.getLogger(name)
    custom_logger.setLevel(level)
    # Evitamos que los mensajes se propaguen al root logger y se impriman duplicados en consola
    custom_logger.propagate = propagate

    if replace_handlers:
        custom_logger.handlers.clear()

    # Evitamos duplicación de handlers si la función se invoca múltiples veces
    if not custom_logger.handlers:
        env_log_override = os.environ.get("JARVIS_LOG_FILE", "").strip()
        if log_file is not None:
            target_log_path = os.path.abspath(os.fspath(log_file))
        elif env_log_override:
            target_log_path = os.path.abspath(env_log_override)
        else:
            target_log_path = LOG_FILE_PATH

        # 1. FileHandler: escribe con codificación UTF-8 obligatoria para soportar tildes en Windows.
        file_handler = create_file_handler(
            target_log_path,
            level=level,
            encoding="utf-8",
            delay=delay,
        )
        custom_logger.addHandler(file_handler)

        # 2. StreamHandler: emite los mismos mensajes a la consola estándar si corresponde.
        target_stream = sys.stdout if stream is _UNSET_STREAM else stream
        if target_stream is not None:
            console_handler = logging.StreamHandler(target_stream)
            console_handler.setLevel(level)
            console_handler.setFormatter(build_standard_formatter())
            custom_logger.addHandler(console_handler)

    return custom_logger


# Instancia singleton preconfigurada para importación directa en otros módulos:
# Uso: from src.utils.logger import logger
logger: logging.Logger = setup_logger("JARVIS")

