# Repository Guidelines

## Project Structure

- `iwork_collector/` contains the Python CLI and native messaging host. `service.py` coordinates collection, `storage.py` manages the evidence workspace, and `report.py` writes `bugreport.md`.
- `extension/` contains the Chrome Manifest V3 extension, including its popup, options page, styles, and background worker. Shared JavaScript lives in `extension/lib/`.
- `tests/` contains Python tests, `tests/js/` contains JavaScript tests, and `tests/fixtures/iwork-ticket.html` provides a sample ticket page. `examples/snapshot.json` shows the snapshot format.

## Build, Test, and Development

Run commands from the repository root. The supported environment is Linux with Python 3.10+ and Chrome or Chromium 120+. JavaScript tests use Node.js. Load `extension/` directly as an unpacked extension.

- `python3 -m iwork_collector --root /tmp/iwork-demo demo` generates an offline sample report.
- `python3 -m iwork_collector install-native` registers the native host for the current user. See `extension/INSTALL.md` for browser setup.
- `python3 scripts/verify.py` runs both test suites and checks Python and JavaScript syntax.
- `python3 scripts/package.py` creates `dist/iwork-collector-<version>.zip`.

## Coding Style

Use four spaces and `snake_case` for Python functions and modules. Use two spaces, `camelCase` for JavaScript functions, and ES modules (`.mjs`) in the extension. Follow adjacent formatting and keep the Python runtime dependent only on the standard library.

## Testing Guidelines

Use Python `unittest` in `tests/test_*.py` with `test_*` methods and Node’s `node:test` in `tests/js/*.test.mjs`. Cover changed behavior with focused regression tests and synthetic fixtures. Run suites separately with `python3 -m unittest discover -s tests -v` and `node --test tests/js/*.test.mjs`.

## Commits and Pull Requests

Use a concise subject that names the scope and change. The initial commit uses `iwork-collector 0.1.15: local evidence collection for iWork tickets`. In pull requests, summarize the change, link the issue when available, and list verification commands and results. Include sanitized screenshots for visible popup changes.

## Evidence and Credentials

Keep real ticket content, logs, credentials, and authenticated attachment URLs out of commits and fixtures. Preserve original evidence filenames and redact credentials when writing snapshots and reports.
