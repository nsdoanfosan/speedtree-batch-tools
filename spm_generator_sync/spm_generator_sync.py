"""SpeedTree SPM master/follower generator synchronization.

The tool treats each vegetation folder as a small family graph:

    master.spm
      - follower_a.spm
      - follower_b.spm
    independent.spm

Generator settings and additive Base-subtree structure flow one way from the
master to each selected follower.  The master is an immutable source during a
follower sync: it is fingerprinted for concurrent-change detection, but it is
never patched, backed up, verified, or restored by that transaction.
Follower-only governed Generator subtrees are removed from that follower and
are never promoted to the master or distributed to siblings.  Per-file
identity and variation data (GUIDs, names, random seeds, materials, BaseRef
placement, and node/freehand edits) remain local.  The Generators/Links XML
sections are patched without rewriting the usually very large Nodes section.
"""

from __future__ import annotations

import argparse
import base64
import copy
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import uuid
import xml.etree.ElementTree as ET
import xml.parsers.expat
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path


TOOL_DIR = Path(__file__).resolve().parent
REPO_DIR = TOOL_DIR.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from shared_job_queue import InterprocessMutex
from speedtree_legacy_cluster_contract import inspect_legacy_cluster_state
from speedtree_legacy_cluster_contract import FOREGROUND_TAGS
from atlas_manifest_resolver import (
    manifest_current_generator_bindings,
    manifest_generator_slot_creation_provenance,
    normalize_generator_target_material_id,
    normalize_generator_target_mesh_id,
    resolve_atlas_manifests,
    selected_manifest_payload,
)
from cluster_blend_sync import discover_cluster_blend_relations
from speedtree_export_options_contract import require_texture_skip_writing
from speedtree_cli_runtime import verification_export_command
try:
    from . import manifest_publication
    from .process_stream import ProcessCancelled, run_streaming_process
except ImportError:  # direct script/GUI-engine loading puts TOOL_DIR on sys.path
    import manifest_publication
    from process_stream import ProcessCancelled, run_streaming_process
from speedtree_pipeline_contract import speedtree_generator_guid

MANIFEST_NAME = "spm_generator_sync.json"
BACKUP_SUBDIR = "_spm_backups"
SKIP_DIRS = {
    BACKUP_SUBDIR,
    "_skbatch_backup",
    "_pcgtex_backups",
    "_codex_backups",
    "_atlas_cluster_normalization_backups",
}
BACKUP_NAME_RE = re.compile(
    r"(^~|\.sbk$|backup|codex_backup|skbatch_backup|pcgtex_backup)",
    re.IGNORECASE,
)
VARIANT_RE = re.compile(r"^(.*?)[_-](\d{2})$", re.IGNORECASE)

# Existing palette found in SK_tree_black_locast_01 BaseRef icons.
CATEGORY_COLORS = {
    "leaf": (0.0, 1.0, 0.0500038154, 1.0),
    "branch": (0.0, 0.366659045, 1.0, 1.0),
    "end": (1.0, 0.0, 0.0, 1.0),
}
CATEGORY_LABELS = {
    "leaf": "Leaf · 녹색",
    "branch": "Branch · 파란색",
    "end": "End · 빨간색",
}

# An absolute-distance generator authored for a small tree can multiply its
# node/triangle count when reused on a much larger tree.  Tree Shape:Radius is
# stored in the lightweight Generators section, so this guard runs before the
# expensive Modeler compute and before any original SPM is written.
SCALE_RISK_WARN_RATIO = 1.5
SCALE_RISK_BLOCK_RATIO = 2.5

SECTION_RE = {
    tag: re.compile(rf"<{tag}(?:\s[^>/]*)?>.*?</{tag}>", re.DOTALL)
    for tag in ("Generators", "Links")
}
SELF_CLOSING_SECTION_RE = {
    tag: re.compile(rf"<{tag}\b[^>]*/>") for tag in ("Generators", "Links")
}
ASSETS_SECTION_RE = re.compile(r"<Assets(?:\s[^>]*)?>.*?</Assets>", re.DOTALL)
ASSETS_SELF_CLOSING_RE = re.compile(r"<Assets\b[^>]*/>")
GENERATION_PASS_PROPERTY = "Generation:Shared:Pass"


class SyncError(RuntimeError):
    """Actionable SPM synchronization failure."""


class SyncCancelled(SyncError):
    """A requested cancellation with its exact child termination outcome."""

    def __init__(
        self,
        termination_state: str = "cancelled_at_safe_boundary",
        *,
        pid: int | None = None,
        returncode: int | None = None,
    ):
        self.termination_state = str(termination_state)
        self.pid = pid
        self.returncode = returncode
        labels = {
            "cancelled_at_safe_boundary": "안전 경계에서 취소됨",
            "cancelled_before_launch": "프로세스 실행 전에 취소됨",
            "cancelled_after_exit": "프로세스 종료 경합 중 취소됨",
            "cancelled_terminated": "프로세스 종료 요청 후 취소됨",
            "cancelled_killed": "프로세스 강제 종료 fallback 후 취소됨",
        }
        super().__init__(labels.get(self.termination_state, "작업이 취소되었습니다"))

    def as_dict(self) -> dict:
        return {
            "status": "cancelled",
            "termination_state": self.termination_state,
            "pid": self.pid,
            "returncode": self.returncode,
        }


class SyncConflictError(SyncError):
    """The on-disk version belongs to another writer; retain it in place."""

    reason_token = "sync_external_change"

    def __init__(self, conflicts):
        self.conflicts = tuple(dict(item) for item in conflicts)
        evidence = ", ".join(f"{row['stage']} {row['path']}" for row in self.conflicts)
        super().__init__(f"[{self.reason_token}] 다른 작업이 파일을 수정했습니다: {evidence}")

    def as_dict(self):
        return {"reason_token": self.reason_token, "conflicts": list(self.conflicts)}


class TransactionRollbackError(SyncError):
    """A transaction failed and at least one restore step also failed."""

    reason_token = "transaction_rollback_failed"

    def __init__(self, original: BaseException, rollback_errors: list[dict], conflicts=()):
        self.conflicts = tuple(conflicts)
        if isinstance(original, TransactionRollbackError):
            self.original_error = original.original_error
            rollback_errors = [*original.rollback_errors, *rollback_errors]
        else:
            self.original_error = f"{type(original).__name__}: {original}"
        self.rollback_errors = tuple(dict(item) for item in rollback_errors)
        evidence = "; ".join(
            f"{item['operation']}:{item['path']}:{item['error']}"
            for item in self.rollback_errors
        )
        super().__init__(
            f"[{self.reason_token}] original={self.original_error}; "
            f"rollback={evidence}"
        )

    def as_dict(self):
        return {"reason_token": self.reason_token, "original_error": self.original_error,
                "rollback_errors": list(self.rollback_errors), "conflicts": list(self.conflicts)}


def _raise_if_cancelled(cancel_requested) -> None:
    if cancel_requested is not None and cancel_requested():
        raise SyncCancelled("cancelled_at_safe_boundary")


def is_active_spm(path: Path) -> bool:
    path = Path(path)
    if path.suffix.lower() != ".spm" or not path.is_file():
        return False
    if any(part.lower() in {name.lower() for name in SKIP_DIRS} for part in path.parts):
        return False
    return not BACKUP_NAME_RE.search(path.name)


def read_spm_snapshot(path: Path) -> tuple[str, bool, str]:
    """Read one stable SPM byte snapshot and retain its exact fingerprint."""

    path = Path(path)
    raw = None
    for _attempt in range(2):
        before = path.stat()
        candidate = path.read_bytes()
        after = path.stat()
        if (
            before.st_size,
            before.st_mtime_ns,
        ) == (
            after.st_size,
            after.st_mtime_ns,
        ):
            raw = candidate
            break
    if raw is None:
        raise SyncError(f"읽는 동안 SPM이 변경되었습니다: {path}")
    fingerprint = hashlib.sha256(raw).hexdigest()
    compressed = raw.startswith(b"\x1f\x8b")
    if compressed:
        raw = gzip.decompress(raw)
    try:
        return raw.decode("utf-8"), compressed, fingerprint
    except UnicodeDecodeError as exc:
        raise SyncError(f"UTF-8 SPM이 아닙니다: {path}") from exc


def read_spm_text(path: Path) -> tuple[str, bool]:
    text, compressed, _fingerprint = read_spm_snapshot(path)
    return text, compressed


def read_spm_prefix(path: Path) -> str:
    """Read only through </Links> for fast folder-board inspection."""
    path = Path(path)
    with path.open("rb") as probe:
        compressed = probe.read(2) == b"\x1f\x8b"
    opener = gzip.open if compressed else open
    chunks: list[str] = []
    closing_tag = "</Links>"
    tail = ""
    with opener(path, "rt", encoding="utf-8", errors="strict", newline="") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            # Include just enough of the previous chunk for a split closing tag.
            window = tail + chunk
            end = window.find(closing_tag)
            if end >= 0:
                chunks.append(chunk[:end + len(closing_tag) - len(tail)])
                return "".join(chunks)
            chunks.append(chunk)
            tail = window[-(len(closing_tag) - 1):]
    joined = "".join(chunks)
    if "</Generators>" in joined:
        # A valid empty SpeedTree model may contain only a Tree generator and
        # omit the Links section entirely.
        return joined
    raise SyncError(f"SPM에서 Links 섹션을 찾지 못했습니다: {path}")


def _spm_fingerprint(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _fingerprint_or_absent(path):
    try:
        return _spm_fingerprint(path)
    except FileNotFoundError:
        return None


def _conflict(path, expected, observed, stage):
    return SyncConflictError([{"path": str(Path(path).absolute()), "stage": stage,
                               "expected_sha256": expected, "observed_sha256": observed}])


def _assert_version(path, expected, stage):
    observed = _fingerprint_or_absent(path)
    if observed != expected:
        raise _conflict(path, expected, observed, stage)


def _assert_spm_unchanged(fingerprints: dict[Path, str], stage="preflight") -> None:
    for path, expected in fingerprints.items():
        _assert_version(path, expected, stage)


def _spm_bytes(text: str, compressed: bool) -> bytes:
    payload = text.encode("utf-8")
    return gzip.compress(payload, compresslevel=9, mtime=0) if compressed else payload


def write_spm_text(path: Path, text: str, compressed: bool) -> None:
    Path(path).write_bytes(_spm_bytes(text, compressed))


@contextmanager
def _locked_existing_file(path):
    """Pin the actual file while comparing and updating it; never reopen by name."""
    if os.name == "nt":
        import ctypes
        import msvcrt
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                           ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        create.restype = wintypes.HANDLE
        # OPEN_EXISTING / FILE_SHARE_READ allows existing read handles while
        # denying competing writes and replacement of the checked directory entry.
        access = 0x80000000 | 0x40000000
        handle = create(str(path), access, 1, None, 3, 0, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        flags = os.O_RDWR | os.O_BINARY
        try:
            fd = msvcrt.open_osfhandle(handle, flags)
        except BaseException:
            kernel.CloseHandle(wintypes.HANDLE(handle))
            raise
        with os.fdopen(fd, "r+b", buffering=0) as stream:
            class Overlapped(ctypes.Structure):
                _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                            ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                            ("hEvent", wintypes.HANDLE)]

            # Lock the full range, including any newly appended bytes. Readers
            # may keep the file open; they cannot read a partially written SPM.
            offset = Overlapped()
            if not kernel.LockFileEx(wintypes.HANDLE(handle), 3, 0, wintypes.DWORD(-1),
                                     wintypes.DWORD(-1), ctypes.byref(offset)):
                raise ctypes.WinError(ctypes.get_last_error())
            yield stream
    else:
        import fcntl
        with path.open("r+b", buffering=0) as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield stream


def _write_locked_bytes(stream, payload):
    stream.seek(0)
    if stream.write(payload) != len(payload):
        raise OSError("incomplete Sync write")
    stream.truncate()
    os.fsync(stream.fileno())


def _publish_file(path, expected, payload, stage):
    """Compare against the opened SPM, updating exactly that file version."""
    try:
        with _locked_existing_file(path) as stream:
            before = stream.read()
            observed = hashlib.sha256(before).hexdigest()
            if observed != expected:
                raise _conflict(path, expected, observed, stage)
            if os.name != "nt" and not os.path.samestat(os.fstat(stream.fileno()), path.stat()):
                raise _conflict(path, expected, _fingerprint_or_absent(path), stage)
            if payload != before:
                try:
                    _write_locked_bytes(stream, payload)
                except Exception as original:
                    try:
                        _write_locked_bytes(stream, before)
                    except Exception as restore:
                        raise TransactionRollbackError(original, [{"operation": "restore_write",
                            "path": str(path), "error": str(restore)}]) from original
                    raise
    except FileNotFoundError as exc:
        raise _conflict(path, expected, None, stage) from exc


class _SyncWrites:
    """Keep rollback ownership only after the guarded publication succeeded."""

    def __init__(self):
        self.written = []

    def publish(self, path, expected, payload, backup):
        published = hashlib.sha256(payload).hexdigest()
        _publish_file(path, expected, payload, "publish")
        if published != expected:
            self.written.append((path, published, backup, expected))
        return published

    def rollback(self, original):
        conflicts = list(getattr(original, "conflicts", ()))
        failures = []
        for path, published, backup, expected in reversed(self.written):
            try:
                # If an editor already owns the name, its bytes take precedence
                # even when our backup has independently become unavailable.
                _assert_version(path, published, "rollback")
                prior = backup.read_bytes()
                if hashlib.sha256(prior).hexdigest() != expected:
                    raise OSError(f"Sync backup no longer matches its snapshot: {backup}")
                _publish_file(path, published, prior, "rollback")
            except SyncConflictError as exc:
                conflicts.extend(exc.conflicts)
            except Exception as exc:
                failures.append({"operation": "restore_spm",
                                 "path": str(path), "error": f"{type(exc).__name__}: {exc}"})
        additional_conflicts = len(conflicts) > len(getattr(original, "conflicts", ()))
        if failures or (additional_conflicts and isinstance(original, TransactionRollbackError)):
            raise TransactionRollbackError(original, failures, conflicts) from original
        if additional_conflicts:
            raise SyncConflictError(conflicts) from original


def _copy_verified_backup(path, backup, expected):
    try:
        shutil.copy2(path, backup)
    except FileNotFoundError:
        _assert_version(path, expected, "backup")
        raise
    observed = _spm_fingerprint(backup)
    if observed != expected:
        raise _conflict(path, expected, observed, "backup")


def _section_match(text: str, tag: str, *, start=None):
    if tag == "Generators":
        # Paired form deliberately ignores nested <Generators/> entries used
        # inside Force/Extra data before the real top-level section.
        return SECTION_RE[tag].search(text)
    if start is None:
        generators = SECTION_RE["Generators"].search(text)
        start = generators.end() if generators else 0
    paired = SECTION_RE[tag].search(text, start)
    self_closing = SELF_CLOSING_SECTION_RE[tag].search(text, start)
    matches = [item for item in (paired, self_closing) if item is not None]
    return min(matches, key=lambda item: item.start()) if matches else None


def extract_section(text: str, tag: str) -> str:
    match = _section_match(text, tag)
    if not match:
        raise SyncError(f"SPM에서 {tag} 섹션을 찾지 못했습니다")
    return match.group(0)


def replace_section(text: str, tag: str, replacement: str) -> str:
    match = _section_match(text, tag)
    if not match:
        raise SyncError(f"SPM에서 {tag} 섹션을 찾지 못했습니다")
    return text[: match.start()] + replacement + text[match.end() :]


def insert_links_section(text: str, replacement: str) -> str:
    nodes = re.search(r"<Nodes\b", text)
    if nodes:
        index = nodes.start()
    else:
        index = text.rfind("</SpeedTree>")
        if index < 0:
            raise SyncError("SPM에서 Links 섹션을 삽입할 위치를 찾지 못했습니다")
    return text[:index] + replacement + "\n" + text[index:]


def append_assets_section(text: str, assets: list[ET.Element]) -> str:
    """Append cloned asset definitions without reserializing existing assets."""
    if not assets:
        return text
    serialized = "".join(
        "\n\t\t" + ET.tostring(asset, encoding="unicode", short_empty_elements=True)
        for asset in assets
    )
    section = ASSETS_SECTION_RE.search(text)
    if section is not None:
        close_at = section.end() - len("</Assets>")
        return text[:close_at] + serialized + "\n\t" + text[close_at:]
    self_closing = ASSETS_SELF_CLOSING_RE.search(text)
    if self_closing is not None:
        replacement = "<Assets>" + serialized + "\n\t</Assets>"
        return text[:self_closing.start()] + replacement + text[self_closing.end():]
    generators = _section_match(text, "Generators")
    if generators is None:
        raise SyncError("SPM에서 Assets 섹션을 삽입할 위치를 찾지 못했습니다")
    replacement = "<Assets>" + serialized + "\n\t</Assets>\n\t"
    return text[:generators.start()] + replacement + text[generators.start():]


def validate_xml_text(text: str) -> None:
    parser = xml.parsers.expat.ParserCreate()
    try:
        parser.Parse(text, True)
    except xml.parsers.expat.ExpatError as exc:
        raise SyncError(f"SPM XML 무결성 오류: {exc}") from exc


def canonical_base_name(name: str) -> str:
    value = re.sub(r"\s+", " ", str(name or "").strip().lower())
    value = re.sub(r"(?:[\s_-]+\d+)+$", "", value)
    return value.replace(" ", "_")


class SearchSyntaxError(ValueError):
    """Malformed SpeedTree search expression used by a Base filter."""


def _split_search_expression(expression: str, operator: str) -> list[str]:
    """Split one SpeedTree search operator outside quotes and parentheses."""
    parts: list[str] = []
    start = 0
    depth = 0
    quoted = False
    for index, character in enumerate(expression):
        if character == '"':
            quoted = not quoted
            continue
        if quoted:
            continue
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth < 0:
                raise SearchSyntaxError("닫는 괄호가 더 많습니다")
        elif character == operator and depth == 0:
            parts.append(expression[start:index].strip())
            start = index + 1
    if quoted:
        raise SearchSyntaxError("닫히지 않은 따옴표가 있습니다")
    if depth != 0:
        raise SearchSyntaxError("닫히지 않은 괄호가 있습니다")
    parts.append(expression[start:].strip())
    if any(not part for part in parts):
        raise SearchSyntaxError(f"'{operator}' 연산자 양쪽에 검색식이 필요합니다")
    return parts


def _strip_search_parentheses(expression: str) -> str:
    value = expression.strip()
    while value.startswith("(") and value.endswith(")"):
        depth = 0
        quoted = False
        closes_at_end = False
        for index, character in enumerate(value):
            if character == '"':
                quoted = not quoted
                continue
            if quoted:
                continue
            if character == "(":
                depth += 1
            elif character == ")":
                depth -= 1
                if depth == 0:
                    closes_at_end = index == len(value) - 1
                    break
        if not closes_at_end:
            break
        value = value[1:-1].strip()
    return value


def speedtree_search_matches(value: str, expression: str) -> bool:
    """Evaluate documented SpeedTree search syntax against one Base name."""
    query = str(expression or "").strip()
    if not query:
        return True

    def evaluate(term: str) -> bool:
        term = _strip_search_parentheses(term)
        alternatives = _split_search_expression(term, "|")
        if len(alternatives) > 1:
            return any(evaluate(item) for item in alternatives)
        requirements = _split_search_expression(term, "&")
        if len(requirements) > 1:
            return all(evaluate(item) for item in requirements)
        if term.startswith("!"):
            remainder = term[1:].strip()
            if not remainder:
                raise SearchSyntaxError("'!' 뒤에 검색식이 필요합니다")
            return not evaluate(remainder)
        if term.startswith("(") or term.endswith(")"):
            raise SearchSyntaxError("괄호 위치가 올바르지 않습니다")

        case_sensitive = False
        exact = False
        if term.startswith("=="):
            case_sensitive = True
            exact = True
            term = term[2:].strip()
        elif term.startswith("="):
            exact = True
            term = term[1:].strip()
        quoted_term = len(term) >= 2 and term.startswith('"') and term.endswith('"')
        if quoted_term:
            term = term[1:-1]
        elif '"' in term:
            raise SearchSyntaxError("따옴표는 검색어 전체를 감싸야 합니다")
        if not term:
            raise SearchSyntaxError("빈 검색어입니다")

        candidate = str(value)
        if exact:
            return candidate == term if case_sensitive else candidate.casefold() == term.casefold()
        if quoted_term or not any(character in term for character in "*?"):
            return term.casefold() in candidate.casefold()
        wildcard = "".join(
            ".*" if character == "*" else "." if character == "?" else re.escape(character)
            for character in term
        )
        return re.search(wildcard, candidate, re.IGNORECASE) is not None

    return evaluate(query)


def classify_base_name(name: str) -> str | None:
    token = canonical_base_name(name)
    if "leaf" in token or "leaves" in token:
        return "leaf"
    words = set(filter(None, re.split(r"[^a-z0-9]+", token)))
    if words & {"end", "tip"}:
        return "end"
    if "branch" in token or "bough" in token or "twig" in token:
        return "branch"
    return None


def _child_text(element: ET.Element, name: str, default: str = "") -> str:
    child = element.find(name)
    return default if child is None or child.text is None else child.text


def _set_child_text(element: ET.Element, name: str, value: str) -> ET.Element:
    child = element.find(name)
    if child is None:
        child = ET.SubElement(element, name)
    child.text = str(value)
    return child


def _property_name(prop: ET.Element) -> str:
    return _child_text(prop, "Name")


def _property_value(prop: ET.Element) -> str:
    return _child_text(prop, "Value")


def _normalized_xml(element: ET.Element) -> tuple:
    """Canonical XML value without deepcopy/string serialization overhead."""
    text = element.text if element.text is not None and element.text.strip() else None
    return (
        element.tag,
        tuple(sorted(element.attrib.items())),
        text,
        tuple(_normalized_xml(child) for child in list(element)),
    )


def _new_guid() -> str:
    """Mint a GUID using the observed Modeler serialization spelling.

    The normalized Generator declaration and the SPM receive the same spelling;
    comparison code still canonicalizes both supported spellings to one
    identity.
    """
    return speedtree_generator_guid(
        base64.b64encode(uuid.uuid4().bytes).decode("ascii")
    )


def _format_color(value: float) -> str:
    if value == 0.0:
        return "0"
    if value == 1.0:
        return "1"
    return format(value, ".10g")


# A multi-property container holds its slot count in <MultiPropertyChildren>,
# while the indexed ``:N:Material`` / ``:Mesh`` / ``:Weight`` slot properties it
# counts are protected below so the follower keeps its own assets.  Copying the
# container on its own therefore makes the follower claim the master's slot
# count with nothing behind it, and SpeedTree draws the surplus slots as
# "Material: None / Mesh: Any" (a smaller count instead hides authored slots).
PROTECTED_MULTI_PROPERTY_CONTAINERS = (
    "leaves:type",
    "material:frond",
    "cap:material",
)


def is_protected_property(name: str) -> bool:
    """Properties kept from the follower to preserve identity and assets."""
    lowered = str(name or "").strip().lower()
    if lowered == "generation:shared:pass":
        return True
    if lowered in PROTECTED_MULTI_PROPERTY_CONTAINERS:
        return True
    protected_prefixes = (
        "random seeds:",
        "generation:collections:",
        "materials:",
        "material:",
        "cap:material",
        "leaves:type:",
        "dynamic lod:mesh",
        "generation:shared:force mesh containers:",
    )
    return lowered.startswith(protected_prefixes)


@dataclass
class BaseSyncResult:
    source_base: str
    target_base: str
    category: str | None
    matched_nodes: int = 0
    property_updates: int = 0
    added_nodes: int = 0
    removed_nodes: int = 0
    color_updates: int = 0
    asset_reference_updates: int = 0
    copied_assets: list[dict[str, str]] = field(default_factory=list)
    created_base: bool = False
    added_node_details: list[dict[str, str]] = field(default_factory=list)
    removed_node_details: list[dict[str, str]] = field(default_factory=list)
    local_placement_details: list[dict[str, str]] = field(default_factory=list)
    changed_properties: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class MasterSyncResult:
    source_file: str
    source_base: str
    master_base: str
    category: str
    synced_nodes: int = 0
    synced_node_details: list[dict[str, str]] = field(default_factory=list)
    copied_assets: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class SyncPlan:
    master: str
    target: str
    base_results: list[BaseSyncResult] = field(default_factory=list)
    master_sync_results: list[MasterSyncResult] = field(default_factory=list)
    master_color_updates: int = 0
    target_color_updates: int = 0
    mapping_required: list[str] = field(default_factory=list)
    unmapped_source_bases: list[str] = field(default_factory=list)
    added_base_mappings: dict[str, str] = field(default_factory=dict)
    renamed_bases: dict[str, str] = field(default_factory=dict)
    base_ref_filter_updates: int = 0
    master_reference_renames: list[dict[str, str]] = field(default_factory=list)
    reference_renames: list[dict[str, str]] = field(default_factory=list)
    pass_adjustments: list[dict[str, object]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    scale_risk: dict[str, object] = field(default_factory=dict)
    changed: bool = False
    patched_text: str | None = field(default=None, repr=False)
    compressed: bool = field(default=True, repr=False)

    @property
    def property_updates(self) -> int:
        return sum(item.property_updates for item in self.base_results)

    @property
    def added_nodes(self) -> int:
        return sum(item.added_nodes for item in self.base_results)

    @property
    def master_sync_nodes(self) -> int:
        return sum(item.synced_nodes for item in self.master_sync_results)

    def summary_lines(self) -> list[str]:
        lines = [
            f"마스터: {Path(self.master).name}",
            f"자식: {Path(self.target).name}",
            "",
        ]
        if self.scale_risk:
            ratio = float(self.scale_risk.get("ratio", 1.0))
            level = self.scale_risk.get("level", "safe")
            label = {"blocked": "차단", "warning": "주의", "safe": "안전"}.get(level, level)
            lines.append(
                f"크기 위험: {label} · 자식/마스터 반경 {ratio:.2f}배 "
                f"({self.scale_risk.get('master_radius', 0):g} → "
                f"{self.scale_risk.get('target_radius', 0):g})"
            )
            if level != "safe":
                lines.append("  거리 기반 생성 노드와 폴리곤이 크게 늘어날 수 있습니다.")
            lines.append("")
        for item in self.master_sync_results:
            lines.append(
                f"마스터 구조 동기화: {item.master_base} ← "
                f"{Path(item.source_file).name}:{item.source_base} · "
                f"{item.synced_nodes}개"
            )
            lines.extend(
                f"  ↑ 마스터 추가: {detail['path']} ({detail['type']})"
                for detail in item.synced_node_details
            )
            lines.extend(
                f"  + 마스터 에셋 복사: {asset['kind']} · "
                f"{asset['name']} (ID {asset['id']})"
                for asset in item.copied_assets
            )
            lines.extend(f"  ⚠ {warning}" for warning in item.warnings)
        if self.master_sync_results:
            lines.append("")
        for item in self.base_results:
            relation = (
                f"[새 Base] {item.target_base} ← {item.source_base}"
                if item.created_base
                else f"{item.target_base} ← {item.source_base}"
            )
            lines.append(
                f"{relation} [{item.category}] · "
                f"공통 {item.matched_nodes}, 속성 {item.property_updates}, "
                f"마스터→SPM {item.added_nodes}, "
                f"SPM 초과 삭제 {item.removed_nodes}, "
                f"색 {item.color_updates}, 에셋 ID {item.asset_reference_updates}, "
                f"에셋 복사 {len(item.copied_assets)}"
            )
            lines.extend(
                f"  + 에셋 복사: {asset['kind']} · {asset['name']} (ID {asset['id']})"
                for asset in item.copied_assets
            )
            lines.extend(
                f"  - 자식 Generator 삭제: {detail['path']} ({detail['type']})"
                for detail in item.removed_node_details
            )
            lines.extend(
                f"  로컬 BaseRef 배치 경로 보존: {detail['name']} ({detail['guid']})"
                for detail in item.local_placement_details
            )
            lines.extend(f"  ⚠ {warning}" for warning in item.warnings)
            for detail in item.added_node_details:
                lines.append(
                    f"  ↓ 마스터 → SPM: {detail['path']} ({detail['type']})"
                )
        if self.mapping_required:
            lines.append("매핑 확인 필요: " + ", ".join(self.mapping_required))
        if self.unmapped_source_bases:
            lines.append("자식에 연결되지 않은 마스터 Base: " + ", ".join(self.unmapped_source_bases))
        if self.renamed_bases:
            lines.append("Base 이름 통일: " + ", ".join(
                f"{old} → {new}" for old, new in self.renamed_bases.items()
            ))
        if self.base_ref_filter_updates:
            lines.append(f"BaseRef 필터 이름 갱신: {self.base_ref_filter_updates}")
        if self.master_reference_renames:
            lines.append(f"마스터 Reference 이름 정리: {len(self.master_reference_renames)}개")
            lines.extend(
                f"  Ref: {item['old']} → {item['new']}"
                for item in self.master_reference_renames
            )
        if self.reference_renames:
            lines.append(f"자식 Reference 이름 정리: {len(self.reference_renames)}개")
            lines.extend(
                f"  Ref: {item['old']} → {item['new']}"
                for item in self.reference_renames
            )
        if self.pass_adjustments:
            lines.append(f"Generation Pass 안전 보정: {len(self.pass_adjustments)}개")
            lines.extend(
                f"  {item['type']} {item['name']}: "
                f"{item['old_pass']} → {item['new_pass']} ({item['reason']})"
                for item in self.pass_adjustments
            )
        lines.extend(f"⚠ {warning}" for warning in self.warnings)
        lines.append("")
        lines.append("변경 예정" if self.changed else "현재 동기화 상태가 최신입니다")
        return lines


def _path_identity(path: Path | str) -> str:
    try:
        value = Path(path).expanduser().resolve()
    except (OSError, TypeError, ValueError):
        value = Path(str(path or ""))
    return os.path.normcase(str(value))


def _atlas_target_relation_records(spm_path: Path) -> list[dict]:
    """Load non-conflicting exact authority for one Atlas target."""
    resolution = resolve_atlas_manifests(
        spm_path,
        require_generator_complete=True,
        diagnostic_only=True,
    )
    return [
        {
            "path": str(row.get("path") or ""),
            "kind": str(row.get("kind") or ""),
            "precedence": row.get("precedence"),
            "source_identity": copy.deepcopy(
                row.get("source_identity") or {}
            ),
            "payload": copy.deepcopy(row.get("payload") or {}),
        }
        for row in resolution.get("selected") or []
        if str(row.get("kind") or "").startswith("exact_")
    ]


def _atlas_target_relation_manifest(spm_path: Path) -> dict:
    """Load non-blocking Atlas protection evidence for one exact target."""
    resolution = resolve_atlas_manifests(
        spm_path,
        require_generator_complete=True,
        diagnostic_only=True,
    )
    selected = resolution.get("selected") or []
    if not selected:
        return {}
    payload = copy.deepcopy(selected_manifest_payload(resolution))
    protection_bindings = []
    for record in selected:
        protection_bindings.extend(
            manifest_current_generator_bindings(record.get("payload") or {})
        )
    mutation_authorized = resolution.get("mutation_authorized") is not False
    payload["_atlas_relation_mutation_authorized"] = mutation_authorized
    payload["_atlas_relation_protection_bindings"] = protection_bindings
    connection = copy.deepcopy(payload.get("generator_connection") or {})
    connection["bindings"] = (
        copy.deepcopy(protection_bindings) if mutation_authorized else []
    )
    payload["generator_connection"] = connection
    return payload


def _atlas_binding_key(binding: dict) -> tuple[str, str] | None:
    key = (
        str(binding.get("generator_guid") or "").strip(),
        str(binding.get("slot_prefix") or "").strip(),
    )
    return key if all(key) else None


def _atlas_source_identity_key(record: dict) -> tuple[str, str, str]:
    identity = record.get("source_identity") or {}
    return (
        str(identity.get("blend_file") or ""),
        str(identity.get("source_collection") or ""),
        str(identity.get("export_scope_id") or ""),
    )


def _atlas_evidence_text(value, *, fold=False) -> str:
    text = "" if value is None else str(value).strip()
    return text.casefold() if fold else text


def _atlas_adoption_projection(adoption: dict) -> tuple[str, tuple[str, ...]]:
    if not isinstance(adoption, dict) or not adoption:
        return "", ()
    return (
        _atlas_evidence_text(adoption.get("material_id")),
        tuple(
            _atlas_evidence_text(value)
            for value in adoption.get("original_mesh_ids") or []
        ),
    )


def _merge_atlas_binding_evidence(
    existing: dict,
    incoming: dict,
    *,
    path: Path,
    key: tuple[str, str],
) -> dict:
    """Merge coherent mirrors without hiding conflicting source evidence."""
    if (
        existing["_atlas_source_identity_key"]
        != incoming["_atlas_source_identity_key"]
    ):
        raise SyncError(
            "Multiple Atlas providers claim the same current Generator slot: "
            f"{path.name} · {key[0]} · {key[1]}"
        )

    fields = (
        ("target_material_id", False),
        ("target_mesh_id", False),
        ("source_material_id", False),
        ("source_material_name", True),
        ("source_mesh_id", False),
    )
    merged = copy.deepcopy(existing)
    for field_name, fold in fields:
        left = _atlas_evidence_text(existing.get(field_name), fold=fold)
        right = _atlas_evidence_text(incoming.get(field_name), fold=fold)
        if left and right and left != right:
            raise SyncError(
                "Atlas Generator mirror has conflicting binding evidence: "
                f"{path.name} · {key[0]} · {key[1]} · {field_name}"
            )
        if not left and right:
            merged[field_name] = copy.deepcopy(incoming.get(field_name))

    left_adoption = existing.get("_atlas_source_material_adoption") or {}
    right_adoption = incoming.get("_atlas_source_material_adoption") or {}
    left_projection = _atlas_adoption_projection(left_adoption)
    right_projection = _atlas_adoption_projection(right_adoption)
    if (
        left_adoption
        and right_adoption
        and left_projection != right_projection
    ):
        raise SyncError(
            "Atlas Generator mirror has conflicting source material adoption: "
            f"{path.name} · {key[0]} · {key[1]}"
        )
    if not left_adoption and right_adoption:
        merged["_atlas_source_material_adoption"] = copy.deepcopy(
            right_adoption
        )

    for field_name, value in incoming.items():
        current = merged.get(field_name)
        if field_name not in merged or current is None or current == "":
            merged[field_name] = copy.deepcopy(value)
    return merged


def _material_cutout_ids(material: ET.Element | None) -> list[str]:
    if material is None:
        return []
    values = []
    primary = str(material.findtext("CutoutMeshID") or "").strip()
    if primary and primary != "-1":
        values.append(primary)
    values.extend(
        str(item.attrib.get("ID") or "").strip()
        for item in material.findall(
            "./SupplementalCutoutMeshIDs/CutoutMesh"
        )
        if str(item.attrib.get("ID") or "").strip() not in {"", "-1"}
    )
    return values


class SPMDocument:
    def __init__(
        self,
        path: Path,
        text: str,
        compressed: bool,
        full: bool = True,
        source_fingerprint: str | None = None,
    ):
        self.path = Path(path)
        self.text = text if full else ""
        self.compressed = compressed
        self.full = full
        self.source_fingerprint = source_fingerprint
        self.asset_names_by_id: dict[str, dict[str, str]] = {
            "Material_v8": {}, "Mesh": {},
        }
        self.asset_ids_by_name: dict[str, dict[str, str]] = {
            "Material_v8": {}, "Mesh": {},
        }
        self.asset_elements_by_id: dict[str, dict[str, ET.Element]] = {
            "Material_v8": {}, "Mesh": {},
        }
        self.pending_asset_elements: list[ET.Element] = []
        self.atlas_relation_records = (
            _atlas_target_relation_records(self.path) if full else []
        )
        self.atlas_relation_manifests = [
            copy.deepcopy(record["payload"])
            for record in self.atlas_relation_records
        ]
        self.atlas_relation_manifest = (
            _atlas_target_relation_manifest(self.path) if full else {}
        )
        self.atlas_relation_bindings: dict[tuple[str, str], dict] = {}
        self.atlas_relation_protection_bindings: dict[
            tuple[str, str], dict
        ] = {}
        self.atlas_relation_ambiguous_binding_keys: set[
            tuple[str, str]
        ] = set()
        protection_rows = self.atlas_relation_manifest.get(
            "_atlas_relation_protection_bindings"
        )
        if protection_rows is None:
            protection_rows = (
                self.atlas_relation_manifest.get("generator_connection") or {}
            ).get("bindings") or []
        for binding in protection_rows:
            if not isinstance(binding, dict):
                continue
            key = (
                str(binding.get("generator_guid") or "").strip(),
                str(binding.get("slot_prefix") or "").strip(),
            )
            if not all(key):
                continue
            if key in self.atlas_relation_ambiguous_binding_keys:
                continue
            previous = self.atlas_relation_protection_bindings.get(key)
            if previous is not None and previous != binding:
                # The disputed Provider metadata cannot authorize clone/slot
                # mutation.  Ignore only that binding and continue syncing the
                # live Generator content that does not depend on it.
                self.atlas_relation_protection_bindings.pop(key, None)
                self.atlas_relation_ambiguous_binding_keys.add(key)
                continue
            self.atlas_relation_protection_bindings[key] = binding
        if self.atlas_relation_manifest.get(
            "_atlas_relation_mutation_authorized", True
        ):
            positive_rows = (
                self.atlas_relation_manifest.get("generator_connection") or {}
            ).get("bindings") or []
            for binding in positive_rows:
                if not isinstance(binding, dict):
                    continue
                key = (
                    str(binding.get("generator_guid") or "").strip(),
                    str(binding.get("slot_prefix") or "").strip(),
                )
                if (
                    all(key)
                    and key not in self.atlas_relation_ambiguous_binding_keys
                    and key in self.atlas_relation_protection_bindings
                ):
                    self.atlas_relation_bindings[key] = binding
        self.atlas_created_slot_provenance: dict[
            tuple[str, str], dict
        ] = {}
        self.atlas_created_slot_provenance_sources: dict[
            tuple[str, str], dict
        ] = {}
        ownership_mutation_authorized = self.atlas_relation_manifest.get(
            "_atlas_relation_mutation_authorized", True
        )
        for record in self.atlas_relation_records:
            if not ownership_mutation_authorized:
                continue
            payload = record["payload"]
            try:
                current_bindings = manifest_current_generator_bindings(
                    payload
                )
                creation_provenance = (
                    manifest_generator_slot_creation_provenance(payload)
                )
            except ValueError as exc:
                raise SyncError(
                    "Atlas Generator ownership/provenance contract is "
                    "invalid: "
                    f"{record['path']} · {exc}"
                ) from exc

            historical_bindings: dict[tuple[str, str], dict] = {}
            for binding in (
                payload.get("generator_connection") or {}
            ).get("bindings") or []:
                if not isinstance(binding, dict):
                    continue
                key = _atlas_binding_key(binding)
                if key is None:
                    continue
                previous = historical_bindings.get(key)
                if previous is not None:
                    raise SyncError(
                        "Atlas target manifest has duplicate historical "
                        "Generator binding identity: "
                        f"{record['path']} · {key[0]} · {key[1]}"
                    )
                historical_bindings[key] = copy.deepcopy(binding)

            source_identity_key = _atlas_source_identity_key(record)
            adoption = payload.get("source_material_adoption")
            if adoption is not None and not isinstance(adoption, dict):
                raise SyncError(
                    "Atlas source material adoption must be an object: "
                    f"{record['path']}"
                )
            adoption = adoption or {}
            for binding in current_bindings:
                if not isinstance(binding, dict):
                    continue
                key = _atlas_binding_key(binding)
                if key is None:
                    continue
                target_material_id = normalize_generator_target_material_id(
                    binding.get("target_material_id")
                )
                target_mesh_id = normalize_generator_target_mesh_id(
                    binding.get("target_mesh_id")
                )
                if target_material_id is None or target_mesh_id is None:
                    field_name = (
                        "target_material_id"
                        if target_material_id is None
                        else "target_mesh_id"
                    )
                    raise SyncError(
                        "Atlas current Generator binding has an invalid "
                        "semantic target ID: "
                        f"{record['path']} · {key[0]} · {key[1]} · "
                        f"{field_name}"
                    )
                binding = copy.deepcopy(binding)
                binding["target_material_id"] = target_material_id
                binding["target_mesh_id"] = target_mesh_id
                historical = historical_bindings.get(key) or {}
                for field_name, fold in (
                    ("source_material_id", False),
                    ("source_material_name", True),
                    ("source_mesh_id", False),
                ):
                    left = _atlas_evidence_text(
                        historical.get(field_name), fold=fold
                    )
                    right = _atlas_evidence_text(
                        binding.get(field_name), fold=fold
                    )
                    if left and right and left != right:
                        raise SyncError(
                            "Atlas current ownership conflicts with its "
                            "historical source evidence: "
                            f"{record['path']} · {key[0]} · {key[1]} · "
                            f"{field_name}"
                        )
                enriched = copy.deepcopy(historical)
                enriched.update(copy.deepcopy(binding))
                enriched["generator_guid"] = key[0]
                enriched["slot_prefix"] = key[1]
                enriched["_atlas_source_identity_key"] = (
                    source_identity_key
                )
                enriched["_atlas_source_identity"] = copy.deepcopy(
                    record.get("source_identity") or {}
                )
                enriched["_atlas_manifest_path"] = record["path"]
                enriched["_atlas_source_material_adoption"] = (
                    copy.deepcopy(adoption)
                )
                previous = self.atlas_relation_bindings.get(key)
                if (
                    previous is None
                    or "_atlas_source_identity_key" not in previous
                ):
                    self.atlas_relation_bindings[key] = enriched
                else:
                    self.atlas_relation_bindings[key] = (
                        _merge_atlas_binding_evidence(
                            previous,
                            enriched,
                            path=self.path,
                            key=key,
                        )
                    )

            creation_keys = set()
            for slot in creation_provenance:
                if not isinstance(slot, dict):
                    continue
                key = _atlas_binding_key(slot)
                if key is None:
                    continue
                if key in creation_keys:
                    raise SyncError(
                        "Atlas target manifest has duplicate Generator slot "
                        "creation provenance: "
                        f"{record['path']} · {key[0]} · {key[1]}"
                    )
                creation_keys.add(key)
                normalized_slot = copy.deepcopy(slot)
                normalized_slot["generator_guid"] = key[0]
                normalized_slot["slot_prefix"] = key[1]
                previous = self.atlas_created_slot_provenance.get(key)
                previous_source = (
                    self.atlas_created_slot_provenance_sources.get(key) or {}
                ).get("source_identity_key")
                if previous is not None and (
                    previous_source != source_identity_key
                    or previous != normalized_slot
                ):
                    raise SyncError(
                        "Atlas target manifests have conflicting Generator "
                        "slot creation provenance: "
                        f"{self.path.name} · {key[0]} · {key[1]}"
                    )
                self.atlas_created_slot_provenance[key] = normalized_slot
                self.atlas_created_slot_provenance_sources[key] = {
                    "source_identity_key": source_identity_key,
                    "source_identity": copy.deepcopy(
                        record.get("source_identity") or {}
                    ),
                    "manifest_path": record["path"],
                }
        if full:
            self._index_assets(text)
        generators = _section_match(text, "Generators")
        if generators is None:
            raise SyncError("SPM에서 Generators 섹션을 찾지 못했습니다")
        links = _section_match(text, "Links", start=generators.end())
        self.links_missing = links is None
        try:
            self.generators_element = ET.fromstring(generators.group(0))
            self.links_element = (
                ET.fromstring(links.group(0)) if links is not None else ET.Element("Links")
            )
        except ET.ParseError as exc:
            raise SyncError(f"Generator/Link XML 파싱 실패: {self.path.name}: {exc}") from exc
        self.reindex()

    def _index_assets(self, text: str) -> None:
        section = ASSETS_SECTION_RE.search(text)
        if section is None:
            return
        try:
            assets = ET.fromstring(section.group(0))
        except ET.ParseError as exc:
            raise SyncError(f"Assets XML 파싱 실패: {self.path.name}: {exc}") from exc
        for asset in list(assets):
            kind = asset.tag
            if kind not in self.asset_names_by_id:
                continue
            asset_id = str(asset.attrib.get("ID", ""))
            asset_name = str(asset.attrib.get("Name", ""))
            if not asset_id or not asset_name:
                continue
            self.asset_names_by_id[kind][asset_id] = asset_name
            self.asset_ids_by_name[kind][asset_name.casefold()] = asset_id
            self.asset_elements_by_id[kind][asset_id] = asset

    def asset_name(self, kind: str, asset_id: str) -> str | None:
        return self.asset_names_by_id.get(kind, {}).get(str(asset_id))

    def asset_id(self, kind: str, asset_name: str) -> str | None:
        return self.asset_ids_by_name.get(kind, {}).get(str(asset_name).casefold())

    def _next_asset_id(self, kind: str) -> str:
        used = set(self.asset_names_by_id.get(kind, {}))
        numeric = [int(value) for value in used if value.isdigit()]
        candidate = max(numeric, default=-1) + 1
        while str(candidate) in used:
            candidate += 1
        return str(candidate)

    def copy_asset_from(
        self,
        source_document: "SPMDocument",
        kind: str,
        source_asset_id: str,
        copied_assets: list[dict[str, str]],
        warnings: list[str],
    ) -> str | None:
        """Copy one missing asset and recursively remap its dependencies."""
        source_asset_id = str(source_asset_id)
        source_name = source_document.asset_name(kind, source_asset_id)
        if source_name is None:
            warnings.append(f"마스터 에셋 정의 없음: {kind} ID {source_asset_id}")
            return None
        existing_id = self.asset_id(kind, source_name)
        if existing_id is not None:
            return existing_id
        source_asset = source_document.asset_elements_by_id.get(kind, {}).get(source_asset_id)
        if source_asset is None:
            warnings.append(f"마스터 에셋 XML 없음: {kind} · {source_name}")
            return None

        clone = copy.deepcopy(source_asset)
        clone.tail = None
        target_asset_id = self._next_asset_id(kind)
        clone.set("ID", target_asset_id)

        # Register before recursion so cyclic BackMaterialID references cannot
        # clone the same asset repeatedly.
        self.asset_names_by_id[kind][target_asset_id] = source_name
        self.asset_ids_by_name[kind][source_name.casefold()] = target_asset_id
        self.asset_elements_by_id[kind][target_asset_id] = clone
        self.pending_asset_elements.append(clone)
        copied_assets.append({"kind": kind, "name": source_name, "id": target_asset_id})

        if kind == "Material_v8":
            cutout = clone.find("CutoutMeshID")
            if cutout is not None and cutout.text not in (None, "", "-1"):
                remapped = self.copy_asset_from(
                    source_document, "Mesh", cutout.text, copied_assets, warnings
                )
                if remapped is not None:
                    cutout.text = remapped
            for item in clone.findall("./SupplementalCutoutMeshIDs/CutoutMesh"):
                source_mesh_id = item.attrib.get("ID")
                if source_mesh_id in (None, "", "-1"):
                    continue
                remapped = self.copy_asset_from(
                    source_document, "Mesh", source_mesh_id, copied_assets, warnings
                )
                if remapped is not None:
                    item.set("ID", remapped)
            back = clone.find("BackMaterialID")
            if back is not None and back.text not in (None, "", "-1"):
                remapped = self.copy_asset_from(
                    source_document, "Material_v8", back.text, copied_assets, warnings
                )
                if remapped is not None:
                    back.text = remapped
        return target_asset_id

    @classmethod
    def from_path(cls, path: Path, full: bool = True) -> "SPMDocument":
        path = Path(path)
        if full:
            text, compressed, fingerprint = read_spm_snapshot(path)
        else:
            text = read_spm_prefix(path)
            with path.open("rb") as handle:
                compressed = handle.read(2) == b"\x1f\x8b"
            fingerprint = None
        return cls(
            path,
            text,
            compressed,
            full=full,
            source_fingerprint=fingerprint,
        )

    def reindex(self) -> None:
        self.generators = list(self.generators_element.findall("Generator"))
        self.links = list(self.links_element.findall("Link"))
        self.by_guid = {_child_text(item, "GUID"): item for item in self.generators}
        if "" in self.by_guid:
            raise SyncError(f"GUID가 없는 Generator가 있습니다: {self.path.name}")
        if len(self.by_guid) != len(self.generators):
            raise SyncError(f"중복 Generator GUID가 있습니다: {self.path.name}")
        self.generator_index = {
            _child_text(item, "GUID"): index for index, item in enumerate(self.generators)
        }
        self.children: dict[str, list[str]] = defaultdict(list)
        self.parent: dict[str, str] = {}
        incoming: dict[str, list[str]] = defaultdict(list)
        self.link_by_pair: dict[tuple[str, str], ET.Element] = {}
        for link in self.links:
            source = _child_text(link, "SourceGUID")
            target = _child_text(link, "TargetGUID")
            self.children[source].append(target)
            incoming[target].append(source)
            self.parent[target] = source
            self.link_by_pair[(source, target)] = link
        for source in list(self.children):
            self.children[source].sort(key=self._sort_key)
        # Even when an ancestor is surplus to the mapped master tree, its
        # edge and transform still place the follower's local references.
        self.reference_guids = {self.generator_guid(ref) for ref in self.base_refs()}
        self.placement_ancestors = set(self.reference_guids)
        pending = list(self.reference_guids)
        while pending:
            for parent in incoming.get(pending.pop(), ()):
                if parent not in self.placement_ancestors:
                    self.placement_ancestors.add(parent)
                    pending.append(parent)
        self.shared_children = {guid for guid, parents in incoming.items() if len(parents) > 1}

    def governed_children(self, guid: str) -> list[str]:
        return [child for child in self.child_guids(guid) if child not in self.reference_guids]

    def removable_subtrees(self, guid: str):
        """Keep local reference paths intact while pruning their surplus side branches."""
        if guid in self.shared_children:
            raise SyncError(f"{self.path.name}: 삭제할 Generator의 부모 연결이 여러 개입니다: {guid}")
        if guid not in self.placement_ancestors:
            yield guid
        elif guid not in self.reference_guids:
            for child in self.governed_children(guid):
                yield from self.removable_subtrees(child)

    def _sort_key(self, guid: str) -> tuple[int, int]:
        generator = self.by_guid.get(guid)
        if generator is None:
            return (2**31 - 1, 2**31 - 1)
        try:
            order = int(_child_text(generator.find("Extra") or ET.Element("Extra"), "m_nOrderValue", "0"))
        except ValueError:
            order = 0
        return (order, self.generator_index.get(guid, 2**31 - 1))

    @staticmethod
    def generator_name(generator: ET.Element) -> str:
        return _child_text(generator, "Name")

    @staticmethod
    def generator_type(generator: ET.Element) -> str:
        return str(generator.attrib.get("Type", ""))

    @staticmethod
    def generator_guid(generator: ET.Element) -> str:
        return _child_text(generator, "GUID")

    def base_nodes(self) -> list[ET.Element]:
        return [item for item in self.generators if self.generator_type(item) == "Base"]

    def base_refs(self) -> list[ET.Element]:
        return [item for item in self.generators if self.generator_type(item) == "BaseRef"]

    def generator_pass(self, generator: ET.Element) -> int:
        properties = generator.find("Properties")
        raw_value = "1"
        if properties is not None:
            for prop in list(properties):
                if _property_name(prop) == GENERATION_PASS_PROPERTY:
                    raw_value = _property_value(prop).strip() or "1"
                    break
        try:
            value = int(raw_value)
        except ValueError as exc:
            raise SyncError(
                f"{self.generator_type(generator)} '{self.generator_name(generator)}'의 "
                f"Generation Pass가 정수가 아닙니다: {raw_value}"
            ) from exc
        if value < 1:
            raise SyncError(
                f"{self.generator_type(generator)} '{self.generator_name(generator)}'의 "
                f"Generation Pass는 1 이상이어야 합니다: {value}"
            )
        return value

    def set_generator_pass(self, generator: ET.Element, value: int) -> bool:
        value = int(value)
        current = self.generator_pass(generator)
        if current == value:
            return False
        properties = generator.find("Properties")
        if properties is None:
            properties = ET.SubElement(generator, "Properties")
        prop = next(
            (item for item in list(properties) if _property_name(item) == GENERATION_PASS_PROPERTY),
            None,
        )
        if prop is None:
            prop = ET.SubElement(properties, "Property")
            _set_child_text(prop, "Name", GENERATION_PASS_PROPERTY)
        _set_child_text(prop, "Value", str(value))
        return True

    def resolve_base(self, name: str) -> ET.Element | None:
        exact = [item for item in self.base_nodes() if self.generator_name(item).casefold() == str(name).casefold()]
        if len(exact) == 1:
            return exact[0]
        canonical = canonical_base_name(name)
        matches = [
            item for item in self.base_nodes()
            if canonical_base_name(self.generator_name(item)) == canonical
        ]
        return matches[0] if len(matches) == 1 else None

    def child_guids(self, guid: str) -> list[str]:
        return list(self.children.get(guid, ()))

    def descendants(self, guid: str) -> list[str]:
        found: list[str] = []
        stack = list(reversed(self.child_guids(guid)))
        seen: set[str] = set()
        while stack:
            item = stack.pop()
            if item in seen:
                continue
            seen.add(item)
            found.append(item)
            stack.extend(reversed(self.child_guids(item)))
        return found

    def subtree_count(self, guid: str) -> int:
        return 1 + len(self.descendants(guid))

    def base_ref_filter(self, generator: ET.Element) -> str:
        properties = generator.find("Properties")
        if properties is None:
            return ""
        for prop in list(properties):
            if _property_name(prop) == "Settings:Base filter":
                return _property_value(prop)
        return ""

    def refs_for_base(self, base: ET.Element) -> list[ET.Element]:
        base_name = self.generator_name(base)
        return [ref for ref in self.base_refs() if speedtree_search_matches(
            base_name, self.base_ref_filter(ref)
        )]

    def bases_for_ref(self, ref: ET.Element) -> list[ET.Element]:
        expression = self.base_ref_filter(ref)
        return [base for base in self.base_nodes() if speedtree_search_matches(
            self.generator_name(base), expression
        )]

    def base_type_signature(self, base: ET.Element) -> tuple[tuple[str, int], ...]:
        counter = Counter(
            self.generator_type(self.by_guid[guid])
            for guid in self.descendants(self.generator_guid(base))
            if guid in self.by_guid
        )
        return tuple(sorted(counter.items()))

    def integrity_errors(self) -> list[str]:
        errors: list[str] = []
        link_guids: set[str] = set()
        passes: dict[str, int] = {}
        for generator in self.generators:
            guid = self.generator_guid(generator)
            try:
                passes[guid] = self.generator_pass(generator)
            except SyncError as exc:
                errors.append(str(exc))
        for link in self.links:
            source = _child_text(link, "SourceGUID")
            target = _child_text(link, "TargetGUID")
            link_guid = _child_text(link, "GUID")
            if source not in self.by_guid:
                errors.append(f"Link source GUID 없음: {source}")
            if target not in self.by_guid:
                errors.append(f"Link target GUID 없음: {target}")
            if not link_guid:
                errors.append("GUID 없는 Link")
            elif link_guid in link_guids:
                errors.append(f"중복 Link GUID: {link_guid}")
            link_guids.add(link_guid)
        for ref in self.base_refs():
            filter_name = self.base_ref_filter(ref)
            try:
                bases = self.bases_for_ref(ref)
            except SearchSyntaxError as exc:
                errors.append(
                    f"BaseRef '{self.generator_name(ref)}'의 Base filter 검색식 오류: "
                    f"{filter_name!r} ({exc})"
                )
                continue
            if not bases:
                errors.append(
                    f"BaseRef '{self.generator_name(ref)}'의 Base filter를 찾지 못함: "
                    f"{filter_name or '<비어 있음>'}"
                )
                continue
            # Generation Pass ordering is an optional repair concern, not an
            # XML/link integrity failure. Existing authored SPM schedules must
            # not block ordinary Generator Sync or Cluster refresh.
        return errors

    def validate(self, rendered_text: str | None = None) -> None:
        """Validate only the bytes produced by an ordinary Sync operation."""
        if rendered_text is not None:
            validate_xml_text(rendered_text)

    def validate_integrity(self) -> None:
        """Run the optional full-document audit when explicitly requested."""
        errors = self.integrity_errors()
        if errors:
            raise SyncError(f"{self.path.name} 무결성 오류: " + " | ".join(errors))

    def render(self) -> str:
        if not self.full:
            raise SyncError("전체 SPM을 읽지 않은 문서는 저장할 수 없습니다")
        generators = ET.tostring(
            self.generators_element, encoding="unicode", short_empty_elements=True
        )
        links = ET.tostring(self.links_element, encoding="unicode", short_empty_elements=True)
        text = replace_section(self.text, "Generators", generators)
        text = insert_links_section(text, links) if self.links_missing else replace_section(
            text, "Links", links
        )
        text = append_assets_section(text, self.pending_asset_elements)
        return text


def repair_generation_passes(document: SPMDocument) -> list[dict[str, object]]:
    """Increase only the passes needed by SpeedTree hierarchy/reference rules.

    Existing target scheduling remains intact whenever it is valid. Base
    template children are excluded from ancestor propagation because the Base
    pass schedules Reference consumption, not the reusable template subtree.
    """
    original = {
        document.generator_guid(generator): document.generator_pass(generator)
        for generator in document.generators
    }
    reasons: dict[str, set[str]] = defaultdict(set)
    limit = max(1, len(document.generators) + 1)
    for _round in range(limit):
        changed = False
        for parent_guid, child_guids in document.children.items():
            parent = document.by_guid.get(parent_guid)
            if parent is None or document.generator_type(parent) == "Base":
                continue
            parent_pass = document.generator_pass(parent)
            for child_guid in child_guids:
                child = document.by_guid.get(child_guid)
                if child is None or document.generator_pass(child) >= parent_pass:
                    continue
                document.set_generator_pass(child, parent_pass)
                reasons[child_guid].add(
                    f"조상 {document.generator_name(parent)} pass {parent_pass}"
                )
                changed = True

        for ref in document.base_refs():
            try:
                bases = document.bases_for_ref(ref)
            except SearchSyntaxError as exc:
                raise SyncError(
                    f"BaseRef '{document.generator_name(ref)}'의 Base filter 검색식 오류: "
                    f"{document.base_ref_filter(ref)!r} ({exc})"
                ) from exc
            ref_pass = document.generator_pass(ref)
            for base in bases:
                required = ref_pass + 1
                if document.generator_pass(base) >= required:
                    continue
                document.set_generator_pass(base, required)
                reasons[document.generator_guid(base)].add(
                    f"Reference {document.generator_name(ref)} pass {ref_pass}보다 이후"
                )
                changed = True
        if not changed:
            break
    else:
        raise SyncError(
            f"{document.path.name} Generation Pass 제약에 순환이 있어 자동 보정할 수 없습니다"
        )

    adjustments: list[dict[str, object]] = []
    for generator in document.generators:
        guid = document.generator_guid(generator)
        old_pass = original[guid]
        new_pass = document.generator_pass(generator)
        if old_pass == new_pass:
            continue
        adjustments.append({
            "guid": guid,
            "name": document.generator_name(generator),
            "type": document.generator_type(generator),
            "old_pass": old_pass,
            "new_pass": new_pass,
            "reason": "; ".join(sorted(reasons.get(guid, {"의존성 제약"}))),
        })
    return adjustments


def _scale_color(color: tuple[float, float, float, float], factor: float):
    return tuple(max(0.0, min(1.0, channel * factor)) for channel in color[:3]) + (color[3],)


def base_role_color(category: str, base_name: str) -> tuple[float, float, float, float] | None:
    """Return a stable shade so same-role Bases remain visually distinct."""
    color = CATEGORY_COLORS.get(category)
    if color is None:
        return None
    token = canonical_base_name(base_name)
    if any(word in token for word in ("small", "minor", "twig")):
        factor = 0.58
    elif any(word in token for word in ("big", "large", "major", "main")):
        factor = 1.0
    elif token in {category, "leaves" if category == "leaf" else category}:
        factor = 1.0
    else:
        # Stable fallback for arbitrary names. Four separated brightness bands
        # are enough to distinguish neighboring Bases without changing role hue.
        digest = hashlib.sha256(token.encode("utf-8")).digest()[0]
        factor = (1.0, 0.86, 0.72, 0.62)[digest % 4]
    return _scale_color(color, factor)


def _ensure_generator_extra(generator: ET.Element) -> ET.Element:
    extra = generator.find("Extra")
    if extra is None:
        extra = ET.Element("Extra")
        properties = generator.find("Properties")
        index = list(generator).index(properties) if properties is not None else len(generator)
        generator.insert(index, extra)
    return extra


def set_icon_palette(
    generator: ET.Element,
    background: tuple[float, float, float, float] | None,
    preserve_foreground: bool = False,
) -> bool:
    if background is None:
        return False
    extra = _ensure_generator_extra(generator)
    expected = {
        "m_bSetBackgroundIconColor": "true",
        "m_vecBackgroundIconColor_r": _format_color(background[0]),
        "m_vecBackgroundIconColor_g": _format_color(background[1]),
        "m_vecBackgroundIconColor_b": _format_color(background[2]),
        "m_vecBackgroundIconColor_a": _format_color(background[3]),
    }
    if not preserve_foreground:
        expected.update({
            "m_bSetForegroundIconColor": "true",
            "m_vecForegroundIconColor_r": "0",
            "m_vecForegroundIconColor_g": "0",
            "m_vecForegroundIconColor_b": "0",
            "m_vecForegroundIconColor_a": "1",
        })
    changed = False
    for name, value in expected.items():
        child = extra.find(name)
        if child is None:
            child = ET.SubElement(extra, name)
            child.text = value
            changed = True
        elif (child.text or "") != value:
            child.text = value
            changed = True
    return changed


def _icon_foreground_values(generator: ET.Element):
    extra = generator.find("Extra")
    if extra is None:
        return None
    values = {
        tag: extra.findtext(tag) for tag in FOREGROUND_TAGS
    }
    return values if all(value is not None for value in values.values()) else None


def _restore_icon_foreground(
    generator: ET.Element, values: dict[str, str] | None
) -> None:
    if not values:
        return
    extra = _ensure_generator_extra(generator)
    for tag, value in values.items():
        child = extra.find(tag)
        if child is None:
            child = ET.SubElement(extra, tag)
        child.text = value


def set_icon_background(generator: ET.Element, category: str | None) -> bool:
    """Compatibility wrapper for callers that only know the role."""
    return set_icon_palette(generator, CATEGORY_COLORS.get(category))


def standardize_base_colors(
    document: SPMDocument,
    categories: dict[str, str | None],
    preserve_foreground_guids: set[str] | None = None,
    local_placement_roots: set[str] | None = None,
) -> tuple[int, list[str]]:
    updates = 0
    warnings: list[str] = []
    preserve_foreground_guids = preserve_foreground_guids or set()
    local_placement_roots = local_placement_roots or set()
    processed: set[str] = set()
    for base in document.base_nodes():
        name = document.generator_name(base)
        # Master promotion supplies all Bases. Follower Sync supplies only
        # the managed Bases, leaving independent palettes under local control.
        if name not in categories:
            continue
        category = categories[name]
        if category not in CATEGORY_COLORS:
            warnings.append(f"색 분류가 없는 Base: {name}")
            continue
        regular_color = base_role_color(category, name)
        member_guids = [document.generator_guid(base)]
        while member_guids:
            guid = member_guids.pop()
            if guid in processed or guid in local_placement_roots:
                continue
            member_guids.extend(document.governed_children(guid))
            node = document.by_guid.get(guid)
            if node is not None and set_icon_palette(
                    node, regular_color,
                    preserve_foreground=guid in preserve_foreground_guids):
                updates += 1
            processed.add(guid)
        for ref in document.refs_for_base(base):
            guid = document.generator_guid(ref)
            if guid in processed:
                continue
            if set_icon_palette(
                    ref, regular_color,
                    preserve_foreground=guid in preserve_foreground_guids):
                updates += 1
            processed.add(guid)
    return updates, warnings


def sync_generator_properties(source: ET.Element, target: ET.Element) -> tuple[int, list[str]]:
    source_props = source.find("Properties")
    target_props = target.find("Properties")
    if source_props is None:
        return 0, []
    if target_props is None:
        target_props = ET.SubElement(target, "Properties")
    target_by_name = {_property_name(item): item for item in list(target_props)}
    changes = 0
    names: list[str] = []
    for source_prop in list(source_props):
        name = _property_name(source_prop)
        if not name or is_protected_property(name):
            continue
        old = target_by_name.get(name)
        if old is not None and _normalized_xml(old) == _normalized_xml(source_prop):
            continue
        clone = copy.deepcopy(source_prop)
        if old is None:
            target_props.append(clone)
        else:
            index = list(target_props).index(old)
            clone.tail = old.tail
            target_props.remove(old)
            target_props.insert(index, clone)
        target_by_name[name] = clone
        changes += 1
        names.append(name)
    return changes, names


def _reroll_random_seeds(generator: ET.Element, salt: str) -> None:
    properties = generator.find("Properties")
    if properties is None:
        return
    for prop in list(properties):
        name = _property_name(prop)
        if not name.lower().startswith("random seeds:"):
            continue
        digest = hashlib.sha256(f"{salt}|{name}".encode("utf-8")).digest()
        value = int.from_bytes(digest[:4], "little") & 0x7FFFFFFF
        _set_child_text(prop, "Value", str(value))


def _clone_source_link(
    source_document: SPMDocument,
    source_parent: str,
    source_child: str,
    target_parent: str,
    target_child: str,
    target_parent_name: str,
    target_child_name: str,
) -> ET.Element:
    source_link = source_document.link_by_pair.get((source_parent, source_child))
    if source_link is None:
        link = ET.Element("Link")
        for tag, value in (
            ("SourceGUID", target_parent),
            ("TargetGUID", target_child),
            ("Name", f"{target_parent_name}->{target_child_name}"),
            ("GUID", _new_guid()),
            ("Hidden", "false"),
        ):
            ET.SubElement(link, tag).text = value
        ET.SubElement(link, "Extra")
        ET.SubElement(link, "Properties")
        return link
    link = copy.deepcopy(source_link)
    _set_child_text(link, "SourceGUID", target_parent)
    _set_child_text(link, "TargetGUID", target_child)
    _set_child_text(link, "Name", f"{target_parent_name}->{target_child_name}")
    _set_child_text(link, "GUID", _new_guid())
    return link


def _asset_kind_for_property(property_name: str) -> str | None:
    lowered = str(property_name or "").strip().casefold()
    if lowered.endswith(":material"):
        return "Material_v8"
    if lowered.endswith(":mesh"):
        return "Mesh"
    return None


def _asset_role(asset_name: str | None) -> str | None:
    token = str(asset_name or "").casefold()
    if "leaf" in token:
        return "leaf"
    if "cluster" in token:
        return "cluster"
    if "branch" in token or "bark" in token:
        return "branch"
    if "frond" in token:
        return "frond"
    return None


def _atlas_binding_for_property(
    source_document: SPMDocument,
    source_generator: ET.Element,
    property_name: str,
) -> dict | None:
    suffix = str(property_name or "").rsplit(":", 1)
    if len(suffix) != 2 or suffix[1].casefold() not in {"material", "mesh"}:
        return None
    return source_document.atlas_relation_bindings.get(
        (
            source_document.generator_guid(source_generator),
            suffix[0],
        )
    )


def _target_material_id_by_exact_name(
    target_document: SPMDocument,
    material_name: str,
) -> str:
    matches = [
        asset_id
        for asset_id, name in target_document.asset_names_by_id[
            "Material_v8"
        ].items()
        if name.casefold() == str(material_name).casefold()
    ]
    if len(matches) != 1:
        raise SyncError(
            "Atlas 관계 Generator를 follower에 추가하려면 원본 material이 "
            "대상 SPM에서 정확히 하나여야 합니다: "
            f"{target_document.path.name} · {material_name} · {len(matches)}개"
        )
    return matches[0]


def _atlas_binding_target_local_value(
    source_document: SPMDocument,
    target_document: SPMDocument,
    binding: dict,
    kind: str,
) -> str:
    material_name = str(binding.get("source_material_name") or "").strip()
    source_material_id = str(binding.get("source_material_id") or "").strip()
    source_mesh_id = str(binding.get("source_mesh_id") or "").strip()
    if not material_name and not source_material_id and not source_mesh_id:
        # An authored slot can already reference an adopted material when the
        # first relationship transaction sees it, so no replacement history
        # exists. The -10 selector means "all material cutouts" and needs no
        # historical cutout ordinal. Accept that case only when the adoption,
        # current binding and actual source slot agree on the material.
        adoption = binding.get("_atlas_source_material_adoption") or {}
        adopted_id = str(adoption.get("material_id") or "").strip()
        adopted_name = str(adoption.get("material_name") or "").strip()
        generator = source_document.by_guid.get(str(binding.get("generator_guid") or ""))
        properties = {} if generator is None else {
            _property_name(prop): _property_value(prop)
            for prop in generator.findall("Properties/Property")
        }
        prefix = str(binding.get("slot_prefix") or "")
        if (
            binding.get("state") == "already_connected"
            and binding.get("created_slot") is False
            and str(binding.get("target_mesh_id")) == "-10"
            and adopted_id == str(binding.get("target_material_id"))
            and adopted_name == str(binding.get("target_material_name") or "")
            and adopted_name
            and adoption.get("original_material_snapshot")
            and source_document.asset_names_by_id["Material_v8"].get(adopted_id) == adopted_name
            and properties.get(prefix + ":Material") == adopted_id
            and properties.get(prefix + ":Mesh") == "-10"
        ):
            material_name, source_material_id, source_mesh_id = adopted_name, adopted_id, "-10"
    if not material_name or not source_material_id:
        raise SyncError(
            "Atlas 관계 출력 Generator의 원본 Material provenance가 "
            "없어 follower에 안전하게 복제할 수 없습니다: "
            f"{source_document.path.name} · "
            f"{binding.get('generator_name')} · "
            f"{binding.get('slot_prefix')}"
        )
    target_material_id = _target_material_id_by_exact_name(
        target_document,
        material_name,
    )
    if kind == "Material_v8":
        return target_material_id

    if source_mesh_id == "-10":
        return source_mesh_id
    if not source_mesh_id or source_mesh_id.startswith("-"):
        raise SyncError(
            "Atlas 관계 출력 Generator의 원본 Mesh provenance가 "
            "없어 follower에 안전하게 복제할 수 없습니다: "
            f"{source_document.path.name} · "
            f"{binding.get('generator_name')} · "
            f"{binding.get('slot_prefix')}"
        )

    if "_atlas_source_material_adoption" in binding:
        adoption = binding.get("_atlas_source_material_adoption") or {}
    else:
        # Direct callers constructing a legacy binding by hand retain the
        # historical singular-manifest compatibility path.
        adoption = source_document.atlas_relation_manifest.get(
            "source_material_adoption"
        ) or {}
    if (
        str(adoption.get("material_id") or "").strip()
        == source_material_id
    ):
        source_cutouts = [
            str(value)
            for value in adoption.get("original_mesh_ids") or []
        ]
    else:
        source_cutouts = _material_cutout_ids(
            source_document.asset_elements_by_id["Material_v8"].get(
                source_material_id
            )
        )
    if source_mesh_id not in source_cutouts:
        raise SyncError(
            "Atlas 관계 manifest의 원본 Mesh가 source material cutout에 "
            "없습니다: "
            f"{source_document.path.name} · {material_name} · "
            f"{source_mesh_id} not in {source_cutouts}"
        )
    ordinal = source_cutouts.index(source_mesh_id)
    target_cutouts = _material_cutout_ids(
        target_document.asset_elements_by_id["Material_v8"].get(
            target_material_id
        )
    )
    if ordinal >= len(target_cutouts):
        raise SyncError(
            "Atlas 관계 Generator의 원본 cutout ordinal을 follower "
            "material에 적용할 수 없습니다: "
            f"{target_document.path.name} · {material_name} · "
            f"ordinal {ordinal + 1}/{len(target_cutouts)}"
        )
    return target_cutouts[ordinal]


def strip_atlas_created_variant_slots_from_clone(
    source_document: SPMDocument,
    source_generator: ET.Element,
    clone: ET.Element,
) -> list[str]:
    """Remove relationship-owned variant slots before cloning a Generator."""
    guid = source_document.generator_guid(source_generator)
    bindings = [
        provenance
        for (binding_guid, _slot), provenance
        in source_document.atlas_created_slot_provenance.items()
        if binding_guid == guid
    ]
    created_keys = {
        (str(binding.get("generator_guid") or "").strip(),
         str(binding.get("slot_prefix") or "").strip())
        for binding in bindings
    }
    bindings.extend(
        binding
        for (binding_guid, _slot), binding
        in source_document.atlas_relation_protection_bindings.items()
        if binding_guid == guid and binding.get("created_slot")
        and (binding_guid, str(binding.get("slot_prefix") or "").strip())
        not in created_keys
    )
    properties = clone.find("Properties")
    if not bindings or properties is None:
        return []
    removed = []
    authored_counts: dict[str, set[int]] = defaultdict(set)
    for binding in bindings:
        names = {
            str(value)
            for value in binding.get("created_property_names") or []
            if str(value)
        }
        names.update(
            str(binding.get(field) or "")
            for field in (
                "created_material_property",
                "created_mesh_property",
            )
            if str(binding.get(field) or "")
        )
        for prop in list(properties):
            if _property_name(prop) in names:
                removed.append(_property_name(prop))
                properties.remove(prop)
        parent_name = str(
            binding.get("variant_parent_property") or ""
        ).strip()
        before = binding.get("variant_parent_children_before")
        try:
            before = int(before)
        except (TypeError, ValueError):
            before = None
        if parent_name and before is not None:
            authored_counts[parent_name].add(before)
    for parent_name, counts in authored_counts.items():
        parent = next(
            (
                prop
                for prop in list(properties)
                if _property_name(prop) == parent_name
            ),
            None,
        )
        if parent is None:
            raise SyncError(
                "Atlas 관계 manifest가 가리키는 variant parent가 "
                f"없습니다: {source_document.path.name} · {parent_name}"
            )
        remaining_indices = []
        prefix = f"{parent_name}:"
        for prop in list(properties):
            name = _property_name(prop)
            if not name.startswith(prefix):
                continue
            index_text = name[len(prefix):].split(":", 1)[0]
            try:
                index = int(index_text)
            except (TypeError, ValueError):
                continue
            if index >= 0:
                remaining_indices.append(index)
        # Separate providers may have created slots at different moments, so
        # their recorded pre-create counts can legitimately differ. Restore
        # the earliest authored floor while retaining any non-Atlas slot that
        # remains after exact creator-owned properties are removed.
        restored_count = max(
            min(counts),
            max(remaining_indices, default=-1) + 1,
        )
        _set_child_text(
            parent,
            "MultiPropertyChildren",
            str(restored_count),
        )
    return removed


def remap_generator_asset_references(
    source_document: SPMDocument,
    target_document: SPMDocument,
    source_generator: ET.Element,
    target_generator: ET.Element,
    force: bool = False,
) -> tuple[int, list[dict[str, str]], list[str]]:
    """Translate source-local asset IDs into target-local IDs by asset name.

    ``force`` makes the source Generator's semantic asset selection
    authoritative while still translating it to a target-local ID.  Existing
    target choices remain untouched otherwise unless their current local ID is
    invalid or resolves to a conflicting semantic role.  Exact asset identity
    wins over Atlas cutout provenance; the provenance fallback is only needed
    when the same generated asset is not already present in the target.
    """
    source_properties = source_generator.find("Properties")
    target_properties = target_generator.find("Properties")
    if source_properties is None or target_properties is None:
        return 0, [], []
    target_by_name = {_property_name(item): item for item in list(target_properties)}
    updates = 0
    copied_assets: list[dict[str, str]] = []
    warnings: list[str] = []
    for source_prop in list(source_properties):
        property_name = _property_name(source_prop)
        kind = _asset_kind_for_property(property_name)
        if kind is None:
            continue
        target_prop = target_by_name.get(property_name)
        if target_prop is None:
            continue
        atlas_binding = _atlas_binding_for_property(
            source_document,
            source_generator,
            property_name,
        )
        if atlas_binding is not None:
            if not force:
                continue
            source_asset_name = source_document.asset_name(
                kind,
                _property_value(source_prop),
            )
            target_value = (
                target_document.asset_id(kind, source_asset_name)
                if source_asset_name is not None
                else None
            )
            if target_value is None:
                target_value = _atlas_binding_target_local_value(
                    source_document,
                    target_document,
                    atlas_binding,
                    kind,
                )
            current_id = _property_value(target_prop)
            if current_id != target_value:
                _set_child_text(target_prop, "Value", target_value)
                updates += 1
            continue
        source_asset_name = source_document.asset_name(kind, _property_value(source_prop))
        if source_asset_name is None:
            continue
        current_id = _property_value(target_prop)
        current_asset_name = target_document.asset_name(kind, current_id)
        source_role = _asset_role(source_asset_name)
        current_role = _asset_role(current_asset_name)
        role_conflict = (
            source_role is not None and current_role is not None
            and source_role != current_role
        )
        should_update = force or current_asset_name is None or role_conflict
        target_asset_id = target_document.asset_id(kind, source_asset_name)
        if should_update and target_asset_id is None:
            target_asset_id = target_document.copy_asset_from(
                source_document,
                kind,
                _property_value(source_prop),
                copied_assets,
                warnings,
            )
        if target_asset_id is None:
            continue
        if should_update and current_id != target_asset_id:
            _set_child_text(target_prop, "Value", target_asset_id)
            updates += 1
    return updates, copied_assets, warnings


def clone_subtree(
    source_document: SPMDocument,
    target_document: SPMDocument,
    source_guid: str,
    source_parent_guid: str,
    target_parent_guid: str,
    target_parent_level: int,
    category: str | None,
    salt: str,
    result: BaseSyncResult,
    detail_path: str = "",
) -> str | None:
    source = source_document.by_guid[source_guid]
    if source_guid in source_document.shared_children:
        raise SyncError(f"{source_document.path.name}: 복제할 Generator의 부모 연결이 여러 개입니다: {source_guid}")
    if source_document.generator_type(source) == "BaseRef":
        result.warnings.append(
            f"BaseRef는 파일별 배치이므로 자동 추가하지 않음: "
            f"{source_document.generator_name(source)}"
        )
        return None
    clone = copy.deepcopy(source)
    new_guid = _new_guid()
    _set_child_text(clone, "GUID", new_guid)
    _set_child_text(clone, "Level", str(target_parent_level + 1))
    removed_relation_slots = strip_atlas_created_variant_slots_from_clone(
        source_document,
        source,
        clone,
    )
    if removed_relation_slots:
        result.warnings.append(
            "Atlas 관계가 만든 Generator variant slot은 follower 구조 "
            "동기화에서 제외함: "
            f"{source_document.generator_name(source)} · "
            + ", ".join(sorted(removed_relation_slots))
        )
    asset_updates, copied_assets, asset_warnings = remap_generator_asset_references(
        source_document, target_document, source, clone, force=True
    )
    result.asset_reference_updates += asset_updates
    result.copied_assets.extend(copied_assets)
    for warning in asset_warnings:
        if warning not in result.warnings:
            result.warnings.append(warning)
    _reroll_random_seeds(clone, f"{salt}|{source_guid}|{new_guid}")
    set_icon_background(clone, category)
    target_document.generators_element.append(clone)

    target_parent = target_document.by_guid[target_parent_guid]
    link = _clone_source_link(
        source_document,
        source_parent_guid,
        source_guid,
        target_parent_guid,
        new_guid,
        target_document.generator_name(target_parent),
        target_document.generator_name(clone),
    )
    target_document.links_element.append(link)
    result.added_nodes += 1
    source_name = source_document.generator_name(source)
    current_path = f"{detail_path} > {source_name}" if detail_path else source_name
    result.added_node_details.append({
        "base": result.target_base,
        "name": source_name,
        "type": source_document.generator_type(source),
        "path": current_path,
        "guid": new_guid,
    })

    # Make the new node visible to recursive calls without a full rebuild.
    target_document.by_guid[new_guid] = clone
    target_document.children[target_parent_guid].append(new_guid)
    for child_guid in source_document.governed_children(source_guid):
        clone_subtree(
            source_document,
            target_document,
            child_guid,
            source_guid,
            new_guid,
            target_parent_level + 1,
            category,
            salt,
            result,
            current_path,
        )
    return new_guid


def _children_by_type(document: SPMDocument, guid: str) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = defaultdict(list)
    for child_guid in document.governed_children(guid):
        child = document.by_guid.get(child_guid)
        if child is not None:
            grouped[document.generator_type(child)].append(child_guid)
    return grouped


def _collect_subtree_details(
    document: SPMDocument,
    guid: str,
    base_name: str,
    path_prefix: str = "",
    exclude_source_baseref: bool = False,
) -> list[dict[str, str]]:
    generator = document.by_guid.get(guid)
    if generator is None:
        return []
    generator_type = document.generator_type(generator)
    if exclude_source_baseref and guid in document.reference_guids:
        return []
    name = document.generator_name(generator)
    current_path = f"{path_prefix} > {name}" if path_prefix else name
    details = [{
        "base": base_name,
        "name": name,
        "type": generator_type,
        "path": current_path,
        "guid": guid,
    }]
    for child_guid in document.child_guids(guid):
        details.extend(_collect_subtree_details(
            document,
            child_guid,
            base_name,
            current_path,
            exclude_source_baseref=exclude_source_baseref,
        ))
    return details


def remove_generator_subtree(
    document: SPMDocument,
    guid: str,
    result: BaseSyncResult,
    path_prefix: str = "",
) -> int:
    """Remove one follower-only governed Generator subtree and its links."""

    generator = document.by_guid.get(guid)
    if generator is None:
        return 0
    if document.generator_type(generator) == "BaseRef":
        result.warnings.append(
            f"BaseRef는 파일별 배치이므로 자동 삭제하지 않음: "
            f"{document.generator_name(generator)}"
        )
        return 0

    if guid in document.placement_ancestors:
        result.local_placement_details.append({
            "guid": guid, "name": document.generator_name(generator),
            "type": document.generator_type(generator), "base": result.target_base,
        })
        removable = list(document.removable_subtrees(guid))
        return sum(remove_generator_subtree(document, child, result, path_prefix) for child in removable)

    removed_guids = {guid, *document.descendants(guid)}
    shared = sorted(removed_guids & document.shared_children)
    if shared:
        raise SyncError(
            f"{document.path.name}: 삭제할 Generator의 부모 연결이 여러 개입니다: {', '.join(shared)}"
        )
    details = _collect_subtree_details(
        document,
        guid,
        result.target_base,
        path_prefix,
        exclude_source_baseref=True,
    )
    removed_count = 0
    for item in list(document.generators_element.findall("Generator")):
        item_guid = document.generator_guid(item)
        if item_guid in removed_guids:
            document.generators_element.remove(item)
            removed_count += 1
    for link in list(document.links_element.findall("Link")):
        if (
            _child_text(link, "SourceGUID") in removed_guids
            or _child_text(link, "TargetGUID") in removed_guids
        ):
            document.links_element.remove(link)
    document.reindex()
    result.removed_nodes += removed_count
    result.removed_node_details.extend(details)
    return removed_count


def _matching_target_parent(
    source_document: SPMDocument,
    target_document: SPMDocument,
    source_guid: str,
) -> ET.Element | None:
    """Find the follower parent corresponding to a source Base parent."""
    source_parent_guid = source_document.parent.get(source_guid)
    source_parent = source_document.by_guid.get(source_parent_guid or "")
    if source_parent is None:
        return None
    parent_type = source_document.generator_type(source_parent)
    candidates = [
        item for item in target_document.generators
        if target_document.generator_type(item) == parent_type
    ]
    source_name = source_document.generator_name(source_parent)
    exact = [
        item for item in candidates
        if target_document.generator_name(item).casefold() == source_name.casefold()
    ]
    if len(exact) == 1:
        return exact[0]
    return candidates[0] if len(candidates) == 1 else None


def sync_subtree(
    source_document: SPMDocument,
    target_document: SPMDocument,
    source_guid: str,
    target_guid: str,
    category: str | None,
    salt: str,
    result: BaseSyncResult,
) -> None:
    source = source_document.by_guid[source_guid]
    target = target_document.by_guid[target_guid]
    for document, guid in ((source_document, source_guid), (target_document, target_guid)):
        if guid in document.shared_children:
            raise SyncError(f"{document.path.name}: 공통 Generator의 부모 연결이 여러 개입니다: {guid}")
    result.matched_nodes += 1
    if source_document.generator_type(source) != "BaseRef":
        count, names = sync_generator_properties(source, target)
        result.property_updates += count
        result.changed_properties.extend(names)
        asset_updates, copied_assets, asset_warnings = remap_generator_asset_references(
            source_document, target_document, source, target, force=True
        )
        result.asset_reference_updates += asset_updates
        result.copied_assets.extend(copied_assets)
        for warning in asset_warnings:
            if warning not in result.warnings:
                result.warnings.append(warning)
    if set_icon_background(target, category):
        result.color_updates += 1

    source_groups = _children_by_type(source_document, source_guid)
    target_groups = _children_by_type(target_document, target_guid)
    for generator_type in sorted(set(source_groups) | set(target_groups)):
        source_children = source_groups.get(generator_type, [])
        target_children = target_groups.get(generator_type, [])
        paired = min(len(source_children), len(target_children))
        for index in range(paired):
            sync_subtree(
                source_document,
                target_document,
                source_children[index],
                target_children[index],
                category,
                salt,
                result,
            )
        for source_child in source_children[paired:]:
            try:
                parent_level = int(_child_text(target, "Level", "0"))
            except ValueError:
                parent_level = 0
            new_guid = clone_subtree(
                source_document,
                target_document,
                source_child,
                source_guid,
                target_guid,
                parent_level,
                category,
                salt,
                result,
            )
            if new_guid is not None and target_children:
                # Matched siblings keep their local order values. A new
                # sibling must still follow them when the saved SPM reopens.
                last_order = target_document._sort_key(target_children[-1])[0]
                if source_document._sort_key(source_child)[0] < last_order:
                    extra = _ensure_generator_extra(target_document.by_guid[new_guid])
                    _set_child_text(extra, "m_nOrderValue", str(last_order))
        for target_child in target_children[paired:]:
            remove_generator_subtree(target_document, target_child, result)


def _set_base_ref_filter(generator: ET.Element, value: str) -> bool:
    properties = generator.find("Properties")
    if properties is None:
        return False
    for prop in list(properties):
        if _property_name(prop) == "Settings:Base filter":
            if _property_value(prop) == value:
                return False
            _set_child_text(prop, "Value", value)
            return True
    return False


def _refresh_links_for_generators(document: SPMDocument, guids: set[str]) -> None:
    for link in document.links:
        source_guid = _child_text(link, "SourceGUID")
        target_guid = _child_text(link, "TargetGUID")
        if source_guid not in guids and target_guid not in guids:
            continue
        source = document.by_guid.get(source_guid)
        target = document.by_guid.get(target_guid)
        if source is not None and target is not None:
            _set_child_text(
                link,
                "Name",
                f"{document.generator_name(source)}->{document.generator_name(target)}",
            )


def _export_safe_name_token(value: str) -> str:
    ascii_value = unicodedata.normalize("NFKD", str(value or "")).encode(
        "ascii", "ignore"
    ).decode("ascii")
    token = re.sub(r"[^A-Za-z0-9]+", "_", ascii_value).strip("_")
    if not token:
        token = "Base"
    if token[0].isdigit():
        token = "Base_" + token
    return token


def _hierarchy_sort_key(document: SPMDocument, guid: str) -> tuple:
    path: list[int] = []
    current = guid
    seen: set[str] = set()
    while current in document.parent and current not in seen:
        seen.add(current)
        parent = document.parent[current]
        siblings = document.child_guids(parent)
        try:
            path.append(siblings.index(current))
        except ValueError:
            path.append(document.generator_index.get(current, 2**31 - 1))
        current = parent
    return tuple(reversed(path)) + (document.generator_index.get(guid, 2**31 - 1),)


def standardize_base_ref_names(
    document: SPMDocument,
) -> list[dict[str, str]]:
    """Give BaseRefs deterministic, export-safe names without touching Bases.

    The Base filter is read only.  Base names, Base GUIDs, and BaseRef filter
    values remain byte-for-byte unchanged; only BaseRef Name and link display
    names are updated.
    """
    refs = document.base_refs()
    occupied = {
        document.generator_name(item).casefold()
        for item in document.generators
        if document.generator_type(item) != "BaseRef"
    }
    groups: dict[str, list[ET.Element]] = defaultdict(list)
    labels: dict[str, str] = {}
    for ref in refs:
        filter_name = document.base_ref_filter(ref)
        base = document.resolve_base(filter_name)
        base_name = document.generator_name(base) if base is not None else filter_name
        token = _export_safe_name_token(base_name or "Unmapped")
        key = token.casefold()
        groups[key].append(ref)
        labels[key] = token

    renames: list[dict[str, str]] = []
    renamed_guids: set[str] = set()
    for key in sorted(groups):
        token = labels[key]
        refs_in_group = sorted(
            groups[key],
            key=lambda item: _hierarchy_sort_key(document, document.generator_guid(item)),
        )
        number = 1
        for ref in refs_in_group:
            while True:
                candidate = f"Ref_{token}_{number:03d}"
                number += 1
                if candidate.casefold() not in occupied:
                    break
            occupied.add(candidate.casefold())
            old_name = document.generator_name(ref)
            if old_name == candidate:
                continue
            _set_child_text(ref, "Name", candidate)
            guid = document.generator_guid(ref)
            renamed_guids.add(guid)
            renames.append({
                "guid": guid,
                "base": document.generator_name(document.resolve_base(document.base_ref_filter(ref)))
                if document.resolve_base(document.base_ref_filter(ref)) is not None
                else document.base_ref_filter(ref),
                "old": old_name,
                "new": candidate,
            })
    _refresh_links_for_generators(document, renamed_guids)
    return renames


def suggest_base_map(
    source_document: SPMDocument,
    target_document: SPMDocument,
    source_categories: dict[str, str | None] | None = None,
) -> dict[str, str | None]:
    source_categories = source_categories or {}
    source_bases = source_document.base_nodes()
    result: dict[str, str | None] = {}
    for target_base in target_document.base_nodes():
        target_name = target_document.generator_name(target_base)
        exact = source_document.resolve_base(target_name)
        if exact is not None:
            result[target_name] = source_document.generator_name(exact)
            continue
        category = classify_base_name(target_name)
        category_candidates = []
        for source_base in source_bases:
            source_name = source_document.generator_name(source_base)
            source_category = (
                source_categories.get(source_name)
                or source_categories.get(canonical_base_name(source_name))
                or classify_base_name(source_name)
            )
            if source_category == category and category is not None:
                category_candidates.append(source_base)
        if len(category_candidates) == 1:
            result[target_name] = source_document.generator_name(category_candidates[0])
            continue
        signature = target_document.base_type_signature(target_base)
        signature_candidates = [
            source_base for source_base in source_bases
            if source_document.base_type_signature(source_base) == signature
        ]
        result[target_name] = (
            source_document.generator_name(signature_candidates[0])
            if len(signature_candidates) == 1
            else None
        )
    return result


def source_base_categories(
    source_document: SPMDocument,
    overrides: dict[str, str | None] | None = None,
) -> dict[str, str | None]:
    overrides = overrides or {}
    result: dict[str, str | None] = {}
    for base in source_document.base_nodes():
        name = source_document.generator_name(base)
        result[name] = overrides.get(
            name, overrides.get(canonical_base_name(name), classify_base_name(name))
        )
    return result


def tree_shape_radius(document: SPMDocument) -> float | None:
    """Return the authoring radius used by SpeedTree's root generator."""
    tree = next(
        (item for item in document.generators if document.generator_type(item) == "Tree"),
        None,
    )
    if tree is None:
        return None
    for prop in tree.findall("./Properties/Property"):
        if _property_name(prop).strip().casefold() != "shape:radius":
            continue
        try:
            value = float(_property_value(prop))
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None
    return None


def assess_scale_risk(
    master_document: SPMDocument,
    target_document: SPMDocument,
) -> dict[str, object]:
    """Classify small-master → large-target generator multiplication risk."""
    master_radius = tree_shape_radius(master_document)
    target_radius = tree_shape_radius(target_document)
    if master_radius is None or target_radius is None:
        return {}
    ratio = target_radius / master_radius
    if ratio >= SCALE_RISK_BLOCK_RATIO:
        level = "blocked"
    elif ratio >= SCALE_RISK_WARN_RATIO:
        level = "warning"
    else:
        level = "safe"
    return {
        "level": level,
        "ratio": ratio,
        "master_radius": master_radius,
        "target_radius": target_radius,
        "warn_ratio": SCALE_RISK_WARN_RATIO,
        "block_ratio": SCALE_RISK_BLOCK_RATIO,
    }


def build_sync_plan(
    master_path: Path,
    target_path: Path,
    base_map: dict[str, str | None],
    base_categories: dict[str, str | None] | None = None,
    master_document: SPMDocument | None = None,
    target_document: SPMDocument | None = None,
) -> SyncPlan:
    master_path = Path(master_path)
    target_path = Path(target_path)
    source = master_document or SPMDocument.from_path(master_path, full=True)
    target = target_document or SPMDocument.from_path(target_path, full=True)
    if target.path.absolute() != target_path.absolute():
        raise SyncError(
            f"대상 문서 경로가 동기화 요청과 다릅니다: "
            f"{target.path} != {target_path}"
        )
    original_target_text = target.text
    legacy_cluster_guids = set(
        inspect_legacy_cluster_state(target_path)[
            "classified_generator_guids"
        ]
    )
    legacy_foregrounds = {
        guid: _icon_foreground_values(target.by_guid[guid])
        for guid in legacy_cluster_guids if guid in target.by_guid
    }
    categories = source_base_categories(source, base_categories)
    plan = SyncPlan(master=str(master_path), target=str(target_path), compressed=target.compressed)
    plan.scale_risk = assess_scale_risk(source, target)

    target_names = {target.generator_name(base) for base in target.base_nodes()}
    for target_name in sorted(target_names, key=str.casefold):
        if target_name not in base_map:
            plan.mapping_required.append(target_name)

    used_source: set[str] = set()
    for target_name, source_name in base_map.items():
        if source_name in (None, "", "__independent__"):
            continue
        target_base = target.resolve_base(target_name)
        source_base = source.resolve_base(source_name)
        if target_base is None:
            plan.mapping_required.append(f"대상 Base 없음: {target_name}")
            continue
        if source_base is None:
            plan.mapping_required.append(f"마스터 Base 없음: {source_name}")
            continue
        resolved_source_name = source.generator_name(source_base)
        category = categories.get(resolved_source_name)
        # Base mapping is the structural contract.  A role category only
        # standardizes editor icon colors; unknown/custom Base names must still
        # synchronize and keep their existing/source palette.
        used_source.add(resolved_source_name)
        result = BaseSyncResult(
            source_base=resolved_source_name,
            target_base=target.generator_name(target_base),
            category=category,
        )
        sync_subtree(
            source,
            target,
            source.generator_guid(source_base),
            target.generator_guid(target_base),
            category,
            f"{target_path}|{target.generator_name(target_base)}",
            result,
        )
        plan.base_results.append(result)

    # A master Base with no governed counterpart is additive: create the Base
    # itself and its subtree under the matching follower Tree/root generator.
    for source_base in source.base_nodes():
        source_name = source.generator_name(source_base)
        if source_name in used_source:
            continue
        category = categories.get(source_name)
        # New master Bases are additive even when their names do not encode one
        # of the optional leaf/branch/end color roles.
        existing_name = [
            base for base in target.base_nodes()
            if canonical_base_name(target.generator_name(base)) == canonical_base_name(source_name)
        ]
        if existing_name:
            plan.mapping_required.append(f"새 Base 이름 충돌: {source_name}")
            continue
        target_parent = _matching_target_parent(
            source, target, source.generator_guid(source_base)
        )
        if target_parent is None:
            plan.mapping_required.append(f"새 Base를 연결할 부모 없음: {source_name}")
            continue
        try:
            parent_level = int(_child_text(target_parent, "Level", "0"))
        except ValueError:
            parent_level = 0
        result = BaseSyncResult(
            source_base=source_name,
            target_base=source_name,
            category=category,
            created_base=True,
        )
        new_guid = clone_subtree(
            source,
            target,
            source.generator_guid(source_base),
            source.parent[source.generator_guid(source_base)],
            target.generator_guid(target_parent),
            parent_level,
            category,
            f"{target_path}|new-base|{source_name}",
            result,
        )
        if new_guid is None:
            plan.mapping_required.append(f"새 Base 추가 실패: {source_name}")
            continue
        plan.base_results.append(result)
        plan.added_base_mappings[source_name] = source_name
        used_source.add(source_name)

    target.reindex()
    plan.pass_adjustments = repair_generation_passes(target)
    plan.reference_renames = standardize_base_ref_names(target)
    target_color_categories: dict[str, str | None] = {}
    for item in plan.base_results:
        target_color_categories[item.target_base] = item.category
    # sync_subtree applies the role palette while copying settings. Restore
    # the exact receipt-owned foreground observed at transaction start before
    # the final background-only palette pass. Drifted/user-edited foregrounds
    # are preserved as-is; this is not an automatic marker repair.
    for guid, values in legacy_foregrounds.items():
        node = target.by_guid.get(guid)
        if node is not None:
            _restore_icon_foreground(node, values)
    target_color_updates, color_warnings = standardize_base_colors(
        target,
        target_color_categories,
        preserve_foreground_guids=legacy_cluster_guids,
        local_placement_roots={
            detail["guid"] for result in plan.base_results for detail in result.local_placement_details
        },
    )
    plan.target_color_updates = target_color_updates
    plan.warnings.extend(color_warnings)
    plan.unmapped_source_bases = [
        source.generator_name(base) for base in source.base_nodes()
        if source.generator_name(base) not in used_source
    ]
    target.validate()
    rendered = target.render()
    target.validate(rendered)
    plan.patched_text = rendered
    plan.changed = rendered != original_target_text
    return plan


def standardize_master_document(
    master_path: Path,
    base_categories: dict[str, str | None] | None = None,
) -> tuple[SPMDocument, str, int, list[dict[str, str]], list[str]]:
    document = SPMDocument.from_path(master_path, full=True)
    categories = source_base_categories(document, base_categories)
    reference_renames = standardize_base_ref_names(document)
    legacy_cluster_guids = set(
        inspect_legacy_cluster_state(master_path)[
            "classified_generator_guids"
        ]
    )
    updates, warnings = standardize_base_colors(
        document,
        categories,
        preserve_foreground_guids=legacy_cluster_guids,
    )
    document.reindex()
    document.validate()
    rendered = document.render()
    document.validate(rendered)
    # Followers should read the standardized source in the same transaction.
    standardized = SPMDocument(
        Path(master_path),
        rendered,
        document.compressed,
        full=True,
        source_fingerprint=document.source_fingerprint,
    )
    return standardized, rendered, updates, reference_renames, warnings


def base_sync_signature(
    document: SPMDocument,
    base_categories: dict[str, str | None] | None = None,
) -> str:
    categories = source_base_categories(document, base_categories)
    payload: list[object] = []
    for base in sorted(document.base_nodes(), key=lambda item: document.generator_name(item).casefold()):
        base_name = document.generator_name(base)
        category = categories.get(base_name)

        def visit(guid: str) -> dict[str, object]:
            generator = document.by_guid[guid]
            props = []
            properties = generator.find("Properties")
            if properties is not None:
                for prop in list(properties):
                    if not is_protected_property(_property_name(prop)):
                        props.append(_normalized_xml(prop))
            return {
                "type": document.generator_type(generator),
                "properties": props,
                "children": [visit(child) for child in document.governed_children(guid)],
            }

        payload.append({"base": canonical_base_name(base_name), "category": category,
                        "tree": visit(document.generator_guid(base))})
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _managed_target_payload(
    target_document: SPMDocument,
    target_guid: str,
    source_document: SPMDocument,
    source_guid: str | None = None,
) -> dict[str, object]:
    """Hash all master-governed follower structure, including new extras."""

    target = target_document.by_guid[target_guid]
    properties = []
    target_properties = target.find("Properties")
    if target_properties is not None:
        for prop in list(target_properties):
            if not is_protected_property(_property_name(prop)):
                properties.append(_normalized_xml(prop))
    children = []
    target_groups = _children_by_type(target_document, target_guid)
    source_groups = _children_by_type(source_document, source_guid) if source_guid else {}
    for generator_type in sorted(target_groups):
        matches = source_groups.get(generator_type, [])
        for index, child in enumerate(target_groups[generator_type]):
            if index < len(matches):
                children.append(_managed_target_payload(
                    target_document, child, source_document, matches[index]
                ))
            else:
                for removable in target_document.removable_subtrees(child):
                    children.append(_managed_target_payload(target_document, removable, source_document))
    return {
        "type": target_document.generator_type(target),
        "properties": properties,
        "children": children,
    }


def target_sync_signature(
    source_document: SPMDocument,
    target_document: SPMDocument,
    base_map: dict[str, str | None],
) -> str:
    """Hash only the follower data governed by the master.

    Extra governed structure is included so a new follower subtree immediately
    reports a pending master normalization.  Protected identity, asset, and
    BaseRef placement data remain excluded.
    """
    payload = []
    for target_name, source_name in sorted(base_map.items(), key=lambda item: item[0].casefold()):
        if source_name in (None, "", "__independent__"):
            continue
        source_base = source_document.resolve_base(source_name)
        target_base = target_document.resolve_base(target_name)
        if source_base is None or target_base is None:
            payload.append({"target": target_name, "source": source_name, "missing_base": True})
            continue
        payload.append({
            "target": canonical_base_name(target_name),
            "source": canonical_base_name(source_name),
            "tree": _managed_target_payload(
                target_document, target_document.generator_guid(target_base),
                source_document, source_document.generator_guid(source_base),
            ),
        })
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _structure_delta(
    source_document: SPMDocument,
    target_document: SPMDocument,
    source_guid: str,
    target_guid: str,
    source_base_name: str = "",
    target_base_name: str = "",
    missing_details: list[dict[str, str]] | None = None,
    remove_details: list[dict[str, str]] | None = None,
    local_details: list[dict[str, str]] | None = None,
) -> tuple[int, int, int, int]:
    common = 1
    missing = 0
    remove = 0
    local = 0
    source_groups = _children_by_type(source_document, source_guid)
    target_groups = _children_by_type(target_document, target_guid)
    for generator_type in sorted(set(source_groups) | set(target_groups)):
        source_children = source_groups.get(generator_type, [])
        target_children = target_groups.get(generator_type, [])
        paired = min(len(source_children), len(target_children))
        for index in range(paired):
            child_common, child_missing, child_remove, child_local = _structure_delta(
                source_document, target_document,
                source_children[index], target_children[index],
                source_base_name, target_base_name,
                missing_details, remove_details, local_details,
            )
            common += child_common
            missing += child_missing
            remove += child_remove
            local += child_local
        for source_child in source_children[paired:]:
            details = _collect_subtree_details(
                source_document,
                source_child,
                source_base_name,
                exclude_source_baseref=True,
            )
            missing += len(details)
            if missing_details is not None:
                missing_details.extend(details)
        for target_child in target_children[paired:]:
            if target_child in target_document.placement_ancestors:
                local += 1
                if local_details is not None:
                    node = target_document.by_guid[target_child]
                    local_details.append({
                        "guid": target_child, "base": target_base_name,
                        "name": target_document.generator_name(node),
                        "type": target_document.generator_type(node),
                    })
            for removable in target_document.removable_subtrees(target_child):
                details = _collect_subtree_details(target_document, removable, target_base_name)
                remove += len(details)
                if remove_details is not None:
                    remove_details.extend(details)
    return common, missing, remove, local


def compare_base_structure(
    source_document: SPMDocument,
    target_document: SPMDocument,
    base_map: dict[str, str | None],
    include_details: bool = False,
) -> dict[str, object]:
    totals = {
        "common": 0, "missing": 0,
        # Backward-compatible fields.  Reverse synchronization is forbidden.
        "master_sync": 0,
        "target_local": 0,
        "remove": 0,
        "mapping_errors": 0, "missing_bases": 0,
    }
    if include_details:
        totals["missing_details"] = []
        totals["master_sync_details"] = []
        totals["target_local_details"] = []
        totals["remove_details"] = []
    used_source: set[str] = set()
    for target_name, source_name in base_map.items():
        if source_name in (None, "", "__independent__"):
            continue
        source_base = source_document.resolve_base(source_name)
        target_base = target_document.resolve_base(target_name)
        if source_base is None or target_base is None:
            totals["mapping_errors"] += 1
            continue
        used_source.add(source_document.generator_name(source_base))
        common, missing, remove, local = _structure_delta(
            source_document, target_document,
            source_document.generator_guid(source_base),
            target_document.generator_guid(target_base),
            source_document.generator_name(source_base),
            target_document.generator_name(target_base),
            totals.get("missing_details") if include_details else None,
            totals.get("remove_details") if include_details else None,
            totals.get("target_local_details") if include_details else None,
        )
        totals["common"] += common
        totals["missing"] += missing
        totals["remove"] += remove
        totals["target_local"] += local
    for source_base in source_document.base_nodes():
        source_name = source_document.generator_name(source_base)
        if source_name not in used_source:
            totals["missing_bases"] += 1
            details = _collect_subtree_details(
                source_document,
                source_document.generator_guid(source_base),
                source_name,
                exclude_source_baseref=True,
            )
            totals["missing"] += len(details)
            if include_details:
                totals["missing_details"].extend(details)
    return totals


def default_manifest() -> dict:
    return {"version": 1, "groups": [], "independent": []}


def load_manifest_snapshot(folder: Path) -> tuple[dict, str | None]:
    """Load one stable manifest snapshot and its exact on-disk fingerprint."""

    folder = Path(folder)
    path = folder / MANIFEST_NAME
    if manifest_publication.has_pending(path):
        with InterprocessMutex(path, timeout=10).acquire():
            manifest_publication.recover_pending(path)
    raw = None
    for _attempt in range(2):
        try:
            before = path.stat()
            with manifest_publication.open_committed(path) as stream:
                candidate = stream.read()
            after = path.stat()
        except FileNotFoundError:
            if not path.exists():
                return default_manifest(), None
            continue
        except OSError as exc:
            raise SyncError(
                f"관계 설정 파일을 읽을 수 없습니다: {path}: {exc}"
            ) from exc
        if (
            before.st_size,
            before.st_mtime_ns,
        ) == (
            after.st_size,
            after.st_mtime_ns,
        ):
            raw = candidate
            break
    if raw is None:
        raise SyncError(f"읽는 동안 관계 설정 파일이 변경되었습니다: {path}")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SyncError(f"관계 설정 파일을 읽을 수 없습니다: {path}: {exc}") from exc
    data.setdefault("version", 1)
    data.setdefault("groups", [])
    data.setdefault("independent", [])
    return data, hashlib.sha256(raw).hexdigest()


def load_manifest(folder: Path) -> dict:
    manifest, _fingerprint = load_manifest_snapshot(folder)
    return manifest


def _assert_manifest_unchanged(
    folder: Path,
    expected_fingerprint: str | None,
    stage="preflight",
) -> None:
    _assert_version(Path(folder) / MANIFEST_NAME, expected_fingerprint, stage)


def _manifest_bytes(manifest: dict) -> bytes:
    # Preserve the native newlines previously produced by Path.write_text.
    return (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").replace("\n", os.linesep).encode("utf-8")


_UNCONDITIONAL_MANIFEST = object()


def save_manifest(folder: Path, manifest: dict, *, expected_fingerprint=_UNCONDITIONAL_MANIFEST) -> Path:
    folder = Path(folder)
    path = folder / MANIFEST_NAME
    payload = _manifest_bytes(manifest)
    with InterprocessMutex(path, timeout=10).acquire():
        if manifest_publication.has_pending(path):
            manifest_publication.recover_pending(path)
        if expected_fingerprint is not _UNCONDITIONAL_MANIFEST:
            _assert_version(path, expected_fingerprint, "publish")
            if expected_fingerprint is not None:
                observed = manifest_publication.publish_existing(path, expected_fingerprint, payload)
                if observed != expected_fingerprint:
                    raise _conflict(path, expected_fingerprint, observed, "publish")
                return path

        temporary = folder / f".{MANIFEST_NAME}.{uuid.uuid4().hex}.tmp"
        try:
            temporary.write_bytes(payload)
            if expected_fingerprint is None:
                # An external program may create the manifest after the check.
                try:
                    if os.name == "nt":
                        os.rename(temporary, path)
                    else:
                        os.link(temporary, path)
                except FileExistsError as exc:
                    raise _conflict(path, None, _fingerprint_or_absent(path), "publish") from exc
            else:
                os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    return path


def relation_index(manifest: dict) -> dict[str, dict]:
    result: dict[str, dict] = {}
    for group in manifest.get("groups", []):
        master = group.get("master", "")
        if master:
            result[master] = {"role": "master", "master": master, "group": group}
        for follower in group.get("followers", []):
            name = follower.get("file", "")
            if name:
                result[name] = {
                    "role": "follower", "master": master,
                    "group": group, "follower": follower,
                }
    for name in manifest.get("independent", []):
        result[name] = {"role": "independent", "master": None}
    return result


def assignment_relation(manifest: dict, filename: str) -> tuple:
    """Ownership and confirmed mapping, independent of sync history."""
    relations = []
    for group in manifest.get("groups", []):
        if group.get("master") == filename:
            relations.append(("master", filename))
        for row in group.get("followers", []):
            if row.get("file") == filename:
                relations.append((
                    "follower", group["master"], row.get("base_map"), row.get("base_map_confirmed")
                ))
    if filename in manifest.get("independent", []):
        relations.append(("independent",))
    if len(relations) > 1:
        raise SyncError(f"{filename}의 계보에 소유자가 여러 개 있습니다. 관계 설정을 확인하세요.")
    return relations[0] if relations else ("unassigned",)


def _remove_relation(manifest: dict, filename: str) -> None:
    manifest["independent"] = [item for item in manifest.get("independent", []) if item != filename]
    new_groups = []
    for group in manifest.get("groups", []):
        if group.get("master") == filename:
            # Existing followers become unassigned instead of silently independent.
            continue
        group["followers"] = [
            item for item in group.get("followers", []) if item.get("file") != filename
        ]
        new_groups.append(group)
    manifest["groups"] = new_groups


def set_master(manifest: dict, filename: str) -> dict:
    if assignment_relation(manifest, filename) == ("master", filename):
        return manifest
    _remove_relation(manifest, filename)
    manifest.setdefault("groups", []).append({
        "master": filename,
        "base_categories": {},
        "followers": [],
    })
    return manifest


def promote_master(
    folder: Path,
    filename: str,
    verify_callback=None,
    *,
    assignments=(),
    expected_manifest: dict | None = None,
) -> dict:
    """Promote one SPM and standardize its master-side Base data immediately."""

    folder = Path(folder)
    master_path = folder / filename
    if not master_path.is_file():
        raise SyncError(f"마스터 SPM이 없습니다: {master_path}")

    manifest, manifest_fingerprint = load_manifest_snapshot(folder)
    if expected_manifest is not None and manifest != expected_manifest:
        raise SyncError(f"승격 직전에 관계 설정이 변경되었습니다: {filename}")
    was_master = assignment_relation(manifest, filename) == ("master", filename)
    if was_master and assignments:
        manifest = save_follower_assignments(folder, manifest, manifest_fingerprint, filename, assignments)
        return {
            "manifest": manifest, "master": str(master_path), "changed": False,
            "color_updates": 0, "reference_renames": [], "warnings": [], "backup_dir": None,
        }
    set_master(manifest, filename)
    assign_confirmed_followers(manifest, filename, assignments)
    group = find_group(manifest, filename)
    document, rendered, color_updates, reference_renames, warnings = (
        standardize_master_document(master_path, group.get("base_categories"))
    )
    if not was_master:
        group["base_categories"] = source_base_categories(document)
    original_text, compressed, current_fingerprint = read_spm_snapshot(
        master_path
    )
    if current_fingerprint != document.source_fingerprint:
        raise _conflict(master_path, document.source_fingerprint, current_fingerprint, "preflight")
    changed = rendered != original_text

    validate_xml_text(rendered)
    check = SPMDocument(master_path, rendered, compressed, full=True)
    check.validate()

    _assert_spm_unchanged({
        master_path: document.source_fingerprint,
    })
    _assert_manifest_unchanged(folder, manifest_fingerprint)

    if was_master and not changed:
        return {
            "manifest": manifest, "master": str(master_path), "changed": False,
            "color_updates": color_updates, "reference_renames": reference_renames,
            "warnings": warnings, "backup_dir": None,
        }

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup_dir = folder / BACKUP_SUBDIR / f"master_promotion_{stamp}"
    backup_dir.mkdir(parents=True, exist_ok=False)
    master_backup = backup_dir / f"01_{filename}"
    _copy_verified_backup(master_path, master_backup, document.source_fingerprint)
    manifest_path = folder / MANIFEST_NAME
    manifest_backup = backup_dir / f"00_{MANIFEST_NAME}"
    if manifest_fingerprint is not None:
        _copy_verified_backup(manifest_path, manifest_backup, manifest_fingerprint)

    writes = _SyncWrites()
    current_master = document.source_fingerprint
    try:
        if changed:
            _assert_manifest_unchanged(folder, manifest_fingerprint)
            payload = _spm_bytes(rendered, compressed)
            current_master = writes.publish(master_path, document.source_fingerprint, payload, master_backup)
            written, written_compressed = read_spm_text(master_path)
            if written != rendered or written_compressed != compressed:
                _assert_version(master_path, current_master, "verify")
                raise SyncError(f"저장 후 바이트 검증 실패: {filename}")
            SPMDocument(master_path, written, compressed, full=True).validate()
            if verify_callback is not None:
                verify_callback(master_path)
        _assert_version(master_path, current_master, "verify")
        _assert_manifest_unchanged(folder, manifest_fingerprint)
        if not was_master:
            save_manifest(folder, manifest, expected_fingerprint=manifest_fingerprint)
    except Exception as exc:
        writes.rollback(exc)
        raise

    return {
        "manifest": manifest,
        "master": str(master_path),
        "changed": changed,
        "color_updates": color_updates,
        "reference_renames": reference_renames,
        "warnings": warnings,
        "backup_dir": str(backup_dir),
    }


def set_independent(manifest: dict, filenames: list[str]) -> dict:
    for filename in filenames:
        _remove_relation(manifest, filename)
        manifest.setdefault("independent", []).append(filename)
    manifest["independent"] = sorted(set(manifest["independent"]), key=str.casefold)
    return manifest


def validate_follower_selection(manifest: dict, filenames: set[str]) -> None:
    for group in manifest.get("groups", []):
        children = group.get("followers") or []
        master = group.get("master")
        if master in filenames and any(child.get("file") not in filenames for child in children):
            raise SyncError(
                f"{master}에는 연결된 자식이 {len(children)}개 있습니다. "
                "자식의 기존 매핑을 보존하려면 먼저 각 자식을 다른 마스터에 "
                "재연결하거나 독립으로 지정한 뒤 다시 시도하세요."
            )


def assign_follower(
    manifest: dict,
    master: str,
    filename: str,
    base_map: dict[str, str | None],
    confirmed: bool = True,
) -> dict:
    if filename == master:
        raise SyncError(f"마스터를 자신의 자식으로 연결할 수 없습니다: {master}")
    group = find_group(manifest, master)
    validate_follower_selection(manifest, {filename})
    if assignment_relation(manifest, filename) == ("follower", master, base_map, confirmed):
        return manifest
    _remove_relation(manifest, filename)
    group.setdefault("followers", []).append({
        "file": filename,
        "base_map": base_map,
        "base_map_confirmed": bool(confirmed),
        "last_sync": None,
        "last_master_hash": None,
        "last_target_hash": None,
    })
    group["followers"].sort(key=lambda item: item.get("file", "").casefold())
    return manifest


def assign_confirmed_followers(manifest: dict, master: str, assignments) -> None:
    """Move explicitly mapped children before demoting an emptied source group."""
    names = {name for name, _mapping in assignments}
    if master in names or len(names) != len(assignments):
        raise SyncError("자식 연결 대상에 마스터 자신 또는 중복된 파일이 있습니다.")
    validate_follower_selection(manifest, names)
    for name in names | {master}:
        assignment_relation(manifest, name)
    masters = {group.get("master") for group in manifest.get("groups", [])}
    for name, mapping in sorted(assignments, key=lambda entry: entry[0] in masters):
        assign_follower(manifest, master, name, mapping)


def save_follower_assignments(folder, manifest, fingerprint, master, assignments) -> dict:
    updated = copy.deepcopy(manifest)
    assign_confirmed_followers(updated, master, assignments)
    _assert_manifest_unchanged(folder, fingerprint)
    if updated != manifest:
        save_manifest(folder, updated, expected_fingerprint=fingerprint)
    return updated


def scan_exact_folders(
    scan_candidates,
    sk_only: bool = False,
    *,
    verify_physical: bool = True,
    registry_only: bool = False,
    progress_callback=None,
) -> list[dict]:
    """Scan only the explicitly supplied production folders."""
    scan_candidates = [Path(path) for path in scan_candidates]
    missing = [path for path in scan_candidates if not path.is_dir()]
    if missing:
        raise SyncError(f"나무 폴더가 없습니다: {missing[0]}")
    scan_candidates = sorted(
        dict.fromkeys(scan_candidates), key=lambda path: str(path).casefold()
    )
    folders: list[dict] = []
    total_candidates = len(scan_candidates)
    for index, folder in enumerate(scan_candidates, start=1):
        if progress_callback:
            progress_callback(
                f"폴더 검사 {index}/{total_candidates} · {folder.name}",
                int(100 * (index - 1) / max(1, total_candidates)),
            )
        try:
            files = list(folder.iterdir())
        except OSError:
            continue
        spms = sorted(
            [
                path for path in files
                if (not sk_only or path.name.lower().startswith("sk_"))
                and is_active_spm(path)
            ],
            key=lambda item: item.name.casefold(),
        )
        cluster_blends = json.loads(json.dumps(
            discover_cluster_blend_relations(
                folder,
                verify_physical=verify_physical,
                registry_only=registry_only,
            ),
            default=str,
        ))
        if not spms and not cluster_blends:
            continue
        manifest = load_manifest(folder)
        relations = relation_index(manifest)
        candidates = [
            path.name for path in spms
            if path.stem.lower().endswith("_01") and path.name not in relations
        ]
        folders.append({
            "folder": str(folder),
            "spms": [path.name for path in spms],
            "manifest": manifest,
            "relations": relations,
            "master_candidates": candidates,
            "cluster_blends": cluster_blends,
        })
    if progress_callback:
        progress_callback(
            f"폴더 검사 완료 · {total_candidates}/{total_candidates}",
            100,
        )
    return folders


def is_board_folder(root: Path, folder: Path) -> bool:
    """A board includes its root and eligible immediate child folders."""
    return folder == root or (
        folder.parent == root
        and folder.name.casefold() != "cluster"
        and folder.name.casefold() not in SKIP_DIRS
    )


def scan_tree_folders(
    root: Path,
    sk_only: bool = False,
    *,
    verify_physical: bool = True,
    registry_only: bool = False,
    progress_callback=None,
) -> list[dict]:
    root = Path(root)
    if not root.is_dir():
        raise SyncError(f"나무 루트 폴더가 없습니다: {root}")
    candidates = [root]
    try:
        candidates.extend(
            path for path in root.iterdir()
            if path.is_dir() and is_board_folder(root, path)
        )
    except OSError as exc:
        raise SyncError(f"나무 루트를 읽을 수 없습니다: {root}") from exc
    return scan_exact_folders(
        sorted(candidates, key=lambda path: (path != root, path.name.casefold())),
        sk_only=sk_only,
        verify_physical=verify_physical,
        registry_only=registry_only,
        progress_callback=progress_callback,
    )


def find_group(manifest: dict, master: str) -> dict:
    group = next((item for item in manifest.get("groups", []) if item.get("master") == master), None)
    if group is None:
        raise SyncError(f"마스터 그룹이 없습니다: {master}")
    return group


def verify_speedtree_export(
    spm_path: Path,
    speedtree_exe: Path,
    xml_ini: Path,
    timeout: int = 300,
    output_callback=None,
    cancel_requested=None,
) -> None:
    spm_path = Path(spm_path)
    speedtree_exe = Path(speedtree_exe)
    xml_ini = Path(xml_ini)
    if not speedtree_exe.is_file():
        raise SyncError(f"SpeedTree 실행 파일이 없습니다: {speedtree_exe}")
    if not xml_ini.is_file():
        raise SyncError(f"SpeedTree XML export 설정이 없습니다: {xml_ini}")
    require_texture_skip_writing(
        xml_ini,
        purpose=f"{spm_path.name} Generator Sync verification XML export",
    )
    with tempfile.TemporaryDirectory(prefix="spm_generator_sync_verify_") as temp:
        output = Path(temp) / f"{spm_path.stem}_verify.xml"
        try:
            cmd = verification_export_command(
                speedtree_exe, spm_path, xml_ini, output
            )
        except (FileNotFoundError, ValueError) as exc:
            raise SyncError(str(exc)) from exc
        try:
            # Shared Modeler rule: PIPE is used only through process_stream's
            # drain-thread + owned-tree + bounded-EOF contract.  The add-on's
            # speedtree_cli._run_process uses regular files instead.  Neither
            # safe implementation is equivalent to capture_output=True.
            result = run_streaming_process(
                cmd,
                cwd=spm_path.parent,
                timeout=timeout,
                output_callback=output_callback,
                cancel_requested=cancel_requested,
                creationflags=(
                    subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
                ),
            )
        except ProcessCancelled as exc:
            raise SyncCancelled(
                exc.result.status,
                pid=exc.result.pid,
                returncode=exc.result.returncode,
            ) from exc
        if result.returncode != 0 or not output.is_file():
            detail = (result.stderr or result.stdout or "")[-1000:]
            omitted_chars = (
                result.stderr_omitted_chars
                if result.stderr
                else result.stdout_omitted_chars
            )
            evidence = (
                f" [process_output_tail_omitted chars={omitted_chars}]"
                if omitted_chars else ""
            )
            reason_token = (
                "speedtree_process_nonzero"
                if result.returncode != 0
                else "speedtree_export_output_missing"
            )
            raise SyncError(
                f"[{reason_token}] SpeedTree 10.1 XML 검증 실패: "
                f"{spm_path.name} (code {result.returncode}){evidence} {detail}"
            )
        try:
            ET.parse(output)
        except ET.ParseError as exc:
            raise SyncError(f"SpeedTree export XML 파싱 실패: {spm_path.name}: {exc}") from exc


def verify_temporary_patches(
    patches: list[tuple[Path, str, bool]],
    callback,
    progress_callback=None,
    cancel_requested=None,
) -> None:
    """Compute patched sibling copies before originals are ever overwritten."""
    token = uuid.uuid4().hex[:10]
    temporary_paths: list[Path] = []
    try:
        total = len(patches)
        for index, (path, text, compressed) in enumerate(patches, start=1):
            _raise_if_cancelled(cancel_requested)
            temporary = path.parent / f"__spm_sync_preflight_{token}_{path.name}"
            write_spm_text(temporary, text, compressed)
            temporary_paths.append(temporary)
            if progress_callback is not None:
                progress_callback(path, index, total)
            _raise_if_cancelled(cancel_requested)
            callback(temporary)
            _raise_if_cancelled(cancel_requested)
    except subprocess.TimeoutExpired as exc:
        raise SyncError(
            "SpeedTree 사전검사가 5분을 넘겨 중단되었습니다. 노드·폴리곤 폭증 "
            "가능성이 있어 원본은 수정하지 않았습니다."
        ) from exc
    except SyncCancelled:
        raise
    except Exception as exc:
        if isinstance(exc, SyncError):
            raise SyncError(f"SpeedTree 사전검사 실패 · 원본 미수정: {exc}") from exc
        raise
    finally:
        for path in temporary_paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        for path, _text, _compressed in patches:
            for leftover in path.parent.glob(f"*{token}*"):
                if leftover.is_file() and leftover.name.startswith(("~", "__spm_sync_preflight_")):
                    try:
                        leftover.unlink()
                    except OSError:
                        pass


def apply_pass_repair_transaction(
    spm_path: Path,
    verify_callback=None,
) -> dict:
    """Repair only Generation Pass dependencies with backup and rollback."""
    spm_path = Path(spm_path)
    if not spm_path.is_file():
        raise SyncError(f"SPM이 없습니다: {spm_path}")
    original_bytes = spm_path.read_bytes()
    document = SPMDocument.from_path(spm_path, full=True)
    adjustments = repair_generation_passes(document)
    if not adjustments:
        document.validate()
        return {
            "status": "unchanged",
            "file": str(spm_path),
            "backup_dir": None,
            "pass_adjustments": [],
        }

    rendered = document.render()
    document.validate(rendered)
    if verify_callback is not None:
        verify_temporary_patches(
            [(spm_path, rendered, document.compressed)],
            verify_callback,
        )
    expected = hashlib.sha256(original_bytes).hexdigest()
    if expected != document.source_fingerprint:
        raise _conflict(spm_path, expected, document.source_fingerprint, "preflight")
    _assert_version(spm_path, expected, "preflight")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup_dir = spm_path.parent / BACKUP_SUBDIR / f"pass_repair_{stamp}"
    backup_dir.mkdir(parents=True, exist_ok=False)
    spm_backup = backup_dir / f"01_{spm_path.name}"
    temporary = spm_path.with_name(
        f".__spm_pass_repair_{uuid.uuid4().hex[:10]}_{spm_path.name}"
    )
    writes = _SyncWrites()
    try:
        write_spm_text(temporary, rendered, document.compressed)
        candidate_text, candidate_compressed = read_spm_text(temporary)
        candidate = SPMDocument(
            temporary, candidate_text, candidate_compressed, full=True
        )
        candidate.validate(candidate_text)

        _copy_verified_backup(spm_path, spm_backup, expected)
        autosave_path = spm_path.with_name(f"~{spm_path.stem}.sbk")
        if autosave_path.is_file():
            shutil.copy2(autosave_path, backup_dir / f"02_{autosave_path.name}")
        published = _spm_fingerprint(temporary)
        # Publish the already validated sibling in one rename. If a later
        # check fails, restore the backup only while this publication is current.
        _assert_version(spm_path, expected, "publish")
        os.replace(temporary, spm_path)
        writes.written.append((spm_path, published, spm_backup, expected))
        written_text, written_compressed = read_spm_text(spm_path)
        written = SPMDocument(spm_path, written_text, written_compressed, full=True)
        written.validate(written_text)
        _assert_version(spm_path, published, "verify")
    except Exception as exc:
        writes.rollback(exc)
        raise
    finally:
        temporary.unlink(missing_ok=True)
    return {
        "status": "applied",
        "file": str(spm_path),
        "backup_dir": str(backup_dir),
        "pass_adjustments": adjustments,
    }


def build_normalized_sync_plans(
    master_path: Path,
    target_specs: list[tuple[Path, dict[str, str | None]]],
    categories: dict[str, str | None],
    progress_callback=None,
) -> dict[str, object]:
    """Build independent follower patches from one immutable master snapshot."""

    master_path = Path(master_path)
    if not target_specs:
        raise SyncError("동기화할 SPM이 없습니다")
    master_doc = SPMDocument.from_path(master_path, full=True)
    master_doc.validate()
    master_text = master_doc.text
    master_hash = base_sync_signature(master_doc, categories)

    loaded_targets: list[
        tuple[Path, dict[str, str | None], SPMDocument]
    ] = []
    total = len(target_specs)
    for index, (target_path, mapping) in enumerate(target_specs, start=1):
        target_path = Path(target_path)
        if progress_callback is not None:
            progress_callback(
                f"자식 SPM 읽는 중 · {target_path.name} ({index}/{total})",
                5 + round(15 * (index - 1) / max(1, total)),
            )
        target_doc = SPMDocument.from_path(target_path, full=True)
        loaded_targets.append((target_path, mapping, target_doc))

    plans: list[SyncPlan] = []
    for index, (target_path, mapping, target_doc) in enumerate(
        loaded_targets,
        start=1,
    ):
        if progress_callback is not None:
            progress_callback(
                f"SPM 동기화 패치 계산 중 · {target_path.name} ({index}/{total})",
                20 + round(15 * (index - 1) / max(1, total)),
            )
        plan = build_sync_plan(
            master_path,
            target_path,
            mapping,
            categories,
            master_document=master_doc,
            target_document=target_doc,
        )
        if plan.mapping_required:
            raise SyncError(
                f"{target_path.name} Base 매핑 확인 필요: "
                + ", ".join(plan.mapping_required)
            )
        plans.append(plan)

    return {
        "master_document": master_doc,
        "master_text": master_text,
        "master_hash": master_hash,
        "source_fingerprints": {
            master_path: master_doc.source_fingerprint,
            **{
                target_path: target_doc.source_fingerprint
                for target_path, _mapping, target_doc in loaded_targets
            },
        },
        "plans": plans,
    }


def verify_auto_copies(
    folder: Path,
    master_name: str,
    target_names: list[str],
    speedtree_exe: Path,
    xml_ini: Path,
) -> list[SyncPlan]:
    """Apply auto suggestions to temporary sibling copies and verify in Modeler.

    Sibling copies keep all relative texture/mesh references valid. Originals are
    never written. Every temporary file is removed in a finally block.
    """
    folder = Path(folder)
    master_path = folder / master_name
    source_prefix = SPMDocument.from_path(master_path, full=False)
    categories = source_base_categories(source_prefix)
    target_specs = []
    for target_name in target_names:
        target_path = folder / target_name
        target_prefix = SPMDocument.from_path(target_path, full=False)
        target_specs.append((
            target_path,
            suggest_base_map(source_prefix, target_prefix, categories),
        ))
    prepared = build_normalized_sync_plans(
        master_path,
        target_specs,
        categories,
    )
    master_doc = prepared["master_document"]
    master_text = prepared["master_text"]
    plans = prepared["plans"]
    token = uuid.uuid4().hex[:10]
    temporary_paths: list[Path] = []
    try:
        temp_master = folder / f"__spm_sync_verify_{token}_{master_name}"
        write_spm_text(temp_master, master_text, master_doc.compressed)
        temporary_paths.append(temp_master)
        verify_speedtree_export(temp_master, speedtree_exe, xml_ini)
        for plan in plans:
            target_path = Path(plan.target)
            temp_target = folder / f"__spm_sync_verify_{token}_{target_path.name}"
            write_spm_text(temp_target, plan.patched_text, plan.compressed)
            temporary_paths.append(temp_target)
            verify_speedtree_export(temp_target, speedtree_exe, xml_ini)
        return plans
    finally:
        for path in temporary_paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        for path in folder.glob(f"*{token}*"):
            if path.is_file() and path.name.startswith(("~", "__spm_sync_verify_")):
                try:
                    path.unlink()
                except OSError:
                    pass


def build_group_sync_plans(
    folder: Path,
    master_name: str,
    follower_names: list[str] | None = None,
    progress_callback=None,
    *,
    expected_manifest_fingerprint=_UNCONDITIONAL_MANIFEST,
) -> dict[str, object]:
    """Build one normalized master plus all selected follower patches in memory."""

    folder = Path(folder)
    if progress_callback is not None:
        progress_callback("설정과 마스터 읽는 중", 2)
    manifest, manifest_fingerprint = load_manifest_snapshot(folder)
    if (expected_manifest_fingerprint is not _UNCONDITIONAL_MANIFEST
            and expected_manifest_fingerprint != manifest_fingerprint):
        raise _conflict(folder / MANIFEST_NAME, expected_manifest_fingerprint, manifest_fingerprint, "preflight")
    group = find_group(manifest, master_name)
    configured = {item.get("file"): item for item in group.get("followers", [])}
    selected = follower_names or list(configured)
    if not selected:
        raise SyncError("동기화할 자식 SPM이 없습니다")
    unknown = [name for name in selected if name not in configured]
    if unknown:
        raise SyncError("마스터의 자식이 아닌 파일: " + ", ".join(unknown))

    master_path = folder / master_name
    if not master_path.is_file():
        raise SyncError(f"마스터 SPM이 없습니다: {master_path}")
    categories = group.get("base_categories") or {}
    target_specs = []
    for name in selected:
        entry = configured[name]
        target_path = folder / name
        if not target_path.is_file():
            raise SyncError(f"자식 SPM이 없습니다: {target_path}")
        target_specs.append((
            target_path,
            entry.get("base_map") or {},
        ))
    normalized = build_normalized_sync_plans(
        master_path,
        target_specs,
        categories,
        progress_callback=progress_callback,
    )

    return {
        "folder": folder,
        "manifest": manifest,
        "manifest_fingerprint": manifest_fingerprint,
        "group": group,
        "configured": configured,
        "selected": selected,
        "master_path": master_path,
        "categories": categories,
        **normalized,
    }


def _report_committed(result, callback, message):
    if callback is not None:
        try:
            callback(message, 100)
        except Exception as exc:
            result["progress_warning"] = f"{type(exc).__name__}: {exc}"
    return result


def apply_group_transaction(
    folder: Path,
    master_name: str,
    follower_names: list[str] | None = None,
    verify_speedtree: bool = True,
    speedtree_exe: Path | None = None,
    xml_ini: Path | None = None,
    verify_callback=None,
    progress_callback=None,
    process_output_callback=None,
    cancel_requested=None,
    skip_blocked_scale: bool = False,
    *,
    expected_manifest_fingerprint=_UNCONDITIONAL_MANIFEST,
) -> dict:
    """Preflight, backup, write, verify, and rollback a whole master group.

    Batch callers may set ``skip_blocked_scale`` so one oversized follower is
    reported in ``scale_skipped`` without suppressing safe siblings.
    """
    _raise_if_cancelled(cancel_requested)
    prepared = build_group_sync_plans(
        folder,
        master_name,
        follower_names,
        progress_callback=progress_callback,
        expected_manifest_fingerprint=expected_manifest_fingerprint,
    )
    _raise_if_cancelled(cancel_requested)
    folder = prepared["folder"]
    manifest = prepared["manifest"]
    configured = prepared["configured"]
    selected = prepared["selected"]
    master_path = prepared["master_path"]
    master_doc = prepared["master_document"]
    master_hash = prepared["master_hash"]
    plans = prepared["plans"]
    manifest_fingerprint = prepared["manifest_fingerprint"]
    requested_followers = sorted(selected, key=str.casefold)

    def publication():
        # Hash the producer's intended bytes, never a later read that could
        # accidentally attest a concurrent writer's replacement.
        return {
            "path": str((folder / MANIFEST_NAME).absolute()),
            "before_sha256": manifest_fingerprint,
            "after_sha256": hashlib.sha256(_manifest_bytes(manifest)).hexdigest(),
            "master": master_name,
            "followers": requested_followers,
            "updated_followers": sorted(selected, key=str.casefold),
        }

    # Every patch below is built from the bytes just read, so remember them and
    # re-check right before the write.
    plan_fingerprints = dict(prepared["source_fingerprints"])

    if progress_callback is not None:
        progress_callback("크기 위험과 XML 무결성 확인 중", 38)
    _raise_if_cancelled(cancel_requested)

    blocked = [plan for plan in plans if plan.scale_risk.get("level") == "blocked"]
    scale_skipped = [{
        "target": str(plan.target),
        "reason": "크기 차이로 노드·폴리곤 폭증 위험",
        "scale_risk": dict(plan.scale_risk),
    } for plan in blocked]
    if blocked and not skip_blocked_scale:
        details = []
        for plan in blocked:
            risk = plan.scale_risk
            details.append(
                f"{Path(plan.target).name}: 반경 {risk['master_radius']:g} → "
                f"{risk['target_radius']:g} ({risk['ratio']:.2f}배)"
            )
        raise SyncError(
            "크기 차이로 노드·폴리곤 폭증 위험이 있어 원본을 수정하지 않았습니다. "
            "큰 나무용 Base를 별도 마스터로 사용하세요.\n" + "\n".join(details)
        )
    if blocked:
        blocked_targets = {
            os.path.normcase(str(Path(plan.target).absolute())).casefold()
            for plan in blocked
        }
        plans = [
            plan for plan in plans
            if os.path.normcase(
                str(Path(plan.target).absolute())
            ).casefold() not in blocked_targets
        ]
        selected = [Path(plan.target).name for plan in plans]
        plan_fingerprints = {
            path: fingerprint
            for path, fingerprint in plan_fingerprints.items()
            if (
                Path(path) == master_path
                or os.path.normcase(
                    str(Path(path).absolute())
                ).casefold() not in blocked_targets
            )
        }
        if not plans:
            if progress_callback is not None:
                progress_callback("크기 폭증 위험 자식 제외 완료", 100)
            return {
                "status": "skipped_scale_risk",
                "changed_files": [],
                "backup_dir": None,
                "plans": [],
                "master_hash": master_hash,
                "scale_skipped": scale_skipped,
            }

    patches: list[tuple[Path, str, bool]] = []
    for plan in plans:
        if plan.changed and plan.patched_text is not None:
            patches.append((Path(plan.target), plan.patched_text, plan.compressed))
    if not patches:
        now = datetime.now().isoformat(timespec="seconds")
        for plan in plans:
            entry = configured[Path(plan.target).name]
            updated_map = {
                plan.renamed_bases.get(target_name, target_name): source_name
                for target_name, source_name in (entry.get("base_map") or {}).items()
            }
            updated_map.update(plan.added_base_mappings)
            entry["base_map"] = updated_map
            entry["last_sync"] = now
            entry["last_master_hash"] = master_hash
            target_doc = SPMDocument(Path(plan.target), plan.patched_text, plan.compressed, full=True)
            entry["last_target_hash"] = target_sync_signature(
                master_doc, target_doc, entry.get("base_map") or {}
            )
        # "Already current" still commits relationship/freshness metadata.
        # Recheck the immutable master/follower snapshot before that write so
        # a concurrent SPM edit cannot be stamped as synchronized.
        _assert_spm_unchanged(plan_fingerprints)
        _assert_manifest_unchanged(folder, manifest_fingerprint)
        _raise_if_cancelled(cancel_requested)
        save_manifest(folder, manifest, expected_fingerprint=manifest_fingerprint)
        return _report_committed({
            "status": "up_to_date", "changed_files": [], "backup_dir": None,
            "manifest_publication": publication(),
            "plans": plans, "master_hash": master_hash,
            "scale_skipped": scale_skipped,
        }, progress_callback, "이미 최신 · 관계 정보 확인 완료")

    # All in-memory patches must be valid before the first filesystem mutation.
    for path, text, _compressed in patches:
        validate_xml_text(text)
        check = SPMDocument(path, text, _compressed, full=True)
        check.validate()

    if progress_callback is not None:
        progress_callback("메모리 패치 검증 완료", 44)
    _raise_if_cancelled(cancel_requested)

    # Built-in Modeler validation is a true preflight: temporary sibling SPMs
    # are computed first and originals remain byte-identical on any failure.
    callback = verify_callback
    if callback is None and verify_speedtree:
        if speedtree_exe is None or xml_ini is None:
            raise SyncError("SpeedTree 검증 경로가 설정되지 않았습니다")
        verify_temporary_patches(
            patches,
            lambda path: verify_speedtree_export(
                path,
                speedtree_exe,
                xml_ini,
                output_callback=process_output_callback,
                cancel_requested=cancel_requested,
            ),
            progress_callback=lambda path, index, total: progress_callback(
                f"SpeedTree 사전검사 · {path.name} ({index}/{total})",
                45 + round(30 * (index - 1) / max(1, total)),
            ) if progress_callback is not None else None,
            cancel_requested=cancel_requested,
        )

    if progress_callback is not None:
        progress_callback("사전검사 완료 · 동시 수정 확인 중", 76)
    _raise_if_cancelled(cancel_requested)

    _assert_spm_unchanged(plan_fingerprints)
    _assert_manifest_unchanged(folder, manifest_fingerprint)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup_dir = folder / BACKUP_SUBDIR / f"generator_sync_{stamp}"
    backup_dir.mkdir(parents=True, exist_ok=False)
    backups = {}
    writes = _SyncWrites()
    expected_versions = dict(plan_fingerprints)
    manifest_path = folder / MANIFEST_NAME
    manifest_existed = manifest_fingerprint is not None
    manifest_backup = backup_dir / f"00_{MANIFEST_NAME}"
    try:
        transaction_paths = list(dict.fromkeys(folder / name for name in selected))
        for index, path in enumerate(transaction_paths, start=1):
            _raise_if_cancelled(cancel_requested)
            if progress_callback is not None:
                progress_callback(
                    f"원본 백업 중 · {path.name} ({index}/{len(transaction_paths)})",
                    78 + round(8 * index / max(1, len(transaction_paths))),
                )
            _raise_if_cancelled(cancel_requested)
            backup = backup_dir / f"{index:02d}_{path.name}"
            _copy_verified_backup(path, backup, plan_fingerprints[path])
            backups[path] = backup
        if manifest_existed:
            _copy_verified_backup(manifest_path, manifest_backup, manifest_fingerprint)
        # The master remains read-only, but must still be the exact source
        # snapshot used to calculate every follower patch.
        _assert_spm_unchanged(plan_fingerprints, stage="backup")
        _assert_manifest_unchanged(folder, manifest_fingerprint, stage="backup")
        for index, (path, text, compressed) in enumerate(patches, start=1):
            _raise_if_cancelled(cancel_requested)
            if progress_callback is not None:
                progress_callback(
                    f"검증된 SPM 저장 중 · {path.name} ({index}/{len(patches)})",
                    86 + round(8 * index / max(1, len(patches))),
                )
            _raise_if_cancelled(cancel_requested)
            payload = _spm_bytes(text, compressed)
            expected_versions[path] = writes.publish(path, plan_fingerprints[path], payload, backups[path])
            _raise_if_cancelled(cancel_requested)
        for path, text, compressed in patches:
            written, saved_compressed, saved_hash = read_spm_snapshot(path)
            if saved_hash != expected_versions[path]:
                raise _conflict(path, expected_versions[path], saved_hash, "verify")
            if written != text or saved_compressed != compressed:
                raise SyncError(f"저장 후 바이트 검증 실패: {path.name}")
            validate_xml_text(written)
            SPMDocument(path, written, saved_compressed, full=True).validate()

        # Custom callbacks are retained as post-write transaction tests.  The
        # built-in SpeedTree path has already verified identical temp bytes.
        if callback is not None:
            for path, _text, _compressed in patches:
                _raise_if_cancelled(cancel_requested)
                callback(path)
                _raise_if_cancelled(cancel_requested)

        now = datetime.now().isoformat(timespec="seconds")
        for plan in plans:
            entry = configured[Path(plan.target).name]
            updated_map = {
                plan.renamed_bases.get(target_name, target_name): source_name
                for target_name, source_name in (entry.get("base_map") or {}).items()
            }
            updated_map.update(plan.added_base_mappings)
            entry["base_map"] = updated_map
            entry["last_sync"] = now
            entry["last_master_hash"] = master_hash
            target_doc = SPMDocument(
                Path(plan.target), plan.patched_text, plan.compressed, full=True
            )
            entry["last_target_hash"] = target_sync_signature(
                master_doc, target_doc, entry.get("base_map") or {}
            )
        _assert_manifest_unchanged(folder, manifest_fingerprint)
        _raise_if_cancelled(cancel_requested)
        for path, expected in expected_versions.items():
            _assert_version(path, expected, "verify")
        save_manifest(folder, manifest, expected_fingerprint=manifest_fingerprint)
    except Exception as original_exc:
        writes.rollback(original_exc)
        raise
    return _report_committed({
        "status": "applied",
        "manifest_publication": publication(),
        "changed_files": [str(path) for path, _text, _compressed in patches],
        "backup_dir": str(backup_dir),
        "plans": plans,
        "master_hash": master_hash,
        "scale_skipped": scale_skipped,
    }, progress_callback, "관계 정보 저장 완료")


def inspect_file(path: Path) -> dict:
    document = SPMDocument.from_path(path, full=False)
    bases = []
    for base in document.base_nodes():
        name = document.generator_name(base)
        try:
            reference_count = len(document.refs_for_base(base))
        except SearchSyntaxError:
            reference_count = 0
        bases.append({
            "name": name,
            "category": classify_base_name(name),
            "signature": dict(document.base_type_signature(base)),
            "refs": reference_count,
        })
    return {"file": Path(path).name, "bases": bases, "errors": document.integrity_errors()}


def plan_to_json(plan: SyncPlan) -> dict:
    data = asdict(plan)
    data.pop("patched_text", None)
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SpeedTree SPM master/follower generator sync")
    sub = parser.add_subparsers(dest="command", required=True)

    scan_parser = sub.add_parser("scan")
    scan_parser.add_argument("root")
    scan_parser.add_argument(
        "--sk-only",
        action="store_true",
        help="SK_로 시작하는 SPM만 표시합니다.",
    )

    inspect_parser = sub.add_parser("inspect")
    inspect_parser.add_argument("spm", nargs="+")

    repair_pass_parser = sub.add_parser("repair-passes")
    repair_pass_parser.add_argument("spm")
    repair_pass_parser.add_argument("--no-speedtree-verify", action="store_true")
    repair_pass_parser.add_argument("--speedtree-exe")
    repair_pass_parser.add_argument("--xml-ini")

    preview_parser = sub.add_parser("preview")
    preview_parser.add_argument("folder")
    preview_parser.add_argument("master")
    preview_parser.add_argument("target")

    preview_auto_parser = sub.add_parser("preview-auto")
    preview_auto_parser.add_argument("folder")
    preview_auto_parser.add_argument("master")
    preview_auto_parser.add_argument("target", nargs="+")

    apply_parser = sub.add_parser("apply")
    apply_parser.add_argument("folder")
    apply_parser.add_argument("master")
    apply_parser.add_argument("target", nargs="*")
    apply_parser.add_argument("--no-speedtree-verify", action="store_true")
    apply_parser.add_argument("--speedtree-exe")
    apply_parser.add_argument("--xml-ini")

    verify_auto_parser = sub.add_parser("verify-auto-copy")
    verify_auto_parser.add_argument("folder")
    verify_auto_parser.add_argument("master")
    verify_auto_parser.add_argument("target", nargs="+")
    verify_auto_parser.add_argument("--speedtree-exe", required=True)
    verify_auto_parser.add_argument("--xml-ini", required=True)

    args = parser.parse_args(argv)
    if args.command == "scan":
        print(json.dumps(
            scan_tree_folders(Path(args.root), sk_only=args.sk_only),
            ensure_ascii=False,
            indent=2,
        ))
        return 0
    if args.command == "inspect":
        print(json.dumps([inspect_file(Path(path)) for path in args.spm], ensure_ascii=False, indent=2))
        return 0
    if args.command == "repair-passes":
        callback = None
        if not args.no_speedtree_verify:
            if not args.speedtree_exe or not args.xml_ini:
                raise SyncError("SpeedTree 검증 경로가 설정되지 않았습니다")
            speedtree_exe = Path(args.speedtree_exe)
            xml_ini = Path(args.xml_ini)
            callback = lambda path: verify_speedtree_export(path, speedtree_exe, xml_ini)
        result = apply_pass_repair_transaction(Path(args.spm), verify_callback=callback)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "preview":
        prepared = build_group_sync_plans(
            Path(args.folder),
            args.master,
            [args.target],
        )
        plan = prepared["plans"][0]
        print(json.dumps(plan_to_json(plan), ensure_ascii=False, indent=2))
        return 0
    if args.command == "preview-auto":
        folder = Path(args.folder)
        master_path = folder / args.master
        source_prefix = SPMDocument.from_path(master_path, full=False)
        categories = source_base_categories(source_prefix)
        target_specs = []
        for target_name in args.target:
            target_path = folder / target_name
            target_prefix = SPMDocument.from_path(target_path, full=False)
            mapping = suggest_base_map(source_prefix, target_prefix, categories)
            target_specs.append((target_path, mapping))
        prepared = build_normalized_sync_plans(
            master_path,
            target_specs,
            categories,
        )
        output = [
            {
                "base_map_suggestion": mapping,
                "plan": plan_to_json(plan),
            }
            for (_target_path, mapping), plan in zip(
                target_specs,
                prepared["plans"],
            )
        ]
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0
    if args.command == "apply":
        result = apply_group_transaction(
            Path(args.folder), args.master, args.target or None,
            verify_speedtree=not args.no_speedtree_verify,
            speedtree_exe=Path(args.speedtree_exe) if args.speedtree_exe else None,
            xml_ini=Path(args.xml_ini) if args.xml_ini else None,
        )
        result["plans"] = [plan_to_json(plan) for plan in result["plans"]]
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "verify-auto-copy":
        plans = verify_auto_copies(
            Path(args.folder), args.master, args.target,
            Path(args.speedtree_exe), Path(args.xml_ini),
        )
        print(json.dumps([plan_to_json(plan) for plan in plans], ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SyncError as exc:
        print(f"ERROR: {exc}")
        raise SystemExit(2)
