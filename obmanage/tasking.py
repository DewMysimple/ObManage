"""One-at-a-time background task plumbing shared by feature pages."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QPlainTextEdit, QVBoxLayout

from .models import Progress, SyncCancelled, SyncStage
from .scanning.metrics import current, scan_task, outcome


FeatureOperation = Callable[[threading.Event, Callable[[Progress], None]], Any]


@dataclass(frozen=True)
class TaskConfirmation:
    title: str
    summary: str
    details: str = ""
    approve_text: str = "确认同步"
    payload: Any = None
    initial_selection: frozenset[str] | None = None


class PendingConfirmation:
    def __init__(self, prompt: TaskConfirmation) -> None:
        self.prompt = prompt
        self._answered = threading.Event()
        self._approved = False

    def resolve(self, approved: bool | frozenset[str]) -> None:
        if not self._answered.is_set():
            self._approved = approved
            self._answered.set()


class ConfirmationExchange:
    """Keep one worker and its cancellation context while the GUI decides."""

    def __init__(self, notify, cancel_event: threading.Event) -> None:
        self._notify = notify
        self._cancel = cancel_event

    def ask(self, prompt: TaskConfirmation) -> bool | frozenset[str]:
        if self._cancel.is_set():
            return False
        pending = PendingConfirmation(prompt)
        self._notify(pending)
        while not pending._answered.wait(0.05):
            if self._cancel.is_set():
                return False
        return False if self._cancel.is_set() else pending._approved


@dataclass(frozen=True)
class ConfirmableOperation:
    run: Callable[[threading.Event, Callable[[Progress], None],
                   Callable[[TaskConfirmation], bool | frozenset[str]]], Any]


class ConfirmationDialog(QDialog):
    def __init__(self, prompt: TaskConfirmation, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(prompt.title)
        self.review = None
        layout = QVBoxLayout(self)
        summary = QLabel(prompt.summary)
        self.summary = summary
        summary.setWordWrap(True)
        layout.addWidget(summary)
        if prompt.details:
            details = QPlainTextEdit(prompt.details, readOnly=True)
            self.details = details
            details.setAccessibleName("同步目标与范围")
            layout.addWidget(details)
        buttons = QDialogButtonBox()
        approve = buttons.addButton(prompt.approve_text, QDialogButtonBox.ButtonRole.AcceptRole)
        self.approve = approve
        reject = buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        approve.setAutoDefault(False)
        reject.setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.resize(620, 340 if prompt.details else 170)

    def add_review(self, review, update):
        self.review = review
        if hasattr(self, "details"):
            self.details.setMaximumHeight(82)
        self.layout().insertWidget(self.layout().count() - 1, review, 1)
        review.selection_changed.connect(update)
        update()
        self.resize(720, 475)

    def decision(self):
        if self.review is None:
            return True
        return self.review.selection


class MirrorProgressRelay(QObject):
    """At most one GUI wakeup and one latest snapshot, even while the UI is busy."""

    wake = Signal()
    delivered = Signal(object)

    def __init__(self, worker):
        super().__init__(worker)
        self.delivered.connect(worker.progress)
        self.lock = threading.Lock()
        self.latest = None
        self.latest_metrics = None
        self.queued = self.cooling = False
        self.group = None
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(100)
        self.timer.timeout.connect(self.drain)
        self.wake.connect(self.drain)

    def offer(self, event):
        # A tiny file can rotate through all three transfer steps in microseconds.
        metrics = current()
        measured = metrics is not None and "gui_progress" in metrics.detail_phases
        if measured:
            started = time.perf_counter()
        group = ("transfer" if event.stage in (SyncStage.COPY, SyncStage.VERIFY, SyncStage.PUBLISH)
                 else (event.stage, event.side))
        with self.lock:
            if measured:
                metrics.add("gui_offered")
                if self.latest is not None:
                    metrics.add("gui_merged")
            self.latest = event
            self.latest_metrics = metrics if measured else None
            urgent = self.group != group or event.phase in ("done", "error", "cancelled")
            self.group = group
            wake = not self.queued and (not self.cooling or urgent)
            if wake:
                self.queued = True
        if measured:
            metrics.elapsed("gui_offer", time.perf_counter() - started)
        if wake:
            self.wake.emit()

    @Slot()
    def drain(self):
        with self.lock:
            event, self.latest = self.latest, None
            metrics, self.latest_metrics = self.latest_metrics, None
            self.queued = False
            self.cooling = event is not None
        if event is not None:
            # A fast file followed by a blocking OS call still has a trailing refresh.
            self.timer.start()
            if metrics is not None:
                started = time.perf_counter()
                metrics.add("gui_delivered")
            self.delivered.emit(event)
            if metrics is not None:
                metrics.elapsed("gui_delivery", time.perf_counter() - started)


class FeatureWorker(QThread):
    """Run a feature service off the GUI thread and retain QThread ownership rules."""

    progress = Signal(object)
    completed = Signal(object)
    confirmation_requested = Signal(object)

    def __init__(self, operation: FeatureOperation | ConfirmableOperation, *, cancellable=True) -> None:
        super().__init__()
        self.operation = operation
        self.cancel_event = threading.Event()
        self.confirmation_exchange = (
            ConfirmationExchange(self.confirmation_requested.emit, self.cancel_event)
            if isinstance(operation, ConfirmableOperation) else None
        )
        self.cancellable = cancellable
        self._cancel_requested_at = None
        self._last_progress: float | None = None
        self._last_phase = ""
        self._mirror_progress = MirrorProgressRelay(self)

    def request_cancel(self) -> None:
        if self._cancel_requested_at is None:
            self._cancel_requested_at = time.perf_counter()
        self.cancel_event.set()

    def _progress(self, event: Progress) -> None:
        if getattr(event, "activity", None) is not None:
            self._mirror_progress.offer(event)
            return
        now = time.monotonic()
        immediate = event.phase in {
            "done", "error", "closing-sessions", "final-analysis", "recovering-deployment", "restoring-sessions",
            "deletion-log",
        }
        # Phase changes can occur several times per tiny copied file
        # (copy/verify/copied).  Treat the event stream as one visual timeline
        # and coalesce it by time; otherwise phase transitions bypass the
        # throttle and flood the GUI queue. Terminal state is never delayed.
        if immediate or self._last_progress is None or now - self._last_progress >= 0.10:
            self._last_progress = now
            self._last_phase = event.phase
            self.progress.emit(event)

    @Slot()
    @scan_task("management_task")
    def run(self) -> None:
        metrics = current()
        if metrics is not None:
            metrics.add("cancellable", int(self.cancellable))
        try:
            if self.confirmation_exchange is not None:
                value = self.operation.run(self.cancel_event, self._progress, self.confirmation_exchange.ask)
            else:
                value = self.operation(self.cancel_event, self._progress)
            self.completed.emit(("ok", value))
        except SyncCancelled:
            outcome("cancelled")
            self.completed.emit(("cancelled", None))
        except Exception as exc:
            outcome("failed")
            self.completed.emit(("error", f"{type(exc).__name__}: {exc}"))
        finally:
            if metrics is not None and self._cancel_requested_at is not None:
                metrics.elapsed("cancel_latency", time.perf_counter() - self._cancel_requested_at)
