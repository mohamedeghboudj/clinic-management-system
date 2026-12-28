# Windows staff desktop

Use a clean Windows checkout at the reviewed revision and the project Python 3.14 Conda environment. From the repository root run the commands below.

```powershell
python -m pip install --require-hashes -r requirements-dev.txt
python -m pip install --no-deps --no-build-isolation -e .
python -m clinic_management.bootstrap.desktop --smoke-test
./packaging/build-desktop.ps1
Get-FileHash -Algorithm SHA256 dist/ClinicDesktop.zip
```

Keep the build folder and archive outside Git. The script replaces the previous local build. The directory includes Tk, Windows TLS support, timezone data and the six public settings in .env.example. Check the tracked public file before building. Do not place server settings in that file. TLS uses the operating system trust store. No PostgreSQL server is required on a workstation.

## Acceptance

1. Transfer the reviewed archive and independently verify its SHA-256. Extract to a new folder under a clean Windows account without Python or a database client. Run ClinicDesktop.exe from that folder. The executable depends on the adjacent _internal directory.
2. A missing sign-in adapter displays an explicit unavailable message. This is a development preview only. Require auth, patients, scheduling, clinical and billing factories before distribution. Only the bootstrap imports concrete panels.
3. Check 1366 × 768 at 100%, 125% and 150% scaling, high contrast, small windows, keyboard navigation, visible focus and accessible status. Test safe cancellation, denied access and stale edits. Help copies a random support reference only. Never submit private records with diagnostic reports.
4. Test a complete synthetic visit, two workstations, restart and sign-out. Switch identities and confirm no previous record remains visible. Verify the per-user window.json contains only version, locale, window_size and theme. Confirm startup with corrupt settings and read-only storage.
5. Close the application and remove the extracted directory. Optionally remove the user's ClinicDesktop window preferences from Local AppData. Reinstall a clean copy and repeat. Record exact build, machine, results, limitations and independent checks. Use [release recovery](../docs/runbooks/release-recovery.md) before a release decision.

## Integration

The entry point accepts mount_login for auth and mount for each feature. The shell passes only public desktop settings. The server remains responsible for every access decision. Patient labels currently use a shortened reference because Selection carries no display name. Confirm identity using the authorized patient panel. A panel that owns unsaved input can implement can_leave(target: Selection) returning bool on Tk. Rejecting a change keeps the original selection. Sign-out and expiry always clear private state. Never write during show or refresh.

### Optional clinic selection

Set the public `CLINIC_ID` environment variable to the clinic UUID to prefill the sign-in form. Leave it unset for manual entry. This value never grants access. The service validates staff membership on each session.
