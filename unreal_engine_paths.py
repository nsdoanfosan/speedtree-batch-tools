"""Resolve the project's Unreal installation without starting an editor."""
import importlib.util
import json
import os
import re
from pathlib import Path


_EDITOR = Path("Engine/Binaries/Win64/UnrealEditor-Cmd.exe")
_REMOTE = Path("Plugins/Experimental/PythonScriptPlugin/Content/Python/remote_execution.py")


def editor_override(value):
    """Retire only the missing stock path persisted by older batch tools."""
    if not value:
        return ""
    path = Path(value)
    legacy = Path("C:/Program Files/Epic Games/UE_5.8") / _EDITOR
    if path == legacy and not path.is_file():
        return ""
    return value


def project_file(project):
    if not project:
        raise ValueError("Specify an Unreal project file or directory")
    path = Path(project).expanduser()
    if path.suffix.casefold() == ".uproject":
        return path
    named = path / (path.name + ".uproject")
    if named.is_file():
        return named
    matches = list(path.glob("*.uproject"))
    if len(matches) != 1:
        raise ValueError(f"Specify a single .uproject in {path} (found {len(matches)})")
    return matches[0]


def _registered_roots(association):
    if os.name != "nt":
        return
    import winreg
    for hive, key, name in (
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Epic Games\Unreal Engine\Builds", association),
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\EpicGames\Unreal Engine\{association}", "InstalledDirectory"),
    ):
        try:
            with winreg.OpenKey(hive, key) as handle:
                root, _ = winreg.QueryValueEx(handle, name)
        except OSError:
            continue
        if root:
            yield Path(root)


def resolve_editor_cmd(project, override=None):
    """Explicit commands take precedence. Never select a different version."""
    if override:
        return Path(override).expanduser()
    path = project_file(project)
    descriptor = json.loads(path.read_text(encoding="utf-8-sig"))
    association = descriptor.get("EngineAssociation") if isinstance(descriptor, dict) else None
    if not isinstance(association, str) or not association or any(c in association for c in "\\/"):
        raise ValueError(f"Missing or invalid EngineAssociation in {path}")
    roots = list(_registered_roots(association))
    if re.fullmatch(r"\d+\.\d+", association):
        program_files = Path(os.environ.get("ProgramFiles", "C:/Program Files"))
        roots.append(program_files / "Epic Games" / f"UE_{association}")
    for root in roots:
        command = root / _EDITOR
        if command.is_file():
            return command
    raise FileNotFoundError(
        f"UnrealEditor-Cmd for EngineAssociation {association!r} in {path} "
        "was not found. Set unreal_editor_cmd to the installed executable."
    )


def load_remote_execution(project, override=None):
    """Load from the selected engine even if another version is in sys.modules."""
    # A wrapper or PATH-only command does not specify an engine installation.
    command = resolve_editor_cmd(project, override)
    if override and command.parent.parent.name.casefold() != "binaries":
        command = resolve_editor_cmd(project)
    module_path = command.absolute().parent.parent.parent / _REMOTE
    if not module_path.is_file():
        raise FileNotFoundError(f"Unreal Python Remote Execution is missing: {module_path}")
    spec = importlib.util.spec_from_file_location("remote_execution", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
