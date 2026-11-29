"""Discover, back up, verify and restore Windows development workspaces. Python 3.12+."""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import shutil
import sqlite3
import tarfile
import sys
import tempfile
import time
import tomllib
import zipfile

FORMAT = "chatgpt-workspace-backup/1"
MANIFEST = "backup-manifest.json"
CACHE = {"node_modules", ".gradle", ".dart_tool", "__pycache__"}
MARKERS = {".git", "pyproject.toml", "package.json", "Cargo.toml", "go.mod",
           "settings.gradle", "settings.gradle.kts", "pom.xml", "CMakeLists.txt"}
CODEX = ("sessions archived_sessions worktrees workspaces visualizations attachments "
         "generated_images plans skills rules memories memories_v2 sqlite pets "
         "dictation-history AGENTS.md config.toml RTK.md hooks.json session_index.jsonl "
         ".codex-global-state.json transcription-history.jsonl").split()
BROWSER_DATA = ("IndexedDB", "Local Storage", "Session Storage", "blob_storage",
                "WebStorage", "File System", "Preferences", "config.json")
BLOCK = 1024 * 1024


def linked(path):
    return path.is_symlink() or path.is_junction()


def absolute(path):
    return Path(os.path.abspath(os.path.expanduser(os.path.expandvars(str(path)))))


def discover(args):
    home = absolute(args.profile)
    roots = set()

    def add(path):
        if path.exists() or linked(path):
            roots.add(absolute(path))

    for pattern in ("Documents/Codex", "Documents/ChatGPT", "OneDrive*/Documents/ChatGPT",
                    "OneDrive*/Documents/Codex", ".agents", "AndroidStudioProjects", "source/repos",
                    "develop", "*-workspace", "*-hub",
                    "*-local-rollback-*", "*-ref-quarantine-*", "*-private-publish-*",
                    "*-Source-*", "*-QA-*", "*-transfer-*", "*-Project-Upload-*",
                    "*-npm-verification-*"):
        for path in home.glob(pattern):
            add(path)
    # Loose scripts and standalone checkouts often live directly beneath the profile.
    for folder in home.iterdir():
        if folder.name.startswith(".") or linked(folder) or not folder.is_dir():
            continue
        if folder.name in {"AppData", "OneDrive", "Downloads", "Documents", "Desktop"}:
            continue
        try:
            if any(item.name in MARKERS or item.suffix.lower() in {".sln", ".py", ".sh", ".csproj"}
                   for item in folder.iterdir()):
                add(folder)
        except PermissionError:
            print(f"Cannot inspect {folder}.", file=sys.stderr)
    codex = home / ".codex"
    if home == Path.home() and os.getenv("CODEX_HOME"):
        codex = absolute(os.environ["CODEX_HOME"])
    for name in CODEX:
        add(codex / name)
    for db in codex.glob("*.sqlite"):
        if not db.name.startswith("logs_"):
            add(db)
    config = codex / "config.toml"
    if config.is_file():
        try:
            projects = tomllib.loads(config.read_text(encoding="utf-8-sig")).get("projects", {})
            for name in projects:
                path = Path(name)
                if path.is_absolute() and path.is_relative_to(home) and path != home:
                    add(path)
        except (ValueError, UnicodeError):
            print("Could not parse Codex project settings. Use --include for additional paths.", file=sys.stderr)
    packages = home / "AppData/Local/Packages"
    for pattern in ("OpenAI.ChatGPT*/LocalCache/Roaming/ChatGPT",
                    "OpenAI.Codex_*/LocalCache/Roaming/Codex/web/Codex"):
        for app in packages.glob(pattern):
            for name in BROWSER_DATA:
                add(app / name)
                add(app / "Default" / name)
            for name in ("artifact-sessions", "browser-sidebar-page-states.json"):
                add(app / name)
    for base in args.scan_root:
        base = absolute(base)
        if not base.is_dir():
            raise ValueError(f"Missing scan directory: {base}")
        def fail(error):
            raise error
        for parent, dirs, files in os.walk(base, onerror=fail):
            path = Path(parent)
            if MARKERS.intersection(dirs + files) or any(f.endswith(".sln") for f in files):
                add(path)
                dirs.clear()
            else:
                dirs[:] = [d for d in dirs if d not in CACHE and not linked(path / d)
                           and len(path.relative_to(base).parts) < args.depth]
    for path in map(absolute, args.include):
        if not path.exists():
            raise ValueError(f"Missing include: {path}")
        add(path)
    selected = []
    for path in sorted(roots, key=lambda p: (len(p.parts), str(p).lower())):
        if not any(path.is_relative_to(parent) for parent in selected):
            selected.append(path)
    return home, selected


def member(path, home):
    if path.is_relative_to(home):
        return "profile/" + path.relative_to(home).as_posix()
    if len(path.drive) != 2 or not path.drive[0].isalpha():
        raise ValueError(f"Use a mapped drive for {path}")
    return "drives/" + path.drive[0].upper() + "/" + path.relative_to(path.anchor).as_posix()


def copy_hash(src, dst=None):
    digest = hashlib.sha256()
    while chunk := src.read(BLOCK):
        digest.update(chunk)
        if dst is not None:
            dst.write(chunk)
    return digest.hexdigest()


def sqlite_file(path):
    if path.suffix.lower() not in (".sqlite", ".db", ".sqlite3"):
        return False
    with path.open("rb") as f:
        return f.read(16) == b"SQLite format 3\0"


@contextlib.contextmanager
def source(path, scratch):
    if not sqlite_file(path):
        with path.open("rb") as f:
            yield f
        return
    tmp = scratch / "snapshot"
    try:
        deadline = time.monotonic() + 180
        def progress(status, remaining, total):
            if time.monotonic() > deadline:
                raise TimeoutError(f"SQLite snapshot timed out: {path}")
        uri = path.as_uri() + "?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as src, contextlib.closing(sqlite3.connect(tmp)) as dst:
            src.backup(dst, pages=512, progress=progress)
            if dst.execute("pragma quick_check").fetchall() != [("ok",)]:
                raise ValueError(f"Database integrity check failed: {path}")
        with tmp.open("rb") as f:
            yield f
    finally:
        tmp.unlink(missing_ok=True)


def checked_name(name):
    if not isinstance(name, str):
        raise ValueError("Invalid archive path")
    parts = name.split("/")
    for part in parts:
        if (not part or part in (".", "..") or part.endswith((" ", ".")) or
                any(ord(c) < 32 or c in '<>:"\\|?*' for c in part) or
                (os.path.isreserved(part) if hasattr(os.path, "isreserved") else PureWindowsPath(part).is_reserved())):
            raise ValueError(f"Unsafe archive path: {name!r}")
    if parts[0] != "profile" and not (len(parts) >= 2 and parts[0] == "drives" and
                                      len(parts[1]) == 1 and parts[1] in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
        raise ValueError("Unknown restore root")
    return parts


def inspect_legacy(folder, target):
    archives = sorted(folder.glob("*.tar"))
    if not archives or {p.name + ".json" for p in archives} != {p.name for p in folder.glob("*.tar.json")}:
        raise ValueError("Expected a matching .tar.json manifest for each legacy archive")
    count = 0
    for archive in archives:
        metadata = json.loads(archive.with_suffix(".tar.json").read_text(encoding="utf-8"))
        if metadata["archive"] != archive.name or metadata["errors"] or metadata["links"]:
            raise ValueError(f"Legacy manifest contains errors, links or a different archive name: {archive}")
        expected = metadata["files"]
        seen = set()
        with tarfile.open(archive, "r:") as tar:
            for item in tar:
                parts = checked_name("profile/" + item.name)
                dest = target.joinpath(*parts) if target else None
                if item.isdir():
                    if dest:
                        dest.mkdir(parents=True, exist_ok=True)
                    continue
                if not item.isfile() or item.name in seen or item.name not in expected:
                    raise ValueError(f"Unexpected legacy member: {item.name}")
                with tar.extractfile(item) as src:
                    restore_file(src, dest, expected[item.name], item.name)
                if dest:
                    os.utime(dest, (item.mtime, item.mtime))
                seen.add(item.name)
        if seen != set(expected):
            raise ValueError(f"Incomplete archive: {archive}")
        count += len(seen)
    return count, 0


def restore_file(src, dest, digest, name):
    with contextlib.ExitStack() as stack:
        out = None
        if dest:
            dest.parent.mkdir(parents=True, exist_ok=True)
            out = stack.enter_context(dest.open("xb"))
        if copy_hash(src, out) != digest:
            raise ValueError(f"Hash mismatch: {name}")
    if dest:
        with dest.open("rb") as restored:
            if copy_hash(restored) != digest:
                raise ValueError(f"Restored file differs: {name}")


def inspect_archive(path, target=None):
    if path.is_dir():
        return inspect_legacy(path, target)
    with zipfile.ZipFile(path) as z:
        doc = json.loads(z.read(MANIFEST))
        if doc["format"] != FORMAT:
            raise ValueError("Unsupported archive format")
        names = {MANIFEST}
        destinations = set()
        for entry in doc["entries"]:
            name = entry["path"]
            parts = checked_name(name)
            if name.casefold() in destinations:
                raise ValueError(f"Duplicate path: {name}")
            destinations.add(name.casefold())
            dest = target.joinpath(*parts) if target else None
            if entry["kind"] == "directory":
                if dest:
                    dest.mkdir(parents=True, exist_ok=True)
                continue
            if entry["kind"] != "file":
                raise ValueError("Unknown entry type")
            names.add(name)
            with z.open(name) as f:
                restore_file(f, dest, entry["sha256"], name)
            if dest:
                os.utime(dest, ns=(entry["mtime_ns"], entry["mtime_ns"]))
        actual = z.namelist()
        if len(actual) != len(names) or set(actual) != names:
            raise ValueError("Archive inventory differs from manifest")
    return sum(e["kind"] == "file" for e in doc["entries"]), len(doc["skipped"])


def backup(args):
    home, roots = discover(args)
    if not roots:
        raise ValueError("No sources found. Use --include or --scan-root.")
    output = absolute(args.archive).resolve()
    if output.exists() or any(output.is_relative_to(p.resolve()) for p in roots):
        raise ValueError("Choose a new archive outside the selected sources.")
    script_dir = Path(__file__).resolve().parent
    if (script_dir / ".git").exists() and output.is_relative_to(script_dir):
        raise ValueError("Keep private backups outside the tool repository.")
    output.parent.mkdir(parents=True, exist_ok=True)
    doc = dict(format=FORMAT, roots=[str(r) for r in roots], entries=[], skipped=[])
    with tempfile.TemporaryDirectory(dir=output.parent) as folder:
        scratch = Path(folder)
        archive = scratch / "backup.zip"
        with zipfile.ZipFile(archive, "x", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
            def visit(p):
                name = member(p, home)
                reason = None
                if linked(p):
                    reason = "link or junction"
                elif not args.all_files and p.is_dir() and p.name in CACHE:
                    reason = "dependency cache"
                elif p.name == "LOCK" and p.is_relative_to(home / "AppData") and p.stat().st_size == 0:
                    reason = "browser lock"
                elif p.name.endswith(("-wal", "-shm", "-journal")):
                    base = p.with_name(p.name.rsplit("-", 1)[0])
                    if base.is_file() and sqlite_file(base) and any(base.is_relative_to(r) for r in roots):
                        reason = "included in database snapshot"
                if reason:
                    doc["skipped"].append(dict(path=name, reason=reason))
                    return
                checked_name(name)
                if p.is_dir():
                    doc["entries"].append(dict(path=name, kind="directory"))
                    for child in sorted(p.iterdir()):
                        visit(child)
                    return
                before = p.stat()
                with source(p, scratch) as f, z.open(name, "w", force_zip64=True) as dst:
                    digest = copy_hash(f, dst)
                    direct = Path(f.name) == p
                after = p.stat()
                if direct and (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    raise ValueError(f"File changed during backup. Close the app and retry: {p}")
                doc["entries"].append(dict(path=name, kind="file", sha256=digest, mtime_ns=before.st_mtime_ns))
            for root in roots:
                print(f"Backing up {root}", flush=True)
                visit(root)
            z.writestr(MANIFEST, json.dumps(doc, ensure_ascii=True))
        result = inspect_archive(archive)
        if os.name == "nt":
            archive.rename(output)  # Windows refuses to replace an existing file.
        else:
            os.link(archive, output)
    return result


def apply_profile(stage, dest, overwrite):
    if (stage / "drives").exists():
        raise ValueError("Archive contains additional drive paths. Use --to for a full staged restore.")
    tree = stage / "profile"
    if not tree.is_dir():
        raise ValueError("No profile data to restore")
    files = []
    directories = []
    for item in [tree, *tree.rglob("*")]:
        path = dest / item.relative_to(tree)
        if linked(path) or any(linked(p) for p in path.parents):
            raise ValueError(f"Restore destination crosses a link: {path}")
        if item.is_dir():
            if path.exists() and not path.is_dir():
                raise ValueError(f"Expected a directory: {path}")
            directories.append(path)
            continue
        if path.exists():
            if not path.is_file():
                raise ValueError(f"Expected a regular file: {path}")
            with item.open("rb") as a, path.open("rb") as b:
                if copy_hash(a) == copy_hash(b):
                    continue
            if not overwrite:
                raise ValueError(f"Existing file differs: {path}. Use --to for a separate recovery copy.")
        if sqlite_file(item) and any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
            raise ValueError(f"Database has live sidecar files. Close the application and use --to: {path}")
        files.append((item, path))
    for path in directories:
        path.mkdir(parents=True, exist_ok=True)
    for item, path in files:
        # Staging and target share a volume. Each verified file is installed atomically.
        with item.open("rb") as verified:
            digest = copy_hash(verified)
        if overwrite:
            item.replace(path)
        else:
            item.rename(path)
        with path.open("rb") as installed:
            if copy_hash(installed) != digest:
                raise ValueError(f"Installed file differs: {path}")


def restore(args):
    archive = absolute(args.archive)
    dest = absolute(Path.home() if args.active_profile else args.to or args.to_profile)
    direct = bool(args.active_profile or args.to_profile)
    if args.overwrite and not direct:
        raise ValueError("--overwrite requires --to-profile")
    if not direct and (dest.exists() or linked(dest)):
        raise ValueError("Choose a new restore directory. Existing paths are protected.")
    if any(linked(p) for p in (dest, *dest.parents)):
        raise ValueError("Choose a restore destination without junctions or symlinks.")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest if direct and dest.is_dir() else dest.parent) as folder:
        stage = Path(folder) / "restored"
        stage.mkdir()
        result = inspect_archive(archive, stage)
        if direct:
            apply_profile(stage, dest, args.overwrite)
        else:
            stage.rename(dest)
    print(f"Restored to {dest}")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="operation", required=True)
    for op in ("scan", "backup", "verify", "restore"):
        cmd = sub.add_parser(op)
        if op in ("scan", "backup"):
            cmd.add_argument("--profile", default=str(Path.home()))
            cmd.add_argument("--include", action="append", default=[], metavar="PATH")
            cmd.add_argument("--scan-root", action="append", default=[], metavar="DIR")
            cmd.add_argument("--depth", type=int, default=5)
        if op != "scan":
            cmd.add_argument("archive", type=Path)
        if op == "backup":
            cmd.add_argument("--all-files", action="store_true", help="Include dependency cache directories")
        if op == "restore":
            destination = cmd.add_mutually_exclusive_group(required=True)
            destination.add_argument("--active-profile", action="store_true", help="Restore into the currently signed-in Windows profile")
            destination.add_argument("--to", help="New destination directory")
            destination.add_argument("--to-profile", help="Restore profile-relative files into this Windows profile")
            cmd.add_argument("--overwrite", action="store_true", help="Replace differing files in --to-profile")
    args = parser.parse_args()
    if args.operation == "scan":
        for path in discover(args)[1]:
            print(path)
        return
    if args.operation == "backup":
        doc = backup(args)
    elif args.operation == "restore":
        doc = restore(args)
    else:
        doc = inspect_archive(args.archive)
    count, excluded = doc
    print(f"Verified {count} files. Recorded exclusions: {excluded}.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, sqlite3.Error, zipfile.BadZipFile, EOFError) as exc:
        sys.exit(f"Error: {exc}")
