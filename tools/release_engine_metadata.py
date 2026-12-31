"""Run inside the verified engine image to read its API and migration metadata."""

from hashlib import file_digest
import json
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from dxscale.api.main import app


def file_metadata(path: Path) -> dict[str, str]:
    with path.open("rb") as source:
        digest = file_digest(source, "sha256").hexdigest()
    return {"path": path.relative_to(Path.cwd()).as_posix(), "sha256": f"sha256:{digest}"}


def migration_metadata() -> dict:
    config = Path.cwd() / "alembic.ini"
    scripts = ScriptDirectory.from_config(Config(config))
    heads = scripts.get_heads()
    if len(heads) != 1:
        raise ValueError("The engine must have one Alembic head for 'alembic upgrade head'.")

    revisions = [
        {
            "revision": script.revision,
            "down_revision": script.down_revision,
            "depends_on": script.dependencies,
            **file_metadata(Path(script.path)),
        }
        for script in scripts.walk_revisions()
    ]
    directory = Path(scripts.dir)
    return {
        "heads": heads,
        "bases": scripts.get_bases(),
        "revisions": sorted(revisions, key=lambda revision: revision["revision"]),
        "supporting_files": [
            file_metadata(path)
            for path in (config, directory / "env.py", directory / "script.py.mako")
        ],
    }


if __name__ == "__main__":
    print(json.dumps({"openapi": app.openapi(), "migrations": migration_metadata()}))
