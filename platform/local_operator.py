"""Local installation entry points invoked by the host operator over standard input."""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from sqlalchemy.dialects.postgresql import insert

from dxscale.db.models import APIKey, Tenant
from dxscale.db.session import dispose_database, get_session_factory
from dxscale.services.auth import hash_key
from dxscale.services.bootstrap import ROLES


class WorkspaceMismatch(Exception):
    pass


async def bootstrap(operator):
    """Create the first tenant and key together, or verify the recorded identity."""
    tenant_id, key_id = operator["tenant_id"], operator["key_id"]
    key_hash = hash_key(operator["api_key"])
    factory = get_session_factory()
    try:
        async with factory() as db, db.begin():
            tenant = await db.scalar(
                insert(Tenant)
                .values(id=tenant_id, name="Local workspace")
                .on_conflict_do_nothing(index_elements=[Tenant.id])
                .returning(Tenant.id)
            )
            if tenant is not None:
                db.add(APIKey(
                    id=key_id, tenant_id=tenant_id, key_hash=key_hash, roles=sorted(ROLES)
                ))
            else:
                key = await db.get(APIKey, key_id)
                if key is None or key.tenant_id != tenant_id or key.key_hash != key_hash:
                    raise WorkspaceMismatch
    finally:
        await dispose_database()


def cli(payload, args):
    env = os.environ | {
        "DXSCALE_API_KEY": payload["api_key"],
        "DXSCALE_API_URL": "http://127.0.0.1:8000",
    }
    with tempfile.TemporaryDirectory() as directory:
        if "manifest" in payload:
            path = Path(directory) / "dxscale.yaml"
            path.write_text(payload["manifest"], encoding="utf-8")
            args = ["deploy", str(path), *args[2:]]
        return subprocess.run(["dxscale", *args], env=env, check=False).returncode


def main():
    mode, *args = sys.argv[1:]
    payload = json.load(sys.stdin)
    if mode == "cli":
        return cli(payload, args)
    try:
        asyncio.run(bootstrap(payload))
    except WorkspaceMismatch:
        print("Existing workspace does not match the local operator record.", file=sys.stderr)
        return 1
    except Exception:
        print("Local workspace bootstrap failed. Check the metadata database.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
