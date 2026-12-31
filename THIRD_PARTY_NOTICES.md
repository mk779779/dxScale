# Third-party attribution

The console carries license files under `platform/console/public/third-party/`. They were retained from the exact npm tarballs whose integrity is recorded in the console lockfile.

| Component | Version | License file |
| --- | --- | --- |
| React and React DOM | 19.2.0 | [React and Scheduler license](platform/console/public/third-party/react-scheduler.txt) |
| Scheduler | 0.27.0 | [React and Scheduler license](platform/console/public/third-party/react-scheduler.txt) |
| Vite module preload support | 7.3.8 | [Vite license and bundled notices](platform/console/public/third-party/vite.txt) |

## Alembic migration templates

[The migration environment](platform/migrations/env.py), [revision script template](platform/migrations/script.py.mako) and the generated scaffolding in the [initial metadata migration](platform/migrations/versions/023faa0f1acb_initial_metadata.py) incorporate material from Alembic under the MIT License. The dxScale schema in the migration is first-party source. [Alembic license](https://github.com/sqlalchemy/alembic/blob/rel_1_20_1/LICENSE)

```text
Copyright 2009-2026 Michael Bayer.

Permission is hereby granted, free of charge, to any person obtaining a copy of
this software and associated documentation files (the "Software"), to deal in
the Software without restriction, including without limitation the rights to
use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies
of the Software, and to permit persons to whom the Software is furnished to do
so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Dependency inputs

The [Python lock](platform/uv.lock) and [console npm lock](platform/console/package-lock.json) identify dependency inputs for the platform and console. The [LangGraph example](platform/examples/langgraph-agent/README.md) uses a synthetic task and installs its dependencies from a [hash-pinned wheel list](platform/examples/langgraph-agent/requirements.txt). The optional Claude Agent SDK and any bundled components require review if included in a distribution.

The [platform Dockerfile](platform/Dockerfile) references Node.js, uv, Docker CLI and Python images. The headless and console images inherit the Python base and its OS packages, copy the Docker CLI binary and include Python dependencies. The console image also includes the built console. The [LangGraph example Dockerfile](platform/examples/langgraph-agent/Dockerfile) uses a Python base image and installs the pinned wheel set.

[Docker Compose](platform/compose.yaml) pulls PostgreSQL, Temporal, Silo and the optional sample registry separately. PGSTY publishes the Silo server under AGPL-3.0-or-later. [Silo licensing](https://silo.pgsty.com/about/license/) · [Pinned Silo release license](https://github.com/pgsty/silo/blob/RELEASE.2026-12-26T00-00-00Z/LICENSE)

## Artifact redistribution

Hold public redistribution of built console bundles, platform and example images, and mirrored service images until the components in the exact artifacts have been verified against their license terms. Record the shipped dependencies and image layers for each target architecture and digest, including base-image packages and copied binaries. Include the applicable license texts, copyright notices, attribution and any required corresponding source or offer. Exclude any inputs whose redistribution rights remain unresolved. [Artifact inventory and release tracking](https://github.com/mk779779/dxScale/issues/5)
