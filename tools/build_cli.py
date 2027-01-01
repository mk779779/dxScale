"""Build a checksummed standalone CLI wheel from the current committed tree."""

import argparse
import hashlib
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import stage_context


def build(output: Path) -> None:
    if output.exists() or output.is_symlink():
        raise ValueError("the output directory must not already exist")
    output.parent.mkdir(parents=True, exist_ok=True)
    revision = stage_context.head()
    timestamp = stage_context.git("show", "-s", "--format=%ct", revision).decode().strip()

    with TemporaryDirectory(prefix="dxscale-cli-", dir=output.parent) as directory:
        source = Path(directory) / "source"
        release = Path(directory) / "release"
        stage_context.stage("cli", source, revision=revision)
        (source / "tools/cli-release/pyproject.toml").rename(source / "pyproject.toml")

        subprocess.run(
            ["uv", "--no-config", "build", "--wheel", "--no-sources", "--out-dir", str(release)],
            cwd=source, env={**os.environ, "SOURCE_DATE_EPOCH": timestamp}, check=True,
        )
        # uv also writes a gitignore in its output directory. Retain only release files.
        (release / ".gitignore").unlink(missing_ok=True)
        (wheel,) = release.glob("dxscale_cli-*-py3-none-any.whl")
        checksum = hashlib.sha256(wheel.read_bytes()).hexdigest()
        (release / "SHA256SUMS").write_text(f"{checksum}  {wheel.name}\n", encoding="utf-8")
        (release / "source-revision.txt").write_text(f"{revision}\n", encoding="utf-8")
        release.rename(output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="new artifact directory")
    args = parser.parse_args()
    build(args.output.absolute())


if __name__ == "__main__":
    main()
