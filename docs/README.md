# Documentation

All Taranis AI documentation lives in this directory. Pick the folder by audience:

| Folder | Audience | Published |
| --- | --- | --- |
| [`user/`](user/README.md) | Analysts, administrators and operators who deploy and run Taranis AI | Yes, at <https://taranis.ai/docs/> |
| [`dev/`](dev/README.md) | Human and agent developers: workflow, architecture, contracts, release steps | No |

## Where new documentation goes

- How to use, configure, deploy or upgrade Taranis AI: `user/`. Follow the conventions in [`user/README.md`](user/README.md).
- How the code works, contracts, pitfalls, tests and maintainer procedures: `dev/`, indexed in [`dev/README.md`](dev/README.md).
- A topic that needs both gets one page in each folder. Each page links to the other instead of repeating it.
- Nothing else lives at the top of `docs/`: every page belongs in `user/` or `dev/`.
- Roadmaps and open questions go in GitHub issues, not here.
- Component READMEs (`src/*/README.md`, `docker/`, `deploy/`) only point into this directory. The root [`README.md`](../README.md) and [`dev/README.md`](../dev/README.md) are the exceptions.
