"""Offline checks for LangGraph and Mastra source inputs and saved run samples."""

import ast
import json
import math
import re
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Annotated

import typer
from pydantic import ValidationError

from dxscale.contracts.execution import (
    MAX_EVENT_LINE_BYTES,
    MAX_EVENT_STREAM_BYTES,
    MAX_RESULT_BYTES,
    PLATFORM_EVENT_KEY_PREFIX,
    ExecutionEvent,
    ExecutionRequest,
    parse_execution_event,
    parse_execution_result,
)
from dxscale.contracts.source_build import (
    MAX_PYTHON_REQUIREMENTS_BYTES,
    PYTHON_SOURCE_EXECUTABLES,
    valid_source_entrypoint_args,
    validate_python_source_requirements,
)

MAX_REQUEST_SAMPLE_BYTES = 8 * 1024 * 1024
MAX_STARTER_SOURCE_BYTES = 1024 * 1024
MAX_NPM_MANIFEST_BYTES = 1024 * 1024
MAX_NPM_LOCK_BYTES = 8 * 1024 * 1024
SELF_HOSTED_SOURCE_ROOT = PurePosixPath("/opt/agent")
LANGGRAPH_SOURCE_ROOTS = (PurePosixPath("/app"), SELF_HOSTED_SOURCE_ROOT)
MASTRA_ENTRYPOINT = ["node", "/opt/agent/dist/main.js"]
EXACT_NPM_VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


class CheckError(ValueError):
    pass


def _file(root: Path, name: str, *, entrypoint: bool = False) -> Path:
    relative = Path(name)
    path = root / relative
    label = f"request.json entrypoint ({name})" if entrypoint else name
    if path.is_symlink() or any((root / parent).is_symlink() for parent in relative.parents):
        raise CheckError(f"{label} must be a regular file without symlinks")
    if not path.is_file():
        raise CheckError(f"{label} is missing or is not a regular file")
    return path


def _read(path: Path, limit: int, *, name: str | None = None) -> bytes:
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise CheckError(f"{name or path.name} exceeds {limit} bytes")
    return raw


def _validation_error(label: str, exc: ValidationError) -> CheckError:
    # Pydantic's default rendering includes the original inputs.
    error = exc.errors(include_url=False, include_input=False, include_context=False)[0]
    if error["type"] == "json_invalid":
        return CheckError(f"{label} must contain valid JSON")
    if error["type"] == "extra_forbidden":
        return CheckError(f"{label} contains an unsupported field")
    location = ".".join(str(part) for part in error["loc"])
    field = f" field {location}" if location else ""
    return CheckError(f"{label}{field}: {error['msg']}")


def _source_entrypoint(root: Path, args: list[str]) -> None:
    if not valid_source_entrypoint_args(args):
        raise CheckError("request.json entrypoint requires 1–16 nonempty arguments of at most 256 characters")
    if len(args) < 2 or args[0] not in PYTHON_SOURCE_EXECUTABLES:
        raise CheckError("request.json entrypoint must start with python or python3 and a Python script")
    script = PurePosixPath(args[1])
    source_root = next((base for base in LANGGRAPH_SOURCE_ROOTS if script.is_relative_to(base)), None)
    if (
        source_root is None
        or script.suffix != ".py"
        or str(script) != args[1]
        or ".." in script.parts
        or "\\" in args[1]
        or not args[1].isprintable()
    ):
        raise CheckError("request.json entrypoint must name a Python script under /app or /opt/agent")
    source = str(script.relative_to(source_root))
    path = _file(root, source, entrypoint=True)
    if not path.stat().st_size:
        raise CheckError(f"request.json entrypoint source ({source}) is empty")
    if source_root == SELF_HOSTED_SOURCE_ROOT:
        _check_starter_syntax(path, source)


def _check_starter_syntax(path: Path, source: str) -> None:
    label = f"request.json entrypoint source ({source})"
    raw = _read(path, MAX_STARTER_SOURCE_BYTES, name=label)
    try:
        tree = ast.parse(raw, filename=source, feature_version=(3, 12))
        compile(tree, source, "exec", dont_inherit=True)
    except SyntaxError as exc:
        raise CheckError(f"{label} line {exc.lineno or 1} must use valid Python 3.12 syntax") from None
    except RecursionError:
        raise CheckError(f"{label} is too deeply nested to parse") from None
    if not tree.body:
        raise CheckError(f"{label} must contain Python source")


def _wheelhouse_staged(root: Path) -> bool:
    wheelhouse = root / "wheels"
    if wheelhouse.is_symlink() or (wheelhouse.exists() and not wheelhouse.is_dir()):
        raise CheckError("wheels/ must be a regular directory")
    if not wheelhouse.exists():
        return False
    found = False
    for wheel in wheelhouse.iterdir():
        if wheel.suffix != ".whl" or wheel.is_symlink() or not wheel.is_file() or not wheel.stat().st_size:
            raise CheckError("wheels/ must contain only nonempty regular .whl files")
        found = True
    return found


def _finite_float(raw: str) -> float:
    number = float(raw)
    if not math.isfinite(number):
        raise ValueError("nonfinite number")
    return number


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate key")
    return fields


def _decode_json(raw: bytes, label: str) -> object:
    try:
        return json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique_fields,
            parse_float=_finite_float, parse_constant=_finite_float,
        )
    except (ValueError, RecursionError):
        raise CheckError(f"{label} must contain valid JSON with unique keys and finite numbers") from None


def _langgraph_lock(root: Path) -> bytes:
    lock = _read(_file(root, "requirements.txt"), MAX_PYTHON_REQUIREMENTS_BYTES)
    try:
        validate_python_source_requirements(lock)
    except ValueError as exc:
        raise CheckError(str(exc)) from None
    return lock


def _json_object(raw: bytes, label: str) -> dict:
    value = _decode_json(raw, label)
    if not isinstance(value, dict):
        raise CheckError(f"{label} must contain a JSON object")
    return value


def _mastra_source_entrypoint(root: Path, args: list[str]) -> None:
    if args != MASTRA_ENTRYPOINT:
        raise CheckError("request.json Mastra entrypoint must be node /opt/agent/dist/main.js")
    source = _file(root, "src/main.ts", entrypoint=True)
    if not _read(source, MAX_STARTER_SOURCE_BYTES).strip():
        raise CheckError("request.json entrypoint source (src/main.ts) is empty")


def _mastra_lock(root: Path) -> bytes:
    shrinkwrap = root / "npm-shrinkwrap.json"
    if shrinkwrap.exists() or shrinkwrap.is_symlink():
        raise CheckError("remove npm-shrinkwrap.json so npm uses package-lock.json")

    manifest = _json_object(
        _read(_file(root, "package.json"), MAX_NPM_MANIFEST_BYTES), "package.json",
    )
    lock = _read(_file(root, "package-lock.json"), MAX_NPM_LOCK_BYTES)
    locked = _json_object(lock, "package-lock.json")
    if type(locked.get("lockfileVersion")) is not int or locked["lockfileVersion"] != 3:
        raise CheckError("package-lock.json must use lockfileVersion 3")
    packages = locked.get("packages")
    lock_root = packages.get("") if isinstance(packages, dict) else None
    if not isinstance(lock_root, dict):
        raise CheckError('package-lock.json must contain the root package at packages[""]')
    for field in ("name", "version"):
        value = manifest.get(field)
        if (
            not isinstance(value, str) or not value
            or locked.get(field) != value or lock_root.get(field) != value
        ):
            raise CheckError(f"package-lock.json root {field} must match package.json")

    engines = manifest.get("engines")
    node_version = engines.get("node") if isinstance(engines, dict) else None
    if not isinstance(node_version, str) or not EXACT_NPM_VERSION.fullmatch(node_version):
        raise CheckError("package.json engines.node must pin an exact Node version")
    if _read(_file(root, ".node-version"), 256).strip() != node_version.encode("ascii"):
        raise CheckError(".node-version must match package.json engines.node")
    if lock_root.get("engines") != engines:
        raise CheckError("package-lock.json root engines must match package.json")

    for field in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        direct = manifest.get(field, {})
        if not isinstance(direct, dict) or direct != lock_root.get(field, {}):
            raise CheckError(f"package-lock.json root {field} must match package.json")
        for name, version in direct.items():
            if not isinstance(version, str) or not EXACT_NPM_VERSION.fullmatch(version):
                raise CheckError(f"package.json {field} must pin exact stable npm versions")
            installed = packages.get(f"node_modules/{name}")
            if not isinstance(installed, dict) or installed.get("version") != version:
                raise CheckError(f"package-lock.json installed versions must match package.json {field}")
    if "@mastra/core" not in manifest.get("dependencies", {}):
        raise CheckError("package.json dependencies must include @mastra/core")
    return lock


def _sample_request(samples: Path) -> ExecutionRequest:
    raw = _read(_file(samples, "request.json"), MAX_REQUEST_SAMPLE_BYTES)
    try:
        request = ExecutionRequest.model_validate_json(raw)
    except ValidationError as exc:
        raise _validation_error("request.json", exc) from None
    _decode_json(raw, "request.json")
    return request


def _sample_result(samples: Path) -> None:
    result = _read(_file(samples, "result.json"), MAX_RESULT_BYTES)
    try:
        parse_execution_result(result)
    except ValidationError as exc:
        raise _validation_error("result.json", exc) from None
    except ValueError:
        raise CheckError("result.json cost_usd must be finite") from None
    _decode_json(result, "result.json")


def _sample_events(samples: Path) -> int:
    path = _file(samples, "events.jsonl")
    if path.stat().st_size > MAX_EVENT_STREAM_BYTES:
        raise CheckError(f"events.jsonl exceeds {MAX_EVENT_STREAM_BYTES} bytes")
    count = 0
    events: dict[str, ExecutionEvent] = {}
    with path.open("rb") as stream:
        for line in iter(lambda: stream.readline(MAX_EVENT_LINE_BYTES + 1), b""):
            count += 1
            label = f"events.jsonl line {count}"
            if len(line) > MAX_EVENT_LINE_BYTES:
                raise CheckError(f"{label} exceeds {MAX_EVENT_LINE_BYTES} bytes")
            if not line.endswith(b"\n"):
                raise CheckError(f"{label} must end with a newline")
            try:
                event = parse_execution_event(line)
            except ValidationError as exc:
                raise _validation_error(label, exc) from None
            except ValueError:
                raise CheckError(f"{label} schema_version must be 1") from None
            _decode_json(line, label)
            if event.event_key.startswith(PLATFORM_EVENT_KEY_PREFIX):
                raise CheckError(f"{label} event_key must not start with reserved prefix platform:")
            if events.setdefault(event.event_key, event) != event:
                raise CheckError(f"{label} reuses an event_key with different content")
    return count


def check_agent(
    project: Annotated[Path, typer.Argument(exists=True, file_okay=False, resolve_path=True)],
    samples: Annotated[Path, typer.Option(
        exists=True, file_okay=False, resolve_path=True,
        help="Directory containing request.json, result.json and events.jsonl",
    )],
    require_staged_wheels: Annotated[bool, typer.Option(
        help="Require a nonempty wheels/ directory for LangGraph",
    )] = False,
) -> None:
    """Check local LangGraph or Mastra inputs and samples without running the agent."""
    try:
        request = _sample_request(samples)
        if request.entrypoint[:1] == ["node"]:
            if require_staged_wheels:
                raise CheckError("--require-staged-wheels applies only to LangGraph projects")
            _mastra_source_entrypoint(project, request.entrypoint)
            lock = _mastra_lock(project)
            report = {"status": "passed", "framework": "mastra"}
        else:
            _source_entrypoint(project, request.entrypoint)
            lock = _langgraph_lock(project)
            staged = _wheelhouse_staged(project)
            if require_staged_wheels and not staged:
                raise CheckError("stage the target-compatible wheels in wheels/ before checking")
            report = {"status": "passed", "framework": "langgraph", "wheelhouse_staged": staged}
        _sample_result(samples)
        report["events_checked"] = _sample_events(samples)
    except CheckError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(2) from None
    except OSError as exc:
        typer.echo(f"Error: could not read a local input ({exc.strerror})", err=True)
        raise typer.Exit(2) from None
    report["lock_digest"] = "sha256:" + sha256(lock).hexdigest()
    typer.echo(json.dumps(report))
