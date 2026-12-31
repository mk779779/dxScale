# Local Docker operator guide

## Host and source

Use a dedicated Linux machine or VM with Docker Engine 28 or newer, the Docker Compose plugin (v2.24 or newer), Git and Python 3.10 or newer. Run the commands on that host as a trusted operator with access to the system Docker socket at `/var/run/docker.sock`. Docker access carries host-level privileges. Reserve loopback TCP ports 58000 and 59000 for dxScale and 55000 for the optional sample registry. Keep the host and its Docker socket limited to trusted operators. Docker Engine 28 corrected a loopback port publishing issue for hosts on the same network segment. [Docker port publishing documentation](https://docs.docker.com/engine/network/port-publishing/)

The first build needs upstream access to the image, Python and npm registries. The Dockerfile and Compose select dependency images by digest. The Python runtime dependencies are installed from the frozen uv lock using wheels. The console uses its committed npm lock. The S3 service is backed by Silo. [Silo container documentation](https://silo.pgsty.com/operations/deployments/baremetal-deploy-minio-as-a-container/)

Clone [the public source repository](https://github.com/mk779779/dxscale-source), check out the reviewed commit and run the installer from the checkout root. The installer stages only the committed platform allowlist and the committed Compose file. Retain access to the installation's source commit for recovery.

## Start and verify

```sh
python3 tools/install.py up
python3 tools/install.py probe
python3 tools/install.py ps
```

The first startup starts PostgreSQL, Temporal and the S3 service, applies migrations, creates the artifact bucket and provisions a workspace named **Local workspace** with an operator key. The installer reports the private operator file path. Open that file in a trusted editor and use the `api_key` value in the console at [http://127.0.0.1:58000/console/](http://127.0.0.1:58000/console/). On the Linux host the API is at [http://127.0.0.1:58000](http://127.0.0.1:58000). The S3 artifact endpoint is on loopback port 59000.

The state directory defaults to `${XDG_STATE_HOME:-$HOME/.local/state}/dxscale`. To use a different path outside your checkout, add `--state-dir /absolute/private/dxscale` before the subcommand. Keep the state directory and backups private. The credential directory and files are restricted to the installing user. The Docker daemon and its administrators can read service configuration. Re-running `up` with the same state reuses the source commit, database credentials, workspace identity and operator key. `info` displays the state directory, Compose project and commit. To qualify a newer reviewed commit, use a fresh state directory and free the required loopback ports before starting it.

The probe checks API health, dependency readiness, authenticated workspace access and the packaged console assets. For a headless deployment, run:

```sh
python3 tools/install.py up --headless
python3 tools/install.py probe --headless
```

The headless build skips Node and the browser asset build. Both variants expose the same API and packaged CLI. The CLI wrapper reads the local operator credential from private state, connects through the API container and accepts a host manifest path for `cli deploy`:

```sh
python3 tools/install.py cli session
```

## Run approved images

The `trusted-worker` profile gives the execution worker access to the host Docker daemon. Use it on a dedicated disposable Linux host and run only image digests you reviewed. Pull the approved image on the same host before starting the worker, especially for authenticated registries:

```sh
: "${image:?Set the reviewed agent image reference with @sha256:digest}"
docker --host unix:///var/run/docker.sock pull "$image"
python3 tools/install.py up --trusted-worker --approved-image "$image"
```

Supply one `--approved-image` per permitted reference. Reuse those flags on startup to keep execution enabled. The optional `--sample-registry` flag starts a persistent loopback OCI registry for the [synthetic LangGraph fixture](../platform/examples/langgraph-agent/README.md). Keep downloads, uploads and clients on this host. The loopback registry is unauthenticated.

To configure the console sample, add `--sample-image "$image"` alongside `--sample-registry`, `--trusted-worker`, `--approved-image "$image"`. Choose the exact approved image reference, including its digest. The selection applies to that startup. Omit it on a later `up` to clear the sample configuration while keeping the requested profiles.

The fixture runs without a provider account or key. Provider-backed runs require a separately scoped credential grant supplied by the operator. This installer leaves provider grants unconfigured. Keep raw keys out of images, manifests and browser configuration. GitHub source import and builds from an approved operator-owned repository follow independent qualification of that flow.

Allow queued and running work to finish before disabling the worker or stopping the stack. Stop with `python3 tools/install.py down`. This preserves the named database, object and sample registry volumes, the worker directories and the private credentials. `python3 tools/install.py down --volumes` deletes the installation's named volumes. The host state directory still contains credential files and worker data. Remove that directory separately when intentionally retiring the installation.

## Back up a stopped installation

Back up the metadata database, Temporal database, object data, optional sample registry, worker directories and private credentials together. Drain the worker and pause writes before stopping the stack. The archives include private credentials and workspace data. Store them in encrypted, access-controlled storage.

The following commands use the default state directory. Update `state` and pass the same directory to the installer if you selected a custom path. Run the volume commands with the same system Docker daemon.

```sh
set -eu
umask 077
state=${XDG_STATE_HOME:-$HOME/.local/state}/dxscale
backup=$(mktemp -d "$HOME/dxscale-backup.XXXXXXXX")
helper=python:3.12-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df
project=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["project"])' \
  "$state/credentials/installation.json")
dock() { docker --host unix:///var/run/docker.sock "$@"; }

python3 tools/install.py --state-dir "$state" down
cp -a "$state/credentials" "$backup/"
for part in metadata temporal-data objects samples; do
  volume=${project}_${part}
  if [ "$part" = samples ] && ! dock volume inspect "$volume" >/dev/null 2>&1; then
    continue
  fi
  dock volume inspect "$volume" >/dev/null
  dock run --rm --network none --mount "type=volume,source=$volume,target=/data,readonly" \
    "$helper" tar -C /data -cpf - . > "$backup/$part.tar"
done
sudo tar --numeric-owner -C "$state" -cpf - workspaces execution > "$backup/worker-state.tar"
printf 'Backup directory: %s\n' "$backup"
```

## Restore on a clean host

Use a dedicated clean Linux Docker host and a backup that successfully completed. Restore to the same absolute state directory and installing user ID. Check out the source commit recorded as `revision` in the backed-up `credentials/installation.json`. Use the same variables and `dock` function as in the backup example, with `backup` set to the existing backup and `project` read from its credentials.

```sh
set -eu
umask 077
project=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["project"])' \
  "$backup/credentials/installation.json")
test ! -e "$state"
for part in metadata temporal-data objects; do
  test -s "$backup/$part.tar"
done
test -s "$backup/worker-state.tar"
for part in metadata temporal-data objects samples; do
  if dock volume inspect "${project}_${part}" >/dev/null 2>&1; then
    printf 'Restore requires empty target volumes for %s\n' "$project" >&2
    exit 1
  fi
done

mkdir -p "$state"
cp -a "$backup/credentials" "$state/"
for part in metadata temporal-data objects samples; do
  if [ "$part" = samples ] && [ ! -s "$backup/$part.tar" ]; then
    continue
  fi
  volume=${project}_${part}
  dock volume create --label "com.docker.compose.project=$project" \
    --label "com.docker.compose.volume=$part" "$volume" >/dev/null
  dock run --rm -i --network none --mount "type=volume,source=$volume,target=/data" \
    "$helper" tar --numeric-owner -C /data -xpf - < "$backup/$part.tar"
done
sudo tar --numeric-owner -C "$state" -xpf - < "$backup/worker-state.tar"
python3 tools/install.py --state-dir "$state" up
python3 tools/install.py --state-dir "$state" probe
```

Use the corresponding headless flag if that was your build mode. Verify a known saved run and retrieve a known artifact before resuming writes. Re-enable the registry and worker only after verifying the restored workspace and reviewing the approved image digests. A consistent snapshot requires drained runs; Docker containers that were executing on the original host are ephemeral.
