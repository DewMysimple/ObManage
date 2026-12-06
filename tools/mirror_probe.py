"""Opt-in, anonymous suboperation diagnostics for a single isolated benchmark child.

The same adapters measure historical revisions. Timings include nested calls and
parallel worker time. Thread-local aggregates are merged after the worker pools join.
"""
from __future__ import annotations

import os
import threading
import time
from collections import defaultdict
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from functools import wraps
from unittest.mock import patch


@contextmanager
def probe(metrics, source, target, changed):
    from obmanage import content_evidence, engine, paths
    from obmanage.scanning import metrics as scanning
    from obmanage.source_recheck import FileContentLeases, MirrorContentCache
    from obmanage.store import BaselineStore

    local = threading.local()
    workers = []
    lock = threading.Lock()
    side = ContextVar("mirror_probe_side", default="both")
    section = ContextVar("mirror_probe_section", default="preview")
    waiting = ContextVar("mirror_probe_future", default=None)
    observer_sides = {}
    roots = [(str(path).casefold().rstrip("\\/"), label) for label, path in (("source", source), ("target", target))]

    def endpoint(path):
        path = str(path).removeprefix("\\\\?\\").casefold()
        for root, label in roots:
            if path == root or path.startswith(root + os.sep):
                return label
        return "other"

    def record(operation, duration, units=0, label=None):
        if not hasattr(local, "rows"):
            local.rows = defaultdict(lambda: [0, 0, 0])
            with lock:
                workers.append(local.rows)
        scopes = scanning._SCOPES.get()
        phase = next((s for s in reversed(scopes) if s in
                      ("execute_preflight", "post_delete_revalidation", "delete_stage", "final_barrier",
                       "copy_pipeline", "postwrite_recheck")), section.get())
        values = local.rows[(phase, label or side.get(), operation)]
        values[0] += 1
        values[1] += duration
        values[2] += units

    with ExitStack() as patches:
        def install(owner, name, handler):
            original = getattr(owner, name)
            @wraps(original)
            def instrument(*args, **kwargs):
                return handler(original, args, kwargs)
            patches.enter_context(patch.object(owner, name, instrument))

        def timed(name, *, endpoint_of=None, result_of=None):
            def call(original, args, kwargs):
                label = endpoint_of(args) if endpoint_of else side.get()
                start = time.perf_counter_ns()
                with side.set(label):
                    try:
                        value = original(*args, **kwargs)
                    except BaseException:
                        record(name + ".error", time.perf_counter_ns() - start)
                        raise
                    elapsed = time.perf_counter_ns() - start
                    suffix, units = result_of(args, kwargs, value) if result_of else ("", 0)
                    record(name + suffix, elapsed, units)
                    return value
            return call

        for name in ("validate_roots", "revalidate_roots"):
            install(engine, name, timed(name))
        def final_view(original, args, kwargs):
            with section.set("final_result"):
                return timed("build_verified_view")(original, args, kwargs)
        install(engine, "_verified_mirror_view", final_view)
        install(engine, "_require_current_source", timed("source_barrier", endpoint_of=lambda a: "source",
                                                        result_of=lambda a, k, v: ("", len(a[0].context["source_entries"]))))
        install(paths, "volume_identity", timed("volume_identity", endpoint_of=lambda a: endpoint(a[0])))
        install(engine.SyncEngine, "_verify_target", timed("final_target_inventory_and_content",
                                                          endpoint_of=lambda a: "target",
                                                          result_of=lambda a, k, v: ("", len(a[2]))))
        install(engine, "_scan", timed("enumerate", endpoint_of=lambda a: endpoint(a[0]),
                                      result_of=lambda a, k, v: ("", sum(map(len, v)))))
        install(engine, "scandir", timed("open_directory"))
        install(engine, "_check_inventory", timed("inventory_content", endpoint_of=lambda a: a[1],
                                                  result_of=lambda a, k, v: ("", len(a[3]))))
        install(engine, "_parallel_versions", timed("version_batch", endpoint_of=lambda a: a[1],
                                                    result_of=lambda a, k, v: ("", len(v))))
        def version(original, args, kwargs):
            if not args[2].lower().endswith(":ntfs"):
                return original(*args, **kwargs)
            name = "version_hint" if kwargs["attributes_only"] else "version_strict"
            return timed(name, endpoint_of=lambda a: endpoint(a[0]),
                         result_of=lambda a, k, v: (".valid" if v is not None else ".unavailable", 0))(original, args, kwargs)
        install(content_evidence, "_file_version", version)
        install(content_evidence, "_reviewed_fd", timed("reviewed_open", endpoint_of=lambda a: endpoint(a[0])))
        def retention_result(args, kwargs, value):
            return (".yes" if value is True else ".no" if value is False else "", 0)
        for name in ("observe_attachments", "retained"):
            install(engine._PreviewHistory, name, timed(name, endpoint_of=lambda a: a[0].portable,
                                                        result_of=retention_result))
        install(engine._PreviewHistory, "uses_baseline", timed("uses_baseline", result_of=retention_result))

        def bind_observers(original, args, kwargs):
            result = original(*args, **kwargs)
            for label, observer in args[1]["content_observers"].items():
                observer_sides[observer] = label
            return result
        install(MirrorContentCache, "bind", bind_observers)
        def identify_observer(args, pos):
            label = endpoint(args[pos])
            observer_sides[args[0]] = label
            return label
        install(FileContentLeases, "watch_files", timed("watch_files", endpoint_of=lambda a: identify_observer(a, 1)))
        def lease_result(args, kwargs, result):
            observer, relative = args[:2]
            if result:
                return ".hit", 0
            grant = observer.leases.get(relative)
            if observer.cache.disabled:
                return ".disabled", 0
            if grant is None:
                return ".no_grant", 0
            if getattr(grant, "handle", None) is None:
                return ".closed", 0
            if len(args) == 3 and isinstance(args[2], dict):
                known = observer.digests.get(relative)
                if known is None:
                    return ".no_digest", 0
                if known[0] != args[2]:
                    return ".snapshot_changed", 0
            return ".interrupted", 0
        install(FileContentLeases, "watch_file", timed("watch_file", endpoint_of=lambda a: identify_observer(a, 2),
                                                      result_of=lease_result))
        for name in ("digest", "evidence", "intact"):
            if hasattr(FileContentLeases, name):
                install(FileContentLeases, name, timed(name, endpoint_of=lambda a: observer_sides.get(a[0], side.get()),
                                                      result_of=lease_result))
        install(FileContentLeases, "_acquire", timed("watch_batch", endpoint_of=lambda a: endpoint(a[1][0][1]),
                                                    result_of=lambda a, k, v: ("", len(a[1]))))
        install(engine, "_verify_reviewed_target", timed("destructive_target_check", endpoint_of=lambda a: "target"))
        def hash_file(original, args, kwargs):
            path, state, _, _, name = args[:5]
            category = "note" if name.lower().endswith(".md") else "attachment"
            role = "change" if os.path.normcase(name) in changed else "untouched"
            if os.path.basename(path).startswith(".obmanage-"):
                role = "stage"
            return timed("hash." + category + "." + role, endpoint_of=lambda a: endpoint(path),
                         result_of=lambda a, k, v: ("", state["size"]))(original, args, kwargs)
        install(engine, "_hash_file", hash_file)
        queue = engine._ContentReadAhead
        for name in ("fill", "_read"):
            install(queue, name, timed("prefetch" + name, endpoint_of=lambda a: a[0].side,
                                       result_of=lambda a, k, v: ("", a[2]["size"] if len(a) > 2 else 0)))
        def take(original, args, kwargs):
            batch = args[0]
            job = batch.pending.get(args[1])
            future = job[0] if job else None
            if future is None:
                state = "outside_queue" if batch.pending else "empty"
            else:
                state = "ready" if future.done() else "unfinished"
            with waiting.set(future):
                return timed("take." + state, endpoint_of=lambda a: batch.side,
                             result_of=lambda a, k, v: (".usable" if v is not None else ".miss", 0))(original, args, kwargs)
        install(queue, "take", take)
        def wait_result(original, args, kwargs):
            if args[0] is not waiting.get():
                return original(*args, **kwargs)
            return timed("future.ready" if args[0].done() else "future.wait")(original, args, kwargs)
        install(Future, "result", wait_result)
        def open_db(original, args, kwargs):
            result = original(*args, **kwargs)
            def trace(sql):
                operation = sql.lstrip().partition(" ")[0].upper()
                if operation in {"BEGIN", "SELECT", "INSERT", "DELETE", "UPDATE", "COMMIT", "ROLLBACK", "PRAGMA"}:
                    record("sql." + operation, 0)
            args[0].connection.set_trace_callback(trace)
            return result
        install(BaselineStore, "__init__", open_db)
        for operation in ("records", "temps", "stage_records", "register_temp", "unregister_temp",
                          "finalize_copy", "forget_absent_temp", "invalidate", "reset_pair"):
            if hasattr(BaselineStore, operation):
                install(BaselineStore, operation, timed("store." + operation))
        try:
            from obmanage.sync_progress import SyncActivity
        except ImportError:
            pass
        else:
            install(SyncActivity, "report", timed("progress_snapshot"))
        try:
            yield
        finally:
            for rows in workers:
                for (phase, label, operation), (calls, ns, units) in rows.items():
                    prefix = ".".join((phase, label, operation))
                    metrics.add(prefix + ".calls", calls)
                    if units:
                        metrics.add(prefix + ".units", units)
                    metrics.elapsed(prefix, ns / 1e9)
