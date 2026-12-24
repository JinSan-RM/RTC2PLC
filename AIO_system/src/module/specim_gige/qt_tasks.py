from __future__ import annotations

from dataclasses import dataclass
import threading
import traceback
from typing import Callable

try:
    from PySide6 import QtCore
except Exception as exc:  # noqa: BLE001
    QtCore = None  # type: ignore[assignment]
    _QT_IMPORT_ERROR = str(exc)
else:
    _QT_IMPORT_ERROR = None


TaskOperation = Callable[[threading.Event], object]


@dataclass(frozen=True, slots=True)
class TaskFailure:
    task_id: str
    error_type: str
    message: str
    traceback_text: str
    cancelled: bool = False
    exception: BaseException | None = None


if QtCore is not None:

    class _TaskSignals(QtCore.QObject):
        succeeded = QtCore.Signal(str, object)
        failed = QtCore.Signal(str, object)
        finished = QtCore.Signal(str)


    class _TaskRunnable(QtCore.QRunnable):
        def __init__(
            self,
            *,
            task_id: str,
            operation: TaskOperation,
            cancel_event: threading.Event,
            signals: _TaskSignals,
        ) -> None:
            super().__init__()
            self.setAutoDelete(True)
            self._task_id = task_id
            self._operation = operation
            self._cancel_event = cancel_event
            self._signals = signals

        @QtCore.Slot()
        def run(self) -> None:
            try:
                if self._cancel_event.is_set():
                    raise _TaskCancelled("task was cancelled before it started")
                result = self._operation(self._cancel_event)
                if self._cancel_event.is_set():
                    raise _TaskCancelled("task was cancelled before its result was published")
            except _TaskCancelled as exc:
                self._signals.failed.emit(
                    self._task_id,
                    TaskFailure(
                        task_id=self._task_id,
                        error_type=type(exc).__name__,
                        message=str(exc),
                        traceback_text="",
                        cancelled=True,
                        exception=exc,
                    ),
                )
            except Exception as exc:  # noqa: BLE001
                self._signals.failed.emit(
                    self._task_id,
                    TaskFailure(
                        task_id=self._task_id,
                        error_type=type(exc).__name__,
                        message=str(exc),
                        traceback_text="".join(
                            traceback.format_exception(type(exc), exc, exc.__traceback__)
                        ),
                        exception=exc,
                    ),
                )
            else:
                self._signals.succeeded.emit(self._task_id, result)
            finally:
                self._signals.finished.emit(self._task_id)


    class QtTaskRunner(QtCore.QObject):
        """Run blocking application services on QThreadPool and relay on the UI thread."""

        succeeded = QtCore.Signal(str, object)
        failed = QtCore.Signal(str, object)
        finished = QtCore.Signal(str)

        def __init__(
            self,
            *,
            thread_pool: QtCore.QThreadPool | None = None,
            parent: QtCore.QObject | None = None,
        ) -> None:
            super().__init__(parent)
            self._thread_pool = thread_pool or QtCore.QThreadPool.globalInstance()
            self._tasks: dict[str, tuple[threading.Event, _TaskSignals, _TaskRunnable]] = {}

        @property
        def active_task_ids(self) -> tuple[str, ...]:
            return tuple(self._tasks)

        def is_active(self, task_id: str) -> bool:
            return str(task_id) in self._tasks

        def submit(self, task_id: str, operation: TaskOperation) -> None:
            normalized = str(task_id).strip()
            if not normalized:
                raise ValueError("task_id must not be empty.")
            if normalized in self._tasks:
                raise RuntimeError(f"task is already active: {normalized}")
            if not callable(operation):
                raise TypeError("operation must be callable.")

            cancel_event = threading.Event()
            signals = _TaskSignals()
            runnable = _TaskRunnable(
                task_id=normalized,
                operation=operation,
                cancel_event=cancel_event,
                signals=signals,
            )
            connection = QtCore.Qt.ConnectionType.QueuedConnection
            signals.succeeded.connect(self._relay_success, connection)
            signals.failed.connect(self._relay_failure, connection)
            signals.finished.connect(self._relay_finished, connection)
            self._tasks[normalized] = (cancel_event, signals, runnable)
            self._thread_pool.start(runnable)

        def cancel(self, task_id: str) -> bool:
            entry = self._tasks.get(str(task_id))
            if entry is None:
                return False
            entry[0].set()
            return True

        def cancel_all(self) -> None:
            for cancel_event, _signals, _runnable in tuple(self._tasks.values()):
                cancel_event.set()

        def wait_for_done(self, timeout_ms: int = 1500) -> bool:
            return bool(self._thread_pool.waitForDone(max(0, int(timeout_ms))))

        @QtCore.Slot(str, object)
        def _relay_success(self, task_id: str, result: object) -> None:
            self.succeeded.emit(task_id, result)

        @QtCore.Slot(str, object)
        def _relay_failure(self, task_id: str, failure: object) -> None:
            self.failed.emit(task_id, failure)

        @QtCore.Slot(str)
        def _relay_finished(self, task_id: str) -> None:
            entry = self._tasks.pop(task_id, None)
            if entry is not None:
                entry[1].deleteLater()
            self.finished.emit(task_id)


else:

    class QtTaskRunner:  # pragma: no cover - exercised only without PySide6.
        def __init__(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
            raise RuntimeError(f"PySide6 is required for QtTaskRunner: {_QT_IMPORT_ERROR}")


class _TaskCancelled(RuntimeError):
    pass


__all__ = ["QtTaskRunner", "TaskFailure", "TaskOperation"]
