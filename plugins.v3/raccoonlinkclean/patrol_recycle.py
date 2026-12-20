# -*- coding: utf-8 -*-
"""Transactional, MP-root-scoped recycle-bin filesystem operations.

This module does not talk to downloaders or execute deletion plans. Callers
must supply an explicit MoviePilot-configured root and a fresh file identity.
"""
import errno
import json
import os
import re
import stat
import time
import uuid


_BIN_NAME = ".raccoonlinkclean-recycle-bin"
_MANIFEST_DIR_NAME = ".manifests"
_COPY_CHUNK = 1024 * 1024
_CATEGORY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_FINGERPRINT_FIELDS = ("dev", "ino", "size", "mtime_ns", "nlink")


class RecycleError(Exception):
    """A recycle operation failed without silently discarding file data."""

    def __init__(self, message, recovery_path=None):
        super().__init__(message)
        self.recovery_path = recovery_path


class RecycleBin:
    """Category-scoped recycle storage below one configured download root."""

    def __init__(self, configured_root):
        if not isinstance(configured_root, (str, bytes, os.PathLike)):
            raise RecycleError("configured root is invalid")
        try:
            configured_root = os.fsdecode(os.fspath(configured_root))
            raw = os.path.abspath(os.path.expanduser(configured_root))
            root = os.path.realpath(raw)
            info = os.lstat(raw)
        except (OSError, TypeError, ValueError) as exc:
            raise RecycleError("configured root is unavailable") from exc
        if (os.path.normcase(raw) != os.path.normcase(root)
                or not stat.S_ISDIR(info.st_mode)
                or not os.access(raw, os.R_OK | os.W_OK | os.X_OK)):
            raise RecycleError("configured root is not a safe writable directory")
        self.root = root
        self.bin_root = os.path.join(root, _BIN_NAME)

    @staticmethod
    def _category(value):
        if not isinstance(value, str) or not _CATEGORY_RE.fullmatch(value):
            raise RecycleError("category name is invalid")
        return value

    @staticmethod
    def _mtime_ns(info):
        value = getattr(info, "st_mtime_ns", None)
        if value is None:
            value = int(info.st_mtime * 1_000_000_000)
        return int(value)

    @classmethod
    def _fingerprint(cls, info):
        return {"dev": int(info.st_dev), "ino": int(info.st_ino),
                "size": int(info.st_size), "mtime_ns": cls._mtime_ns(info),
                "nlink": int(info.st_nlink)}

    @classmethod
    def _fingerprint_matches(cls, info, expected):
        if not isinstance(expected, dict):
            return False
        actual = cls._fingerprint(info)
        return all(key in expected and expected[key] == actual[key]
                   for key in _FINGERPRINT_FIELDS)

    def _inside_root(self, path, include_root=False):
        try:
            resolved = os.path.realpath(os.path.abspath(path))
            common = os.path.commonpath((self.root, resolved))
        except (OSError, TypeError, ValueError):
            return False
        if os.path.normcase(common) != os.path.normcase(self.root):
            return False
        return include_root or os.path.normcase(resolved) != os.path.normcase(self.root)

    def _inside_bin(self, path):
        try:
            bin_root = os.path.normcase(os.path.realpath(self.bin_root))
            resolved = os.path.normcase(os.path.realpath(os.path.abspath(path)))
            return os.path.commonpath((bin_root, resolved)) == bin_root
        except (OSError, TypeError, ValueError):
            return False

    def _reject_symlink_components(self, path, include_target=True):
        absolute = os.path.abspath(path)
        if not self._inside_root(absolute, include_root=True):
            raise RecycleError("path escapes the configured root")
        relative = os.path.relpath(absolute, self.root)
        current = self.root
        parts = [] if relative == "." else relative.split(os.sep)
        limit = len(parts) if include_target else max(0, len(parts) - 1)
        for part in parts[:limit]:
            if part in ("", ".", ".."):
                raise RecycleError("path contains an unsafe component")
            current = os.path.join(current, part)
            try:
                info = os.lstat(current)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise RecycleError("path component cannot be inspected") from exc
            if stat.S_ISLNK(info.st_mode):
                raise RecycleError("symbolic links are not accepted")
        return absolute

    def _ensure_directory(self, path):
        path = self._reject_symlink_components(path, include_target=False)
        relative = os.path.relpath(path, self.root)
        current = self.root
        if relative != ".":
            for part in relative.split(os.sep):
                if part in ("", ".", ".."):
                    raise RecycleError("directory path is unsafe")
                current = os.path.join(current, part)
                try:
                    os.mkdir(current)
                except FileExistsError:
                    pass
                except OSError as exc:
                    raise RecycleError("cannot create recycle directory") from exc
                try:
                    info = os.lstat(current)
                except OSError as exc:
                    raise RecycleError("recycle directory cannot be inspected") from exc
                if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
                    raise RecycleError("recycle path is not a real directory")

    @staticmethod
    def _utime_ns(path, value):
        try:
            os.utime(path, ns=(value, value), follow_symlinks=False)
        except (NotImplementedError, TypeError, ValueError):
            os.utime(path, ns=(value, value))

    @staticmethod
    def _fsync_file(path):
        flags = (os.O_WRONLY if os.name == "nt" else os.O_RDONLY) \
            | getattr(os, "O_BINARY", 0)
        try:
            descriptor = os.open(path, flags)
        except OSError:
            if os.name == "nt":
                return
            raise
        try:
            try:
                os.fsync(descriptor)
            except OSError:
                if os.name != "nt":
                    raise
        finally:
            os.close(descriptor)

    @staticmethod
    def _fsync_directory(path):
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        try:
            descriptor = os.open(path, flags)
        except OSError:
            if os.name == "nt":
                return
            raise
        try:
            os.fsync(descriptor)
        except OSError:
            if os.name != "nt":
                raise
        finally:
            os.close(descriptor)

    def _source(self, entry):
        if not isinstance(entry, dict):
            raise RecycleError("file entry is invalid")
        path = entry.get("path")
        if not isinstance(path, (str, bytes, os.PathLike)):
            raise RecycleError("source path is invalid")
        try:
            path = os.path.abspath(os.path.expanduser(os.fsdecode(os.fspath(path))))
        except (OSError, TypeError, ValueError) as exc:
            raise RecycleError("source path is invalid") from exc
        if not self._inside_root(path, include_root=False):
            raise RecycleError("source is outside the configured root")
        if self._inside_bin(path):
            raise RecycleError("source is already inside the recycle bin")
        self._reject_symlink_components(path, include_target=True)
        try:
            info = os.lstat(path)
        except OSError as exc:
            raise RecycleError("source file is unavailable") from exc
        if (not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
                or info.st_nlink != 1):
            raise RecycleError("source is not a single-link regular file")
        expected = entry.get("fingerprint")
        if not self._fingerprint_matches(info, expected):
            raise RecycleError("source fingerprint changed")
        relative = os.path.relpath(path, self.root)
        if relative == "." or relative.startswith(".." + os.sep):
            raise RecycleError("source relative path is unsafe")
        return path, relative, info, dict(expected)

    def _destination(self, transaction_dir, relative):
        target = os.path.join(transaction_dir, relative)
        if not self._inside_root(target, include_root=False):
            raise RecycleError("recycle destination escaped the configured root")
        parent = os.path.dirname(target)
        self._ensure_directory(parent)
        self._reject_symlink_components(target, include_target=False)
        if os.path.lexists(target):
            stem, suffix = os.path.splitext(target)
            target = f"{stem}.raccoonlinkclean-{uuid.uuid4().hex}{suffix}"
            if os.path.lexists(target):
                raise RecycleError("recycle destination collision")
        return target

    def _stamp_recycled(self, path, now_ns):
        self._utime_ns(path, now_ns)
        self._fsync_file(path)
        self._fsync_directory(os.path.dirname(path))
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise RecycleError("recycled target is not a regular file")
        return self._fingerprint(info)

    def _copy_exclusive(self, source, destination, mode):
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        descriptor = os.open(destination, flags, stat.S_IMODE(mode))
        try:
            with os.fdopen(descriptor, "wb") as out_file:
                with open(source, "rb") as in_file:
                    while True:
                        block = in_file.read(_COPY_CHUNK)
                        if not block:
                            break
                        out_file.write(block)
                out_file.flush()
                try:
                    os.fsync(out_file.fileno())
                except OSError:
                    if os.name != "nt":
                        raise
        except Exception as exc:
            try:
                os.unlink(destination)
            except FileNotFoundError:
                pass
            except OSError as cleanup_error:
                raise RecycleError(
                    f"partial copy remains at {destination}: {cleanup_error}",
                    recovery_path=destination) from exc
            raise

    def _move_one(self, entry, transaction_dir, now_ns):
        source, relative, source_info, original_fp = self._source(entry)
        destination = self._destination(transaction_dir, relative)
        try:
            os.rename(source, destination)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise RecycleError("cannot move source into recycle bin") from exc
            self._copy_exclusive(source, destination, source_info.st_mode)
            copied_info = os.lstat(destination)
            if (not stat.S_ISREG(copied_info.st_mode)
                    or copied_info.st_size != original_fp["size"]):
                try:
                    os.unlink(destination)
                except OSError:
                    pass
                raise RecycleError("cross-device copy verification failed")
            try:
                self._reject_symlink_components(source, include_target=True)
                current = os.lstat(source)
                if not self._fingerprint_matches(current, original_fp):
                    raise RecycleError("source changed during cross-device copy")
                recycled_fp = self._stamp_recycled(destination, now_ns)
                transaction = {"original_path": source,
                               "recycled_path": destination,
                               "relative_path": relative, "method": "copy",
                               "original_fingerprint": original_fp,
                               "recycled_fingerprint": recycled_fp,
                               "bytes": original_fp["size"]}
                os.unlink(source)
                try:
                    self._fsync_directory(os.path.dirname(source))
                except OSError as exc:
                    restored = self.rollback([transaction])
                    if not restored["success"]:
                        raise RecycleError(
                            "source unlink completed but rollback needs recovery at "
                            + destination, recovery_path=destination) from exc
                    raise RecycleError("cannot durably commit cross-device move") from exc
                return transaction
            except Exception:
                # If the original still exists, the destination is only a
                # duplicate copy; remove it. If the original is absent, retain
                # the bucket copy so no data is silently lost.
                if os.path.lexists(source):
                    try:
                        os.unlink(destination)
                    except OSError:
                        pass
                raise

        try:
            recycled_fp = self._stamp_recycled(destination, now_ns)
        except Exception as exc:
            # A rename keeps the same inode. Restore it before surfacing failure.
            try:
                if not os.path.lexists(source):
                    os.rename(destination, source)
                    self._utime_ns(source, original_fp["mtime_ns"])
                    self._fsync_file(source)
                    self._fsync_directory(os.path.dirname(source))
            except OSError as restore_error:
                raise RecycleError(
                    "recycle move needs manual recovery at " + destination,
                    recovery_path=destination) from restore_error
            raise RecycleError("cannot durably commit recycle move") from exc
        return {"original_path": source, "recycled_path": destination,
                "relative_path": relative, "method": "rename",
                "original_fingerprint": original_fp,
                "recycled_fingerprint": recycled_fp,
                "bytes": original_fp["size"]}


    @property
    def _manifest_dir(self):
        return os.path.join(self.bin_root, _MANIFEST_DIR_NAME)

    def _register_manifest(self, manifest, category, now):
        """Persist the transaction manifest inside the bin.

        Expiry purge only ever deletes files registered here, so a file
        that merely sits in the bin (copied in by hand, or left by an old
        version without a registry) is never auto-purged.
        """
        self._ensure_directory(self._manifest_dir)
        for entry in manifest:
            entry["recycled_at"] = float(now)
            entry["category"] = category
        payload = {"version": 1, "category": category,
                   "recycled_at": float(now), "entries": manifest}
        for _attempt in range(8):
            name = uuid.uuid4().hex + ".json"
            target = os.path.join(self._manifest_dir, name)
            temporary = target + ".tmp"
            try:
                descriptor = os.open(
                    temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                    | getattr(os, "O_BINARY", 0), 0o644)
                break
            except FileExistsError:
                continue
        else:
            raise RecycleError("cannot reserve a recycle manifest file")
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
            self._fsync_directory(self._manifest_dir)
        except Exception as exc:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise RecycleError("cannot register recycle manifest") from exc
        return target

    def _load_manifests(self):
        """Return [(manifest_file, payload)] for readable registry files."""
        loaded = []
        errors = []
        if not os.path.isdir(self._manifest_dir):
            return loaded, errors
        try:
            names = sorted(os.listdir(self._manifest_dir))
        except OSError as exc:
            return loaded, [str(exc)]
        for name in names:
            if not name.endswith(".json"):
                continue
            path = os.path.join(self._manifest_dir, name)
            try:
                info = os.lstat(path)
                if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                    errors.append("unsafe recycle manifest skipped")
                    continue
                with open(path, "r", encoding="utf-8") as handle:
                    payload = json.load(handle)
                if not isinstance(payload, dict) or not isinstance(
                        payload.get("entries"), list):
                    raise ValueError("manifest shape invalid")
            except (OSError, ValueError) as exc:
                errors.append("unreadable recycle manifest skipped: %s" % exc)
                continue
            loaded.append((path, payload))
        return loaded, errors

    def _unregister_recycled(self, recycled_paths):
        """Drop registry entries for files that left the bin."""
        wanted = {os.path.normcase(os.path.abspath(str(path)))
                  for path in recycled_paths if path}
        if not wanted:
            return []
        errors = []
        loaded, load_errors = self._load_manifests()
        errors.extend(load_errors)
        for path, payload in loaded:
            entries = payload.get("entries", [])
            kept = [entry for entry in entries
                    if not isinstance(entry, dict)
                    or os.path.normcase(os.path.abspath(
                        str(entry.get("recycled_path") or ""))) not in wanted]
            if len(kept) == len(entries):
                continue
            try:
                if kept:
                    payload["entries"] = kept
                    temporary = path + ".tmp"
                    with open(temporary, "w", encoding="utf-8") as handle:
                        json.dump(payload, handle, ensure_ascii=False,
                                  sort_keys=True)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(temporary, path)
                else:
                    os.unlink(path)
                self._fsync_directory(self._manifest_dir)
            except OSError as exc:
                errors.append(str(exc))
        return errors

    def move_batch(self, entries, category, now=None):
        """Move all entries or roll already-moved files back in reverse order."""
        category = self._category(category)
        now = time.time() if now is None else float(now)
        if not isinstance(entries, (list, tuple)) or not entries:
            return {"success": False, "manifest": [], "error": "empty file batch",
                    "rollback_errors": []}
        now_ns = int(now * 1_000_000_000)
        manifest = []
        seen = set()
        transaction_dir = None
        try:
            category_dir = os.path.join(self.bin_root, category)
            self._ensure_directory(category_dir)
            for _attempt in range(8):
                transaction_dir = os.path.join(category_dir, uuid.uuid4().hex)
                try:
                    os.mkdir(transaction_dir)
                    break
                except FileExistsError:
                    continue
            else:
                raise RecycleError("cannot reserve a unique recycle transaction directory")
            for entry in entries:
                source, _relative, _info, _fp = self._source(entry)
                key = os.path.normcase(source)
                if key in seen:
                    raise RecycleError("file batch contains duplicate source paths")
                seen.add(key)
                manifest.append(self._move_one(entry, transaction_dir, now_ns))
            manifest_file = self._register_manifest(manifest, category, now)
            return {"success": True, "manifest": manifest, "error": "",
                    "manifest_file": manifest_file, "rollback_errors": []}
        except Exception as exc:
            rollback = self.rollback(manifest)
            if transaction_dir and os.path.isdir(transaction_dir):
                try:
                    os.rmdir(transaction_dir)
                    self._fsync_directory(os.path.dirname(transaction_dir))
                except OSError:
                    pass
            return {"success": False, "manifest": manifest,
                    "error": str(exc),
                    "rollback_errors": rollback.get("errors", [])}

    def _check_recycled_entry(self, entry):
        if not isinstance(entry, dict):
            raise RecycleError("recycle manifest entry is invalid")
        source = os.path.abspath(str(entry.get("original_path") or ""))
        recycled = os.path.abspath(str(entry.get("recycled_path") or ""))
        if not self._inside_root(source, include_root=False) \
                or not self._inside_root(recycled, include_root=False):
            raise RecycleError("rollback path escapes the configured root")
        self._reject_symlink_components(recycled, include_target=True)
        try:
            common = os.path.commonpath((os.path.normcase(self.bin_root),
                                         os.path.normcase(os.path.realpath(recycled))))
        except (OSError, ValueError):
            raise RecycleError("rollback source is outside the recycle bin")
        if common != os.path.normcase(self.bin_root):
            raise RecycleError("rollback source is outside the recycle bin")
        info = os.lstat(recycled)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not self._fingerprint_matches(
                    info, entry.get("recycled_fingerprint"))):
            raise RecycleError("recycled file identity changed")
        if os.path.lexists(source):
            raise RecycleError("original path is occupied; refusing overwrite")
        return source, recycled, info

    def rollback(self, manifest):
        """Restore a committed move list in reverse order without overwriting."""
        errors = []
        restored = 0
        for entry in reversed(list(manifest or [])):
            try:
                source, recycled, info = self._check_recycled_entry(entry)
                self._ensure_directory(os.path.dirname(source))
                if entry.get("method") == "rename":
                    os.rename(recycled, source)
                    original_ns = int(entry["original_fingerprint"]["mtime_ns"])
                    self._utime_ns(source, original_ns)
                    self._fsync_file(source)
                elif entry.get("method") == "copy":
                    self._copy_exclusive(recycled, source, info.st_mode)
                    source_info = os.lstat(source)
                    if source_info.st_size != entry["original_fingerprint"]["size"]:
                        os.unlink(source)
                        raise RecycleError("rollback copy verification failed")
                    original_ns = int(entry["original_fingerprint"]["mtime_ns"])
                    self._utime_ns(source, original_ns)
                    self._fsync_file(source)
                    os.unlink(recycled)
                else:
                    raise RecycleError("recycle manifest method is invalid")
                self._fsync_directory(os.path.dirname(source))
                if os.path.lexists(recycled):
                    self._fsync_directory(os.path.dirname(recycled))
                restored += 1
            except Exception as exc:
                errors.append({"recycled_path": str((entry or {}).get("recycled_path", "")),
                               "error": str(exc)})
        if restored:
            done = [entry.get("recycled_path") for entry in (manifest or [])
                    if isinstance(entry, dict)
                    and not os.path.lexists(str(entry.get("recycled_path") or ""))]
            errors.extend(self._unregister_recycled(done))
        return {"success": not errors, "restored": restored, "errors": errors}

    def purge_manifest(self, manifest):
        """Permanently purge only a specific, verified recycle transaction."""
        removed = 0
        freed = 0
        errors = []
        entries = list(manifest or [])
        checked = []
        try:
            for entry in entries:
                source, recycled, info = self._check_recycled_entry(entry)
                checked.append((entry, source, recycled, info))
        except Exception as exc:
            return {"success": False, "items": 0, "bytes": 0,
                    "errors": [str(exc)]}
        for entry, source, recycled, info in checked:
            try:
                self._reject_symlink_components(recycled, include_target=True)
                current = os.lstat(recycled)
                if (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
                        or not self._fingerprint_matches(
                            current, entry.get("recycled_fingerprint"))):
                    raise RecycleError("recycled file changed before permanent purge")
                os.unlink(recycled)
                self._fsync_directory(os.path.dirname(recycled))
                removed += 1
                freed += int(current.st_size)
            except Exception as exc:
                errors.append(str(exc))
        if removed:
            done = [recycled for _entry, _source, recycled, _info in checked
                    if not os.path.lexists(recycled)]
            errors.extend(self._unregister_recycled(done))
        return {"success": not errors, "items": removed, "bytes": freed,
                "errors": errors}

    def purge_expired(self, retention_days=7, now=None, protected_paths=()):
        """Delete only expired, manifest-registered files in this recycle bin."""
        try:
            days = int(retention_days)
        except (TypeError, ValueError, OverflowError):
            return {"success": False, "items": 0, "bytes": 0,
                    "errors": ["retention days are invalid"]}
        if isinstance(retention_days, bool) or days < 0:
            return {"success": False, "items": 0, "bytes": 0,
                    "errors": ["retention days are invalid"]}
        now = time.time() if now is None else float(now)
        cutoff = now - days * 86400
        if not os.path.lexists(self.bin_root):
            return {"success": True, "items": 0, "bytes": 0, "errors": []}
        try:
            self._reject_symlink_components(self.bin_root, include_target=True)
            root_info = os.lstat(self.bin_root)
            if not stat.S_ISDIR(root_info.st_mode) or stat.S_ISLNK(root_info.st_mode):
                return {"success": False, "items": 0, "bytes": 0,
                        "errors": ["recycle bin is not a real directory"]}
        except (OSError, RecycleError) as exc:
            return {"success": False, "items": 0, "bytes": 0,
                    "errors": [str(exc)]}

        # Only manifest-registered files may expire.  Anything else found
        # in the bin (manual copies, legacy files without a registry
        # entry, recovery-pending files) is left for a human.
        protected = {os.path.normcase(os.path.realpath(str(path)))
                     for path in (protected_paths or ()) if path}
        loaded, errors = self._load_manifests()
        removed = 0
        freed = 0
        purged_paths = []
        touched_dirs = []
        for _manifest_file, payload in loaded:
            for entry in payload.get("entries", []):
                if not isinstance(entry, dict):
                    errors.append("invalid recycle manifest entry skipped")
                    continue
                recycled = str(entry.get("recycled_path") or "")
                if not recycled or not self._inside_bin(recycled):
                    errors.append("registered recycle path escapes the bin; skipped")
                    continue
                if os.path.normcase(os.path.realpath(recycled)) in protected:
                    continue
                recycled_at = entry.get("recycled_at",
                                        payload.get("recycled_at"))
                try:
                    expired = float(recycled_at) <= cutoff
                except (TypeError, ValueError):
                    expired = False
                if not expired:
                    continue
                try:
                    self._reject_symlink_components(recycled,
                                                    include_target=True)
                    info = os.lstat(recycled)
                    if (stat.S_ISLNK(info.st_mode)
                            or not stat.S_ISREG(info.st_mode)
                            or info.st_nlink != 1
                            or not self._fingerprint_matches(
                                info, entry.get("recycled_fingerprint"))):
                        errors.append(
                            "registered recycle file identity changed; skipped")
                        continue
                    size = int(info.st_size)
                    os.unlink(recycled)
                    self._fsync_directory(os.path.dirname(recycled))
                    removed += 1
                    freed += size
                    purged_paths.append(recycled)
                    touched_dirs.append(os.path.dirname(recycled))
                except FileNotFoundError:
                    # Already gone; drop the stale registry entry.
                    purged_paths.append(recycled)
                except (OSError, RecycleError) as exc:
                    errors.append(str(exc))
        if purged_paths:
            errors.extend(self._unregister_recycled(purged_paths))
        for directory in sorted(set(touched_dirs), key=len, reverse=True):
            current = directory
            while (os.path.normcase(current)
                   != os.path.normcase(self.bin_root)
                   and self._inside_bin(current)):
                try:
                    os.rmdir(current)
                    self._fsync_directory(os.path.dirname(current))
                except OSError:
                    break
                current = os.path.dirname(current)
        return {"success": not errors, "items": removed, "bytes": freed,
                "errors": errors}
