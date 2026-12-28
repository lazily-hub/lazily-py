"""Batch boundary — coalesce cell writes into one invalidation pass.

The Python counterpart of ``lazily-spec/docs/reactive-graph.md`` § "API surface"
(``batch(run)``) and the coalesced-frontier invariant. ``batch`` coalesces
several cell updates into one invalidation + effect flush: writes inside the
batch set the cell value but defer the ``touch()`` (the subscriber notification)
to the outermost boundary, so a dependent reached through many changed cells in
one batch appears at most once per batch.

This is the top-level batch primitive (the single-threaded coalescing boundary).
The lock-serialized counterpart that also linearizes concurrent writers lives
at :class:`lazily.thread_safe.ThreadSafeContext.batch`; a singleton ``batch``
(idempotent with a plain ``Cell.set``) is the refinement.

:func:`notify_change` is the hook :class:`lazily.cell.Cell` calls on a value
change. Outside a batch it touches immediately; inside a batch it queues the
cell for the coalesced flush.
"""

from __future__ import annotations


__all__ = ["batch", "batch_context", "in_batch", "notify_change"]

from contextlib import contextmanager
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from collections.abc import Callable

    from .cell import Cell


# Single-threaded batch state. The plain ``batch()`` boundary is not a
# concurrency surface (``ThreadSafeContext`` owns its own lock/depth and does
# not touch this module state), so plain module globals are sufficient and far
# cheaper than ``threading.local`` + ``getattr``/``hasattr`` on the hot path.
_depth: int = 0
_pending_cells: set = set()
_pending_effects: set = set()
# Whether the outermost boundary is rerunning effects. What an effect writes then
# takes effect at once, as it does outside a batch.
_flushing: bool = False


def in_batch() -> bool:
    """Whether the calling thread is currently inside a :func:`batch` boundary."""
    return _depth > 0


def notify_change(cell: Cell[Any]) -> None:
    """Coalesce-aware change notification for :class:`~lazily.cell.Cell`.

    Outside a batch, touch the cell immediately (subscribers fire at once). Inside
    a batch, queue the cell for one coalesced ``touch()`` at the outermost
    boundary — so multiple writes to the same cell (or to cells sharing a
    dependent) produce a single invalidation wave per batch.
    """
    if _depth > (1 if _flushing else 0):
        _pending_cells.add(cell)
    else:
        cell.touch()


def batch[R](run: Callable[[], R]) -> R:
    """Run ``run``, queuing cell writes, then at the outermost boundary flush
    one coalesced invalidation pass.

    A singleton batch (one write) is observationally identical to a plain
    ``Cell.set``: the cell's ``!=`` (PartialEq) guard applies, and the flush
    touches each changed cell exactly once. Nested ``batch`` calls only flush at
    the outermost boundary.
    """
    global _depth
    _depth += 1
    try:
        return run()
    finally:
        # Flush while still inside the batch boundary (depth > 0) so that
        # ``in_batch()`` is True during the invalidation pass and effects queue
        # for the coalesced Phase-2 flush instead of rerunning inline.
        try:
            _leave()
        finally:
            _depth -= 1


@contextmanager
def batch_context():
    """Context-manager form of :func:`batch`::

    with batch_context():
        name.value = "x"
        count.value = 2
    # one coalesced invalidation wave fires here
    """
    global _depth
    _depth += 1
    try:
        yield
    finally:
        try:
            _leave()
        finally:
            _depth -= 1


def enqueue_effect(eff: Any) -> None:
    """Queue an :class:`~lazily.effect.Effect` rerun for the batch flush.

    Called by ``Effect._invalidate`` when inside a batch. Each effect is
    deduplicated by identity, so the coalesced flush reruns it at most once per
    batch — the "a dependent reached through many changed cells in one batch
    appears at most once" invariant.
    """
    _pending_effects.add(eff)


def _leave() -> None:
    """Flush at the end of the outermost boundary.

    A batch that an effect opens during the flush invalidates at its own end; the
    effects it reaches join the ones the outermost boundary is still running.
    """
    if _depth == 1:
        _flush()
    elif _flushing and _depth == 2:
        _touch_pending_cells()


def _touch_pending_cells() -> None:
    """One coalesced invalidation pass: touch each changed cell exactly once."""
    global _pending_cells
    from .slot import _resume_drain, _suspend_drain

    # Suspend the drain so every changed cell pushes its downstream into the
    # work-stack, then resume to run a single iterative DFS wave with the visited
    # guard — shared dependents are invalidated exactly once (mirrors lazily-rs
    # ``flush_batched_invalidations`` / ``mark_frontier_locked``).
    pending_cells = _pending_cells
    _pending_cells = set()
    _suspend_drain()
    try:
        for cell in pending_cells:
            cell.touch()
    finally:
        _resume_drain()


def _flush() -> None:
    """The coalesced frontier: touch each changed cell exactly once, then rerun
    the queued effects until none is left."""
    global _flushing
    _touch_pending_cells()
    # Effects queued by the pass above are deduplicated by identity. A rerun can
    # queue more of them: an eager computed that changed queues the effects and
    # eager computeds that read it. If one raises, the rest stay queued.
    _flushing = True
    try:
        while _pending_effects:
            _pending_effects.pop()._batch_rerun()
    finally:
        _flushing = False
