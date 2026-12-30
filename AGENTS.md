# Fork release contract

- Shared primary branch: `main`. Its successful GHCR build publishes `latest` and an immutable commit tag for ARM64 and AMD64. Other branches must not move `latest`.
- After merging an upstream release, update `UPSTREAM_VERSION` in `.github/workflows/main.yml`: the UI compares it with the latest upstream release name.
- Preserve runtime modifications before replacing an existing local image. The legacy Socket.IO log handler intentionally converts messages to text and tolerates formatter errors; do not revert it to emitting arbitrary `record.msg` objects.
- Database and user script mounts are runtime-owned: never replace them with repository defaults. Preserve media/download volumes and their encoding options.
- Offline checks: `python -m unittest tests.test_settings tests.test_socket_logging`, `python -m unittest tests.test_new_parts tests.test_import` (separate process: it stubs third-party modules) and `python -m compileall -q src`. `tests/test_components.py` is a live integration harness, not a hermetic CI suite; it starts services and makes external requests.
- Before deployment, back up runtime configuration, preserve the previous image/container, and verify mounts, environment, ports, health and image revision. Never commit runtime credentials or databases.
