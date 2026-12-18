"""Utilidades compartidas de aislamiento de logging y protección de artefactos para pruebas.

Garantizan que las suites de pruebas:
- Redirijan el logger singleton `"JARVIS"` (y protejan el logger raíz más cualquier logger
  con nombre o heredado) hacia archivos temporales dentro del directorio de prueba.
- Nunca escriban en `jarvis_system.log` ni en otros logs/persistencias productivas.
- Cierren exclusivamente los handlers temporales creados por o durante la prueba, sin cerrar
  handlers previos pertenecientes a producción u otros componentes.
- Restauren de forma exacta `handlers`, `level`, `propagate`, `disabled` y `filters` incluso
  si ocurren excepciones en setup, ejecución o teardown.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import logging
import os
from pathlib import Path
from typing import Any, Iterable, Optional

from config.settings import BASE_DIR
from src.utils.logger import create_file_handler


PROTECTED_FILE_RELATIVE_PATHS: tuple[str, ...] = (
    ".env",
    "data/memory_store.json",
    "data/file_editor_audit.jsonl",
    "data/experiences.db",
    "data/goals",
    "data/transactions",
    "jarvis_system.log",
    "prompts_history.txt",
)


def snapshot_protected_paths(
    *,
    base_dir: Optional[Path | str] = None,
    relative_paths: Iterable[str] = PROTECTED_FILE_RELATIVE_PATHS,
) -> dict[str, tuple[bool, int, str]]:
    """Calcula `(exists, size_bytes, sha256_upper)` sobre rutas protegidas sin modificarlas."""
    resolved_base = Path(base_dir or BASE_DIR).resolve()
    snap: dict[str, tuple[bool, int, str]] = {}
    for rel in relative_paths:
        target = (resolved_base / rel).resolve()
        if not target.exists():
            snap[rel] = (False, 0, "")
            continue
        if target.is_file():
            raw = target.read_bytes()
            snap[rel] = (True, len(raw), hashlib.sha256(raw).hexdigest().upper())
            continue
        entries = sorted(p for p in target.rglob("*") if p.is_file())
        agg = hashlib.sha256()
        total_bytes = 0
        for item in entries:
            item_bytes = item.read_bytes()
            total_bytes += len(item_bytes)
            rel_item = item.relative_to(target).as_posix()
            item_digest = hashlib.sha256(item_bytes).hexdigest().upper()
            agg.update(f"{rel_item}:{len(item_bytes)}:{item_digest}\n".encode("utf-8"))
        snap[rel] = (True, total_bytes, agg.hexdigest().upper())
    return snap


@dataclass(frozen=True)
class _LoggerStateSnapshot:
    logger_obj: logging.Logger
    handlers: list[logging.Handler]
    level: int
    propagate: bool
    disabled: bool
    filters: list[Any]


def _is_path_inside_dir(candidate_path: str | Path, allowed_dir: Path) -> bool:
    """Devuelve `True` solo si `candidate_path` reside estrictamente dentro de `allowed_dir`."""
    try:
        Path(candidate_path).resolve().relative_to(allowed_dir.resolve())
        return True
    except (OSError, ValueError):
        return False


def _deduplicate_handlers(handlers: Iterable[logging.Handler]) -> list[logging.Handler]:
    """Preserva el orden eliminando referencias duplicadas al mismo handler."""
    seen_ids: set[int] = set()
    unique: list[logging.Handler] = []
    for handler in handlers:
        hid = id(handler)
        if hid not in seen_ids:
            seen_ids.add(hid)
            unique.append(handler)
    return unique


def _iter_active_loggers() -> list[tuple[str, logging.Logger]]:
    """Lista el logger raíz y todos los `logging.Logger` reales registrados en `loggerDict`."""
    items: list[tuple[str, logging.Logger]] = [("", logging.getLogger())]
    for name, maybe_logger in list(logging.Logger.manager.loggerDict.items()):
        if isinstance(maybe_logger, logging.Logger):
            items.append((name, maybe_logger))
    return items


class IsolatedLoggingContext:
    """Gestor de contexto que aísla todo el árbol `logging` hacia un archivo temporal."""

    def __init__(
        self,
        temp_dir: Path | str,
        *,
        log_filename: str = "isolated_jarvis_system.log",
        target_logger_name: str = "JARVIS",
        level: int = logging.INFO,
        keep_non_file_handlers: bool = True,
        attach_null_handler_to_root: bool = True,
        delay: bool = False,
    ) -> None:
        self.temp_dir: Path = Path(temp_dir).resolve()
        self.log_file: Path = (self.temp_dir / log_filename).resolve()
        self.target_logger_name: str = target_logger_name
        self.level: int = level
        self.keep_non_file_handlers: bool = keep_non_file_handlers
        self.attach_null_handler_to_root: bool = attach_null_handler_to_root
        self.delay: bool = delay

        self._snapshots: dict[str, _LoggerStateSnapshot] = {}
        self._initial_logger_names: set[str] = set()
        self._preexisting_handler_ids: set[int] = set()
        self._created_handlers: list[logging.Handler] = []
        self._isolated_file_handler: Optional[logging.FileHandler] = None
        self._previous_env_log_file: Optional[str] = None
        self._entered: bool = False

    @property
    def isolated_file_handler(self) -> Optional[logging.FileHandler]:
        """Retorna el `FileHandler` temporal creado para esta sesión aislada."""
        return self._isolated_file_handler

    def __enter__(self) -> "IsolatedLoggingContext":
        if self._entered:
            raise RuntimeError("IsolatedLoggingContext no admite reentrada sobre la misma instancia.")

        self.temp_dir.mkdir(parents=True, exist_ok=True)
        # Aseguramos existencia en `loggerDict` del logger objetivo antes del snapshot para
        # registrar su estado inicial real (incluso si aún tenía `handlers == []`).
        _ = logging.getLogger(self.target_logger_name)

        self._initial_logger_names = set(logging.Logger.manager.loggerDict.keys())
        self._snapshots.clear()
        self._preexisting_handler_ids.clear()
        self._created_handlers.clear()

        for name, lg in _iter_active_loggers():
            saved_handlers = list(lg.handlers)
            for h in saved_handlers:
                self._preexisting_handler_ids.add(id(h))
            self._snapshots[name] = _LoggerStateSnapshot(
                logger_obj=lg,
                handlers=saved_handlers,
                level=lg.level,
                propagate=lg.propagate,
                disabled=lg.disabled,
                filters=list(lg.filters),
            )

        self._entered = True
        self._previous_env_log_file = os.environ.get("JARVIS_LOG_FILE")
        os.environ["JARVIS_LOG_FILE"] = str(self.log_file)
        try:
            iso_handler = create_file_handler(
                self.log_file,
                level=self.level,
                encoding="utf-8",
                delay=self.delay,
            )
            self._isolated_file_handler = iso_handler
            self._created_handlers.append(iso_handler)

            for name, snap in self._snapshots.items():
                lg = snap.logger_obj
                safe_handlers: list[logging.Handler] = []
                for h in snap.handlers:
                    if isinstance(h, logging.FileHandler):
                        base_fn = getattr(h, "baseFilename", "")
                        if base_fn and _is_path_inside_dir(base_fn, self.temp_dir):
                            safe_handlers.append(h)
                        # Cualquier FileHandler fuera de `self.temp_dir` se desacopla sin cerrarlo.
                        continue
                    if self.keep_non_file_handlers or name != self.target_logger_name:
                        safe_handlers.append(h)

                if name == self.target_logger_name:
                    safe_handlers.append(iso_handler)
                    lg.handlers = _deduplicate_handlers(safe_handlers)
                    lg.setLevel(self.level)
                    lg.propagate = False
                else:
                    if name == "" and not safe_handlers and self.attach_null_handler_to_root:
                        null_h = logging.NullHandler()
                        self._created_handlers.append(null_h)
                        safe_handlers.append(null_h)
                    lg.handlers = _deduplicate_handlers(safe_handlers)
        except BaseException:
            # Si falla el setup a mitad de camino, revertimos de inmediato sin dejar fugas.
            self.__exit__(None, None, None)
            raise

        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if not self._entered:
            return

        cleanup_errors: list[BaseException] = []

        # 1. Identificar todos los handlers temporales (creados por el contexto o añadidos durante la prueba).
        handlers_to_close: list[logging.Handler] = list(self._created_handlers)
        for _name, lg in _iter_active_loggers():
            for h in list(lg.handlers):
                if id(h) not in self._preexisting_handler_ids:
                    if isinstance(h, logging.FileHandler) or h in self._created_handlers:
                        handlers_to_close.append(h)

        # 2. Restaurar primero las referencias originales en todos los loggers conocidos y limpiar los nuevos.
        for name, snap in self._snapshots.items():
            lg = snap.logger_obj
            try:
                lg.handlers = list(snap.handlers)
                lg.setLevel(snap.level)
                lg.propagate = snap.propagate
                lg.disabled = snap.disabled
                lg.filters = list(snap.filters)
            except BaseException as err:
                cleanup_errors.append(err)

        for name, maybe_logger in list(logging.Logger.manager.loggerDict.items()):
            if name not in self._snapshots and isinstance(maybe_logger, logging.Logger):
                try:
                    maybe_logger.handlers.clear()
                    maybe_logger.filters.clear()
                    maybe_logger.setLevel(logging.NOTSET)
                    maybe_logger.propagate = True
                    maybe_logger.disabled = False
                except BaseException as err:
                    cleanup_errors.append(err)

        # 3. Vaciar y cerrar únicamente los handlers temporales (nunca los preexistentes).
        seen_close_ids: set[int] = set()
        for h in handlers_to_close:
            hid = id(h)
            if hid in seen_close_ids or hid in self._preexisting_handler_ids:
                continue
            seen_close_ids.add(hid)
            try:
                h.flush()
            except BaseException as err:
                cleanup_errors.append(err)
            try:
                h.close()
            except BaseException as err:
                cleanup_errors.append(err)

        self._created_handlers.clear()
        self._snapshots.clear()
        self._initial_logger_names.clear()
        self._preexisting_handler_ids.clear()
        if self._previous_env_log_file is None:
            os.environ.pop("JARVIS_LOG_FILE", None)
        else:
            os.environ["JARVIS_LOG_FILE"] = self._previous_env_log_file
        self._previous_env_log_file = None
        self._entered = False

        if exc_type is None and cleanup_errors:
            raise cleanup_errors[0]
