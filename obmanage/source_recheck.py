"""Windows read-cache oplocks for mirror inventories and verified file contents."""
from __future__ import annotations

import ctypes
import heapq
import os
import struct
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes as w

from .content_evidence import FileEvidence, READ_CONTENT_ACCESS, REVIEW_METADATA_ACCESS, journal_generation
from .paths import identity, native
from .scanning.metrics import count


# Bound outstanding oplock requests per observer. Untracked entries are checked directly.
_HANDLE_LIMIT = 32768


class _Overlapped(ctypes.Structure):
    _fields_ = (("internal", ctypes.c_size_t), ("internal_high", ctypes.c_size_t),
                ("offset", w.DWORD), ("offset_high", w.DWORD), ("event", w.HANDLE))


class _OplockRequest(ctypes.Structure):
    _fields_ = (("version", w.WORD), ("length", w.WORD),
                ("level", w.DWORD), ("flags", w.DWORD))


class _OplockReply(ctypes.Structure):
    _fields_ = (("version", w.WORD), ("length", w.WORD), ("old_level", w.DWORD),
                ("new_level", w.DWORD), ("flags", w.DWORD), ("access", w.DWORD),
                ("share", w.WORD))


class _CreateFile2Parameters(ctypes.Structure):
    _fields_ = (("size", w.DWORD), ("attributes", w.DWORD), ("flags", w.DWORD),
                ("security_qos", w.DWORD), ("security", w.LPVOID), ("template", w.HANDLE))


class _ReadOplock(ctypes.Structure):
    # The kernel owns these buffers until the overlapped request completes.
    _fields_ = (("io", _Overlapped), ("output", _OplockReply))

    @property
    def intact(self):
        # An IOCP-only status block may still say PENDING until the collector
        # dequeues the break. The dedicated kernel event becomes signaled at I/O
        # completion. Hold the lock so its handle cannot be closed and recycled.
        with self.owner.lock:
            return self.handle is not None and self.owner.wait(self.io.event, 0) == 258


class _WindowsReadCache:
    """One completion packet per broken lease, even while thousands remain quiet."""

    def __init__(self, *, individual_files=False):
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)

        def bind(name, result, *arguments):
            function = getattr(kernel, name)
            function.argtypes = arguments
            function.restype = result
            return function

        self.create = bind("CreateFileW", w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD,
                           w.LPVOID, w.DWORD, w.DWORD, w.HANDLE)
        self.open_atomic = bind("CreateFile2", w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD,
                                w.DWORD, ctypes.POINTER(_CreateFile2Parameters))
        # OVERLAPPED | OPEN_REPARSE_POINT | OPEN_REQUIRING_OPLOCK
        self.file_parameters = _CreateFile2Parameters(ctypes.sizeof(_CreateFile2Parameters), 0, 0x40240000)
        self.control = bind("DeviceIoControl", w.BOOL, w.HANDLE, w.DWORD, w.LPVOID,
                            w.DWORD, w.LPVOID, w.DWORD, w.LPVOID, w.LPVOID)
        self.release = bind("CloseHandle", w.BOOL, w.HANDLE)
        self.create_event = bind("CreateEventW", w.HANDLE, w.LPVOID, w.BOOL, w.BOOL, w.LPCWSTR)
        self.wait = bind("WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
        self.notify = bind("FindFirstChangeNotificationW", w.HANDLE, w.LPCWSTR, w.BOOL, w.DWORD)
        self.close_notify = bind("FindCloseChangeNotification", w.BOOL, w.HANDLE)
        self.attach = bind("CreateIoCompletionPort", w.HANDLE, w.HANDLE, w.HANDLE,
                           ctypes.c_size_t, w.DWORD)
        self.receive = bind("GetQueuedCompletionStatus", w.BOOL, w.HANDLE, ctypes.POINTER(w.DWORD),
                            ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(w.LPVOID), w.DWORD)
        self.wake = bind("PostQueuedCompletionStatus", w.BOOL, w.HANDLE, w.DWORD, ctypes.c_size_t, w.LPVOID)
        self.port = self.attach(ctypes.c_void_p(-1), None, 0, 1)
        if not self.port:
            raise ctypes.WinError(ctypes.get_last_error())
        self.request = _OplockRequest(1, ctypes.sizeof(_OplockRequest), 3, 1)  # read + handle caching
        self.notification = None
        self.pending = {}
        self.granted = 0
        self.lock = threading.Lock()
        self.individual_files = individual_files
        self.closed = self.disabled = False
        self.worker = threading.Thread(target=self._serve_breaks, name="obmanage-oplocks", daemon=True)
        try:
            self.worker.start()
        except RuntimeError as exc:
            self.release(self.port)
            raise OSError("Cannot start file change tracking") from exc

    def _serve_breaks(self):
        size, key, address = w.DWORD(), ctypes.c_size_t(), w.LPVOID()
        while True:
            # A cancelled request still supplies its OVERLAPPED address. Its
            # buffers must stay alive until that completion packet is consumed.
            ok = self.receive(self.port, ctypes.byref(size), ctypes.byref(key),
                              ctypes.byref(address), 0xFFFFFFFF)
            with self.lock:
                lease = self.pending.pop(address.value, None)
                if lease is not None:
                    self._release_lease(lease)
                    self.release(lease.io.event)
                    if not self.individual_files and not lease.content and lease.output.flags & 1:
                        self._disable_locked()
                elif not ok:
                    self._disable_locked()
                if self.closed and not self.pending:
                    return

    def _release_lease(self, lease):
        if lease.handle is not None:
            self.release(lease.handle)
            lease.handle = None

    def _disable_locked(self):
        self.disabled = True
        for lease in self.pending.values():
            self._release_lease(lease)
        if self.notification is not None:
            self.close_notify(self.notification)
            self.notification = None

    def disable(self):
        """Surrender the device on a removal request. Future reads fall back immediately."""
        with self.lock:
            self._disable_locked()

    def watch_tree(self, root):
        handle = self.notify(native(root), True, 0x40 | 0x02)
        if handle == ctypes.c_void_p(-1).value:
            self.disable()
        else:
            self.notification = handle

    def tree_intact(self):
        with self.lock:
            return (not self.disabled and self.notification is not None
                    and self.wait(self.notification, 0) == 258)

    def watch(self, path, *, content=False, metadata_guard=False):
        if self.disabled:
            return None
        if content:
            # An advisory break can arrive *after* a buffered write returns.
            # Denying share-write makes a writer wait for the RH handle to be
            # released. Atomic open avoids sharing violations while arming it.
            # DELETE access also participates in Windows share checks. For an
            # untouched baseline this avoids opening file data (and on-access
            # scanning). OPEN_EXISTING with no delete disposition changes nothing.
            access = REVIEW_METADATA_ACCESS if metadata_guard else READ_CONTENT_ACCESS
            handle = self.open_atomic(native(path), access, 5, 3, ctypes.byref(self.file_parameters))
        else:
            handle = self.create(native(path), 0x80, 7, None, 3, 0x42200000, None)
        if handle == ctypes.c_void_p(-1).value:
            return None
        lease = _ReadOplock()
        lease.owner, lease.handle, lease.content = self, handle, content
        with self.lock:
            if (self.disabled or len(self.pending) >= _HANDLE_LIMIT
                    or not self.attach(handle, self.port, 0, 0)):
                self._release_lease(lease)
                return None
            lease.io.event = self.create_event(None, True, False, None)
            if not lease.io.event:
                self._release_lease(lease)
                return None
            done = self.control(handle, 0x90240, ctypes.byref(self.request), ctypes.sizeof(self.request),
                                ctypes.byref(lease.output), ctypes.sizeof(lease.output), None,
                                ctypes.byref(lease.io))
            if not done and ctypes.get_last_error() != 997:
                self._release_lease(lease)
                self.release(lease.io.event)
                return None
            self.pending[ctypes.addressof(lease.io)] = lease
            if done:  # Only a pending grant protects the read.
                self._release_lease(lease)
                return None
            self.granted += 1
            return lease

    def discard(self, lease):
        if lease is not None:
            with self.lock:
                self._release_lease(lease)

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            self._disable_locked()
            self.wake(self.port, 0, 0, None)
        self.worker.join()
        count("source_read_cache_handles", self.granted)
        self.release(self.port)


class SourceRecheck:
    """Track membership per directory and in-flight data changes per skipped file."""

    def __init__(self, cache, skipped):
        self.cache = cache
        self.skipped = skipped
        self.directories = {}
        self.files = {}
        self.content_leases = None

    @classmethod
    def for_plan(cls, plan):
        volume = plan.context["source_volume"].lower()
        if (os.name != "nt" or not volume.endswith(":exfat")
                or not volume.startswith("\\\\?\\volume{") or plan.source.startswith("\\\\")):
            return None
        skipped = {item.relative_path for item in plan.items if item.action in ("skip", "baseline")}
        if not skipped or 2 * len(skipped) < sum(
                state["kind"] == "file" for state in plan.context["source_entries"].values()):
            return None
        try:
            return cls(_WindowsReadCache(), skipped)
        except OSError:
            return None

    def watch_directory(self, relative, path):
        if not relative:
            self.cache.watch_tree(path)
        lock = self.cache.watch(path)
        self.directories[relative] = lock
        return lock is not None

    def watch_file(self, relative, path):
        if relative in self.skipped:
            saved = self.content_leases
            self.files[relative] = (saved.leases[relative] if saved and saved.intact(relative)
                                    else self.cache.watch(path, content=True))

    def dirty_directories(self):
        if not self.cache.tree_intact():
            return {""}
        return {name for name, lock in self.directories.items() if lock is None or not lock.intact}

    def files_to_check(self, entries):
        for name, state in entries.items():
            if state["kind"] == "file":
                lock = self.files.get(name)
                if lock is None or not lock.intact:
                    yield name

    def close(self):
        self.cache.close()


class FileContentLeases:
    """Keep just-read digests valid until a writer breaks the corresponding file lease."""

    @classmethod
    def for_volume(cls, root, volume, names=None):
        if (os.name != "nt" or not volume.lower().startswith("\\\\?\\volume{")
                or root.startswith("\\\\") or names is not None and not names):
            return None
        try:
            return cls(_WindowsReadCache(individual_files=True), names)
        except OSError:
            return None

    @classmethod
    def for_target(cls, plan):
        volume = plan.context["target_volume"]
        if not volume.lower().endswith(":exfat"):
            return None
        names = {plan.context["target_names"][os.path.normcase(item.relative_path)]
                 for item in plan.items if item.action in ("skip", "verify")}
        return cls.for_volume(plan.target, volume, names)

    def __init__(self, cache, names):
        self.cache, self.names = cache, names
        self.leases = {}
        self.digests = {}
        self.removal = None
        self.issuer = None
        self.journal = None
        self.read_workers = 1

    @classmethod
    def for_session(cls, root, volume):
        if not volume.lower().endswith((":exfat", ":ntfs")):
            return None
        observer = cls.for_volume(root, volume)
        if observer is not None:
            try:
                observer.removal = _VolumeRemoval(volume, observer.cache)
                observer.read_workers = 1 if observer.removal.seek_penalty else 4
                # Windows cancels pending oplocks issued by a thread when it
                # exits. Desktop previews, syncs and realtime setup each have
                # a different worker. Give these requests a volume-lifetime owner.
                observer.issuer = ThreadPoolExecutor(1, thread_name_prefix="obmanage-file-tracking")
            except OSError:
                observer.close()
                return None
        return observer

    def watch_directory(self, relative, path):
        return True  # The target namespace is always walked in full at each barrier.

    def watch_file(self, relative, path):
        if self.cache.disabled or (self.names is not None and relative not in self.names):
            return None
        if not self.intact(relative):
            self._acquire([(relative, path)])
        return self.leases.get(relative)

    def watch_files(self, root, names, *, metadata_guard=False):
        if self.cache.disabled:
            return
        missing = [(name, os.path.join(root, name)) for name in names
                   if (self.names is None or name in self.names) and not self.intact(name)]
        if missing:
            self._acquire(missing, metadata_guard=metadata_guard)

    def _acquire(self, paths, *, metadata_guard=False):
        def request():
            return [(name, self.cache.watch(path, content=True, metadata_guard=metadata_guard))
                    for name, path in paths]

        if self.issuer is None:
            granted = request()
        else:
            try:
                pending = self.issuer.submit(request)
            except RuntimeError:
                self.cache.disable()
                return
            granted = pending.result()
        for name, grant in granted:
            if self.leases.get(name) is not None and not self.intact(name):
                count("invalid_watches_replaced")
            if grant is not None:
                count("file_watches_granted")
            self.digests.pop(name, None)
            self.leases[name] = grant

    def intact(self, relative):
        lease = self.leases.get(relative)
        return not self.cache.disabled and lease is not None and lease.intact

    def evidence(self, relative, state):
        known = self.digests.get(relative)
        if known is not None and known[0] == state and self.intact(relative):
            return known[1]
        return None

    def digest(self, relative, state):
        proof = self.evidence(relative, state)
        return proof.digest if proof is not None else None

    def remember(self, relative, state, digest, grant, version=None):
        if grant is not None and self.leases.get(relative) is grant and self.intact(relative):
            self.digests[relative] = state, FileEvidence(version, digest)
            return True
        return False

    def refresh_generation(self, root, volume, *, deep=False):
        ntfs = volume.lower().endswith(":ntfs")
        generation = journal_generation(root) if ntfs else None
        if deep or generation != self.journal or ntfs and generation is None:
            self.digests.clear()
        self.journal = generation

    def release_file(self, relative):
        self.digests.pop(relative, None)
        self.cache.discard(self.leases.pop(relative, None))

    def prune(self, entries):
        # If the tree exceeds the handle budget, protect the bytes that would
        # cost most to reread. Uncovered files keep the usual hash checks.
        files = [name for name, state in entries.items() if state["kind"] == "file"]
        self.names = (set(heapq.nlargest(_HANDLE_LIMIT, files, key=lambda name: entries[name]["size"]))
                      if len(files) > _HANDLE_LIMIT else None)
        keep = entries if self.names is None else self.names
        for name in self.leases.keys() - keep:
            self.cache.discard(self.leases.pop(name))
            self.digests.pop(name, None)

    def close(self):
        if self.issuer is not None:
            self.cache.disable()
            self.issuer.shutdown(wait=True, cancel_futures=True)
            self.issuer = None
        if self.removal is not None:
            self.removal.close()
            self.removal = None
        self.cache.close()
        self.digests.clear()
        self.leases.clear()


class MirrorContentCache:
    """In-process byte evidence for the current roots and mirror profile, independent of write plans."""

    def __init__(self):
        self._observers = {}
        weakref.finalize(self, self._close_observers, self._observers)

    @staticmethod
    def _close_observers(observers):
        while observers:
            _, observer = observers.popitem()
            observer.close()

    def close(self):
        """Release any media being observed between desktop tasks."""
        self._close_observers(self._observers)

    def tracking_portable_files(self):
        return any(volume.lower().endswith(":exfat") and not observer.cache.disabled
                   and any(observer.intact(name) for name in observer.digests)
                   for (_, volume, _, _), observer in self._observers.items())

    def bind(self, context, temporary, inventories, *, deep):
        bound = context["content_observers"] = {}
        wanted = {
            (context[side], context[side + "_volume"], identity(context[side + "_root"]), context["mode"]): side
            for side, entries in zip(("source", "target"), inventories) if context[side + "_root"] is not None
            and (not context[side + "_volume"].lower().endswith(":ntfs") or len(entries) >= 1024)
        }
        for key, observer in list(self._observers.items()):
            if key not in wanted or observer.cache.disabled:
                self._observers.pop(key).close()
        for key, side in wanted.items():
            root, volume, _, _ = key
            observer = self._observers.get(key)
            if observer is None:
                observer = FileContentLeases.for_session(root, volume)
                if observer is not None:
                    self._observers[key] = observer
                else:
                    observer = FileContentLeases.for_volume(root, volume)
                    if observer is not None:
                        temporary.callback(observer.close)
            if observer is not None:
                observer.refresh_generation(root, volume, deep=deep)
                bound[side] = observer


class _VolumeRemoval:
    """Release all cached file handles when Windows asks to eject this volume."""

    def __init__(self, volume, cache):
        class FilterTarget(ctypes.Union):
            _fields_ = (("handle", w.HANDLE), ("instance_id", w.WCHAR * 200))

        class NotifyFilter(ctypes.Structure):
            _fields_ = (("size", w.DWORD), ("flags", w.DWORD), ("kind", w.DWORD),
                        ("reserved", w.DWORD), ("target", FilterTarget))

        callback_type = ctypes.WINFUNCTYPE(w.DWORD, w.HANDLE, w.LPVOID, w.DWORD, w.LPVOID, w.DWORD)
        cfg = ctypes.WinDLL("cfgmgr32")
        register = cfg.CM_Register_Notification
        register.argtypes = ctypes.POINTER(NotifyFilter), w.LPVOID, callback_type, ctypes.POINTER(w.HANDLE)
        register.restype = w.DWORD
        self.unregister = cfg.CM_Unregister_Notification
        self.unregister.argtypes, self.unregister.restype = (w.HANDLE,), w.DWORD

        def notify(_registration, _context, action, _data, _size):
            if action in (2, 4, 5):  # Query remove, removal pending or removal complete.
                cache.disable()
            return 0

        self.callback = callback_type(notify)
        self.registration = w.HANDLE()
        device_path = volume[:volume.index("}") + 1]
        handle = cache.create(device_path, 0, 7, None, 3, 0, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            query = ctypes.create_string_buffer(struct.pack("<III", 7, 0, 0))  # StorageDeviceSeekPenaltyProperty
            reply, length = ctypes.create_string_buffer(12), w.DWORD()
            self.seek_penalty = bool(
                cache.control(handle, 0x2D1400, query, len(query), reply, len(reply), ctypes.byref(length), None)
                and length.value >= 9 and reply.raw[8])
            config = NotifyFilter()
            config.size, config.kind, config.target.handle = ctypes.sizeof(config), 1, handle
            error = register(ctypes.byref(config), None, self.callback, ctypes.byref(self.registration))
            if error:
                raise OSError(f"无法监听磁盘移除请求（CONFIGRET {error}）")
        finally:
            cache.release(handle)

    def close(self):
        self.unregister(self.registration)
