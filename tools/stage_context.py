"""Stage a named build context from only the committed allowlist."""

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]


def checked_path(value):
    parts = value.split("/")
    if any(part in ("", ".", "..") or part.casefold() == ".git" for part in parts):
        raise ValueError("unsafe image context path")
    if "\\" in value or ":" in value or "\x00" in value:
        raise ValueError("unsafe image context path")
    return PurePosixPath(value)


def git(*args):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.check_output(["git", "-C", ROOT, *args], env=env)


def head():
    return git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()


def stage(name, destination, *, revision=None):
    revision = revision or head()
    contexts = json.loads(git("show", f"{revision}:tools/build-contexts.json"))
    selection = contexts[name]
    prefix = PurePosixPath() if selection["root"] is None else checked_path(selection["root"])
    entries = {}
    for item in git("ls-tree", "-rz", "--full-tree", revision).split(b"\0"):
        if item:
            metadata, filename = item.split(b"\t", 1)
            entries[filename.decode("utf-8")] = metadata.decode("ascii").split()

    payload = {}
    for relative in selection["files"]:
        path = checked_path(relative)
        full_path = (prefix / path).as_posix()
        mode, kind, blob = entries[full_path]
        if kind != "blob" or mode not in ("100644", "100755"):
            raise ValueError("image context entry is not a regular Git blob")
        if path.as_posix().casefold() in payload:
            raise ValueError("duplicate image context path")
        payload[path.as_posix().casefold()] = (
            path, int(mode[-3:], 8), git("cat-file", "blob", blob)
        )

    destination.mkdir(mode=0o700)
    directories = {destination}
    for path, mode, content in payload.values():
        target = destination.joinpath(*path.parts)
        for parent in reversed(path.parents):
            directory = destination / parent
            if directory not in directories:
                directory.mkdir(mode=0o755)
                # Docker copies these modes even when the installer uses umask 077.
                directory.chmod(0o755)
                directories.add(directory)
        with target.open("xb") as file:
            file.write(content)
        target.chmod(mode)
    print(f"Staged {len(payload)} committed files for {name} from {revision}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("context", choices=("platform", "langgraph"))
    parser.add_argument("destination", type=Path, help="new directory to create")
    args = parser.parse_args()
    try:
        stage(args.context, args.destination)
    except (KeyError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"Unable to stage the requested context ({type(exc).__name__}).\n")


if __name__ == "__main__":
    sys.exit(main())
