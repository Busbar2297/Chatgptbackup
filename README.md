# ChatGPT workspace backup for Windows

A single Python 3.12+ script discovers local ChatGPT and Codex data, development projects and custom skills. It creates a portable ZIP with a SHA-256 manifest and verifies every archived file before publishing the backup. Python's standard library is the only dependency.

## Before formatting Windows

Run from the directory containing the script. Choose a private destination on a disk you will keep. Close ChatGPT, Codex and editors where practical so related files reflect the same point in time. Run from a separate PowerShell window.

```powershell
py -3 workspace_backup.py scan --scan-root C:\Projects
py -3 workspace_backup.py backup E:\Backups\work.zip --scan-root C:\Projects
py -3 workspace_backup.py verify E:\Backups\work.zip
```

Omit `--scan-root C:\Projects` if that directory does not exist. Repeat `--scan-root` to find repositories and project manifests under other folders. Use `--depth 8` to search more levels. Repeat `--include PATH` to capture an exact directory or file, including an unregistered workspace, a separate Git worktree's backing repository, or a project on another drive. Use the same selection options for scan and backup. `--profile PATH` selects a different Windows user profile.

Default discovery covers local Codex sessions and SQLite history, settings, artifacts, skills, common project folders, project-like directories directly under the profile, registered projects beneath the profile, OneDrive ChatGPT folders and local desktop app storage. Git metadata and uncommitted files inside selected directories are included. Cloud-only conversations require a separate account export.

The ZIP is unencrypted. Workspace files, chat logs and configuration may contain secrets. Keep the archive in private storage outside this repository. Choose a new filename for each backup. Allocate space for the ZIP and the largest SQLite snapshot. Restore requires space for a verified copy on the target volume.

## Restore

```powershell
py -3 workspace_backup.py restore E:\Backups\work.zip --to E:\RecoveredWork
```

Open `profile` for files from the original Windows profile. Additional drives appear under `drives\<letter>`. The recovery directory must be new. Every restored file is read back and checked before that directory is published.

To reinstall profile files directly, close the desktop apps first and run:

```powershell
py -3 workspace_backup.py restore E:\Backups\work.zip --to-profile "$env:USERPROFILE"
```

Existing identical files are kept. A differing file stops preflight before installation. Add `--overwrite` to explicitly replace conflicts. Direct restore installs verified files individually and can be rerun after an interruption. Use `--to` when the archive includes other drives or when reviewing data before merging. Local desktop storage may depend on the application version and Windows account. Sign in again after reinstalling.

## Existing TAR backups

Pass a folder containing the earlier `.tar` and matching `.tar.json` files in place of a ZIP for either `verify` or `restore`. Keep the complete archive set together. The reader checks the supplied manifests, including their original error lists. A TAR manifest with links requires separate handling.

## Backup scope

SQLite databases with recognized headers and `.db`, `.sqlite` or `.sqlite3` extensions use online snapshots and an integrity check. Ordinary files that visibly change during copying cause the backup to stop. For an active browser, LevelDB and other multi-file stores need the application closed for a consistent snapshot.

The ZIP manifest lists skipped links, junctions, selected dependency caches and SQLite sidecars consolidated into snapshots. Include a link target explicitly if its contents matter. Use `--all-files` to include dependency caches. The backup preserves regular file contents, modification times and empty directories. Recreate Windows permissions, alternate data streams, link topology and machine-bound credentials separately if required. A full disk image serves a different recovery purpose.

SHA-256 detects file damage. Use archives and manifests from trusted storage.

## Restore after formatting Windows

Run from a separate PowerShell window after closing Codex and ChatGPT. The active-profile option resolves the current Windows account automatically, including when its name changed after reinstalling.

```powershell
py -3 workspace_backup.py restore E:\Backups\work.zip --active-profile
py -3 workspace_backup.py restore E:\Preformat-20261129-Work --active-profile
```

Choose either the ZIP or the previous TAR backup folder. Use --overwrite only when you intend to replace conflicting files. Installed files are read back and verified.

If Windows denies access to an old backup, open PowerShell as Administrator and grant the current account access to that specific backup folder first.

```powershell
$backupPath = 'E:\Preformat-20261129-Work'
$accountSid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
takeown /F $backupPath /R /D Y
icacls $backupPath /grant "*${accountSid}:(OI)(CI)RX" /T
```

Then run the restore as your normal Windows user. Desktop databases with active sidecars require the application to be closed. Restoring local application data across versions may require signing in again.
