# Third-party attribution

The console carries license files under `platform/console/public/third-party/`. They were retained from the exact npm tarballs whose integrity is recorded in the console lockfile.

| Component | Version | License file |
| --- | --- | --- |
| React and React DOM | 19.2.0 | [React and Scheduler license](platform/console/public/third-party/react-scheduler.txt) |
| Scheduler | 0.27.0 | [React and Scheduler license](platform/console/public/third-party/react-scheduler.txt) |
| Vite module preload support | 7.3.8 | [Vite license and bundled notices](platform/console/public/third-party/vite.txt) |

The Python and npm locks and the LangGraph wheel hash list identify other dependency inputs. The Docker build also incorporates OS packages, base-image components and a Docker CLI binary. Determine the exact installed and bundled dependency set and retain its applicable licenses and notices before distributing an image or built console. Review the separately obtained MinIO image and the optional provider SDK and its bundled components before redistributing them. The licenses above apply to the listed third-party components. The dxScale project source has no separate project license.
