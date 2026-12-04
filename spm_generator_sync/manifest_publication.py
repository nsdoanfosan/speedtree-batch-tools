"""Conditional publication of an existing relationship JSON file."""

import ctypes
import errno
import hashlib
import json
import os
import shutil
import sys
import time
import uuid
from pathlib import Path


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _win_error(code, path):
    # A busy file, a blocked reader, a storage I/O error or an ACL error is
    # not evidence of either a changed document or missing TxF support.
    if code in (1, 50, 120, 6801, 6805, 6831):
        raise OSError(errno.ENOTSUP, f"기존 관계 JSON 보호 저장은 해당 폴더의 Windows TxF 지원이 필요합니다 (WinError {code})", str(path))
    raise ctypes.WinError(code)


def _write_transaction_stream(stream, payload):
    stream.seek(0)
    if stream.write(payload) != len(payload):
        raise OSError("incomplete relationship manifest write")
    stream.truncate()


def _stream_from_handle(kernel, handle, *, writing=False):
    import msvcrt
    flags = (os.O_RDWR if writing else os.O_RDONLY) | os.O_BINARY
    try:
        fd = msvcrt.open_osfhandle(handle, flags)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    return os.fdopen(fd, "r+b" if writing else "rb", buffering=0)


def open_committed(path):
    """Allow replacement during a read; this handle stays bound to one JSON."""
    if os.name != "nt":
        return path.open("rb")
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.restype = wintypes.HANDLE
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    # Python's CRT reader omits FILE_SHARE_DELETE. Match ordinary Windows
    # replacement-aware consumers and keep the old inode if a commit races us.
    handle = create(str(path), 0x80000000, 7, None, 3, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    return _stream_from_handle(kernel, handle)


def _windows_dacl(handle):
    """Read the self-relative access control descriptor, including inheritance."""
    from ctypes import wintypes
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    get = security.GetKernelObjectSecurity
    get.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID,
                    wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    size = wintypes.DWORD()
    get(handle, 4, None, 0, ctypes.byref(size))
    if not size.value:
        raise ctypes.WinError(ctypes.get_last_error())
    descriptor = ctypes.create_string_buffer(size.value)
    if not get(handle, 4, descriptor, len(descriptor), ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    return descriptor.raw


def _set_windows_dacl(handle, descriptor):
    from ctypes import wintypes
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    control, revision = wintypes.WORD(), wintypes.DWORD()
    if not security.GetSecurityDescriptorControl(descriptor, ctypes.byref(control), ctypes.byref(revision)):
        raise ctypes.WinError(ctypes.get_last_error())
    flags = 4 | (0x80000000 if control.value & 0x1000 else 0x20000000)
    if not security.SetKernelObjectSecurity(wintypes.HANDLE(handle), wintypes.DWORD(flags), descriptor):
        raise ctypes.WinError(ctypes.get_last_error())


def _windows_publish(path, expected, payload):
    from ctypes import wintypes

    try:
        manager = ctypes.WinDLL("KtmW32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateFileTransactedW
        copy = kernel.CopyFileTransactedW
        move = kernel.MoveFileTransactedW
        transaction = manager.CreateTransaction
    except (AttributeError, FileNotFoundError) as exc:
        raise OSError(errno.ENOTSUP, "기존 관계 JSON 보호 저장에 필요한 Windows TxF API가 없습니다", str(path)) from exc

    handle_type = wintypes.HANDLE
    create.restype = transaction.restype = handle_type
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, handle_type, handle_type,
                       wintypes.LPVOID, wintypes.LPVOID]
    copy.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPVOID, wintypes.LPVOID,
                     wintypes.LPVOID, wintypes.DWORD, handle_type]
    move.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPVOID, wintypes.LPVOID,
                     wintypes.DWORD, handle_type]
    manager.CommitTransaction.argtypes = kernel.CloseHandle.argtypes = [handle_type]
    invalid = ctypes.c_void_p(-1).value
    tx = transaction(None, None, 0, 0, 0, 0, None)
    if tx == invalid:
        _win_error(ctypes.get_last_error(), path)
    try:
        # A transacted writer on the existing file reserves its version until
        # commit, even after closing the handle. No read/write/delete fallback
        # ever operates on a different directory entry.
        handle = create(str(path), 0xC0000000, 7, None, 3, 0, None, tx, None, None)
        if handle == invalid:
            error = ctypes.get_last_error()
            if error in (2, 3):
                return None
            _win_error(error, path)
        with _stream_from_handle(kernel, handle, writing=True) as stream:
            actual = _sha(stream.read())
            if actual != expected:
                return actual
            dacl = _windows_dacl(handle)

        # Keep alternate streams and ordinary file attributes. The sibling is
        # private to this transaction and cannot survive an uncommitted exit.
        sibling = str(path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp"))
        if not copy(str(path), sibling, None, None, None, 1, tx):
            _win_error(ctypes.get_last_error(), path)
        handle = create(sibling, 0xC0000000, 7, None, 3, 0, None, tx, None, None)
        if handle == invalid:
            _win_error(ctypes.get_last_error(), path)
        with _stream_from_handle(kernel, handle, writing=True) as stream:
            _write_transaction_stream(stream, payload)
            same_dacl = _windows_dacl(handle) == dacl
        if not same_dacl:
            # CopyFile preserves streams and attributes, but otherwise gives
            # its new sibling the parent directory's ACL.
            acl_handle = create(sibling, 0x00040000, 7, None, 3, 0, None, tx, None, None)
            if acl_handle == invalid:
                _win_error(ctypes.get_last_error(), path)
            try:
                _set_windows_dacl(acl_handle, dacl)
            finally:
                kernel.CloseHandle(acl_handle)
        # Renaming instead of rewriting the live stream also preserves a
        # snapshot for an already-open reader spanning more than one read().
        if not move(sibling, str(path), None, None, 1, tx):
            _win_error(ctypes.get_last_error(), path)
        if not manager.CommitTransaction(tx):
            _win_error(ctypes.get_last_error(), path)
        return actual
    finally:
        kernel.CloseHandle(tx)



def _exchange(left, right):
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        # AT_FDCWD, RENAME_EXCHANGE
        result = libc.renameat2(-100, os.fsencode(left), -100, os.fsencode(right), 2)
    elif sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        result = libc.renamex_np(os.fsencode(left), os.fsencode(right), 2)  # RENAME_SWAP
    else:
        raise OSError(errno.ENOTSUP, "filesystem namespace exchange is unavailable", str(left))
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(left))


def _file_version(path):
    try:
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            return [info.st_dev, info.st_ino, _sha(stream.read())]
    except FileNotFoundError:
        return None


def _pending_dir(path):
    return path.with_name(f".{path.name}.publication")


def has_pending(path):
    if os.name == "nt":
        return False
    directory = _pending_dir(path)
    return not directory.is_symlink() and (directory / _OWNER_FILE).is_file()


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _save_intent(directory, state):
    scratch = directory / "intent.tmp"
    with scratch.open("w", encoding="utf-8") as stream:
        json.dump(state, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(scratch, directory / "intent.json")
    _sync_dir(directory)


_OWNER_FILE = "spm-generator-sync-publication-v1"


def _check_recovery_directory(directory):
    if directory.is_symlink():
        raise OSError(errno.EINVAL, "unexpected symbolic link at manifest recovery path", str(directory))
    files = {entry.name for entry in directory.iterdir()}
    known = {_OWNER_FILE, "candidate", "intent.tmp", "intent.json"}
    if files and (_OWNER_FILE not in files or files - known):
        raise OSError(errno.EEXIST, "manifest recovery directory contains unowned files", str(directory))


def _cleanup(directory):
    _check_recovery_directory(directory)
    for name in ("candidate", "intent.tmp", "intent.json", _OWNER_FILE):
        (directory / name).unlink(missing_ok=True)
    directory.rmdir()
    _sync_dir(directory.parent)


def _finish_exchange(path, directory, state, *, issue):
    """Reconcile a completed swap, including another writer during compensation."""
    candidate = directory / "candidate"
    for _ in range(8):
        slot = _file_version(candidate)
        if slot is None:
            # Cleanup can be interrupted after removing the private slot.
            _cleanup(directory)
            return state["rejected"] or state["expected_sha"]
        if slot[:2] == state["incoming"][:2]:
            # This recorded swap has not happened. Never redo an interrupted
            # original publication. A pending restoration may still be necessary.
            if not issue and state["owner"] is None:
                _cleanup(directory)
                return state["expected_sha"]
            if state["owner"] is not None and _file_version(path) != state["owner"]:
                _cleanup(directory)
                return state["rejected"]
            try:
                _exchange(path, candidate)
            except FileNotFoundError:
                if not path.exists():
                    _cleanup(directory)
                    return state["rejected"]
                raise
            except OSError:
                if state["owner"] is None:
                    # A failed atomic exchange has not changed either name.
                    _cleanup(directory)
                raise
            _sync_dir(path.parent)
            _sync_dir(directory)
            slot = _file_version(candidate)
        if (slot[2] == state["expected_sha"] and
                (state["owner"] is None or slot == state["owner"])):
            result = state["rejected"] or state["expected_sha"]
            _cleanup(directory)
            return result
        # Another publisher won immediately before this exchange. Recover its
        # actual inode, preserving attributes, only while our version is live.
        rejected = state["rejected"] or slot[2]
        if _file_version(path) != state["incoming"]:
            _cleanup(directory)
            return rejected
        state = {"expected_sha": state["incoming"][2], "owner": state["incoming"],
                 "incoming": slot, "rejected": rejected}
        _save_intent(directory, state)
        issue = True
    # Keep the displaced version and intent for the next access under the
    # same writer mutex. Never discard the latest displaced publication.
    raise OSError(errno.EBUSY, "continuous relationship manifest changes; recovery is pending", str(path))


def recover_pending(path):
    """Called under the Sync mutex before consuming an interrupted publication."""
    directory = _pending_dir(path)
    if not directory.is_dir():
        return
    _check_recovery_directory(directory)
    intent = directory / "intent.json"
    if not intent.exists():
        _cleanup(directory)
        return
    state = json.loads(intent.read_text(encoding="utf-8"))
    _finish_exchange(path, directory, state, issue=False)


def publish_existing(path, expected_sha256, payload):
    """Return the actual predecessor SHA (None for deletion), never a guessed one."""
    path = Path(path)
    if os.name == "nt":
        for attempt in range(4):
            try:
                return _windows_publish(path, expected_sha256, payload)
            except OSError as error:
                if getattr(error, "winerror", None) not in (32, 33, 6800):
                    raise
                # A short-lived reader may deny rename; retry the whole
                # transaction, including reading its actual predecessor again.
                try:
                    with open_committed(path) as stream:
                        observed = _sha(stream.read())
                except FileNotFoundError:
                    return None
                except OSError:
                    observed = expected_sha256  # Unreadable does not prove an edit.
                if observed != expected_sha256:
                    return observed
                if attempt == 3:
                    raise
                time.sleep(0.005 * (attempt + 1))

    directory = _pending_dir(path)
    try:
        directory.mkdir()
    except FileExistsError:
        # An exit between mkdir and creating the owner marker can only leave
        # an empty directory. Never take over or clean another program's files.
        if directory.is_symlink() or not directory.is_dir() or any(directory.iterdir()):
            raise OSError(errno.EEXIST, "manifest publication directory is occupied", str(directory))
    candidate = directory / "candidate"
    try:
        (directory / _OWNER_FILE).touch(exist_ok=False)
        with candidate.open("xb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        # Replacing the name should not change existing access permissions.
        # Keep the new write time rather than attesting the old content time.
        now = candidate.stat()
        shutil.copystat(path, candidate)
        os.utime(candidate, ns=(now.st_atime_ns, now.st_mtime_ns))
        state = {"expected_sha": expected_sha256, "owner": None,
                 "incoming": _file_version(candidate), "rejected": None}
        _save_intent(directory, state)
        _sync_dir(path.parent)
    except FileNotFoundError:
        _cleanup(directory)
        if not path.exists():
            return None
        raise
    except BaseException:
        _cleanup(directory)
        raise
    return _finish_exchange(path, directory, state, issue=True)
