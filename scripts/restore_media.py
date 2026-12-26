"""Validate or restore a Shelf media archive safely.

The backup archive is a gzip-compressed tar stream rooted at ``media/``. It is
streamed from stdin so large backups do not need to be copied onto the host or
into a container. The ``validate`` mode reads the whole archive without touching
the media volume. The ``restore`` mode extracts into a private staging
directory on the media volume and only swaps it into place after the full
archive has been validated and extracted.
"""

from __future__ import annotations

import gzip
import os
from pathlib import Path
import shutil
import stat
import sys
import tarfile
import tempfile

DESTINATION = Path("/data/media")
CHUNK_SIZE = 1024 * 1024


def normalized_parts(member: tarfile.TarInfo, seen: set[str]) -> tuple[str, list[str]]:
    name = member.name
    if name.endswith("/") and member.isdir():
        name = name[:-1]
    if not name or name.startswith("/"):
        raise ValueError(f"Invalid path in media archive: {member.name!r}")
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Unsafe path in media archive: {member.name!r}")
    if parts[0] != "media":
        raise ValueError(f"Path outside media/ in archive: {member.name!r}")
    if not (member.isdir() or member.isreg()):
        raise ValueError(f"Unsupported file type in media archive: {member.name!r}")
    if len(parts) == 1 and not member.isdir():
        raise ValueError("The media archive root must be a directory")
    if name in seen:
        raise ValueError(f"Duplicate path in media archive: {member.name!r}")
    seen.add(name)
    return name, parts


def consume_archive(stage: Path | None) -> tuple[int, int]:
    """Read and validate every member, optionally extracting into ``stage``."""
    seen: set[str] = set()
    directory_attrs: list[tuple[Path, int, float]] = []
    root_mode = 0o755
    has_root = False
    count = 0

    compressed = gzip.GzipFile(fileobj=sys.stdin.buffer, mode="rb")
    try:
        with tarfile.open(fileobj=compressed, mode="r|") as archive:
            for member in archive:
                name, parts = normalized_parts(member, seen)
                count += 1
                mode = stat.S_IMODE(member.mode) & 0o777

                if name == "media":
                    has_root = True
                    root_mode = mode
                if stage is None:
                    if member.isreg():
                        source = archive.extractfile(member)
                        if source is None:
                            raise ValueError(f"Could not read {member.name!r}")
                        with source:
                            while source.read(CHUNK_SIZE):
                                pass
                    continue

                if len(parts) == 1:
                    target = stage / "media"
                    target.mkdir(parents=True, exist_ok=True)
                    directory_attrs.append((target, mode, float(member.mtime)))
                    continue

                target = stage.joinpath("media", *parts[1:])
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    directory_attrs.append((target, mode, float(member.mtime)))
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    source = archive.extractfile(member)
                    if source is None:
                        raise ValueError(f"Could not read {member.name!r}")
                    with source, target.open("wb") as output:
                        while True:
                            chunk = source.read(CHUNK_SIZE)
                            if not chunk:
                                break
                            output.write(chunk)
                    os.chmod(target, mode)
                    os.utime(target, (member.mtime, member.mtime))

        # Drain the gzip stream so its CRC/length footer is verified too.
        while compressed.read(CHUNK_SIZE):
            pass
    finally:
        compressed.close()

    if count == 0 or not has_root:
        raise ValueError("Media archive is empty or missing its media/ directory")

    if stage is not None:
        for path, mode, mtime in sorted(
            directory_attrs, key=lambda item: len(item[0].parts), reverse=True
        ):
            os.chmod(path, mode)
            os.utime(path, (mtime, mtime))
    return count, root_mode


def remove_entry(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def restore_media() -> None:
    DESTINATION.mkdir(parents=True, exist_ok=True)
    previous_root_mode = stat.S_IMODE(DESTINATION.stat().st_mode)
    stage = Path(tempfile.mkdtemp(prefix=".restore-stage-", dir=str(DESTINATION)))
    try:
        count, root_mode = consume_archive(stage)
        staged_root = stage / "media"
        if not staged_root.is_dir():
            raise ValueError("Media archive did not produce a media/ directory")

        old = Path(tempfile.mkdtemp(prefix=".restore-old-", dir=str(DESTINATION)))
        moved_old: list[str] = []
        moved_new: list[str] = []
        committed = False
        rollback_ok = False
        try:
            for entry in list(DESTINATION.iterdir()):
                if entry in (stage, old):
                    continue
                os.rename(entry, old / entry.name)
                moved_old.append(entry.name)
            for entry in list(staged_root.iterdir()):
                os.rename(entry, DESTINATION / entry.name)
                moved_new.append(entry.name)
            os.chmod(DESTINATION, root_mode)
            committed = True
        except BaseException:
            try:
                for name in reversed(moved_new):
                    target = DESTINATION / name
                    if target.exists() or target.is_symlink():
                        remove_entry(target)
                for name in reversed(moved_old):
                    os.rename(old / name, DESTINATION / name)
                os.chmod(DESTINATION, previous_root_mode)
                rollback_ok = True
            except BaseException as rollback_error:
                print(
                    "ERROR: media rollback failed; previous media is preserved at "
                    f"{old}: {rollback_error}",
                    file=sys.stderr,
                )
            raise
        finally:
            if (committed or rollback_ok) and old.exists():
                shutil.rmtree(old, ignore_errors=True)
    finally:
        shutil.rmtree(stage, ignore_errors=True)

    print(f"Restored {count} media archive entries.")


def main() -> None:
    if len(sys.argv) != 2 or sys.argv[1] not in ("validate", "restore"):
        raise SystemExit("Usage: restore_media.py validate|restore < archive.tar.gz")
    try:
        if sys.argv[1] == "validate":
            count, _ = consume_archive(None)
            print(f"Validated {count} media archive entries.")
        else:
            restore_media()
    except (ValueError, OSError, EOFError, tarfile.TarError) as exc:
        raise SystemExit(f"Media archive error: {exc}") from None


if __name__ == "__main__":
    main()
