# Foundation design and extension boundaries

Implemented: identity equality, safe error categories, paging, health enums/results,
clock/ID and audit/event/UoW/metrics ports, standard-library clock/UUID adapters,
explicit settings, safe operational logging, test clocks/IDs and transaction fakes.
See the contract index and source docstrings for exact typed signatures.

## RetryPolicy

The [desktop retry policy](../../src/clinic_management/application/retry.py) caps attempts and elapsed time, applies cancellable backoff and checks committed receipts before replaying the original keyed command. Reads and writes use the same deadline across attempts. See the [connected platform runbook](../runbooks/connected-platform.md) for lost-response recovery.

## DesktopPreferences — DESIGN

Properties: `locale: str`, `window_size: tuple[int,int]`, `theme: str`, file format
version. Proposed `load_preferences(path: Path) -> DesktopPreferences` and
`save_preferences(value: DesktopPreferences, path: Path) -> None`. Validate size,
supported values and version; atomic temporary-file replacement handles crashes.
Invalid preference files can fall back to documented non-sensitive UI defaults.

Consumers: desktop bootstrap/views. Store no patient cache, clinical drafts,
passwords, tokens or database URL. A future encrypted offline clinical feature
needs separate retention/conflict/key design; JSON preferences are not a database.
