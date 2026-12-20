"""Fail-closed filesystem guards used by RaccoonLinkClean destructive workflows."""

import os
import stat
import uuid


class SafetyError(RuntimeError):
    """A destructive operation could not be proven safe."""


def normalize_path(path):
    if not path:
        return ""
    return os.path.normcase(os.path.realpath(os.path.abspath(os.path.expanduser(str(path)))))


def _absolute_path(path):
    if not path:
        return ""
    return os.path.normcase(os.path.abspath(os.path.expanduser(str(path))))


def is_within(path, root, include_root=True):
    """Return whether path is inside root using path components, not prefixes.

    Both sides go through the same realpath normalization (review
    2026-11-30 S-1): mixing a lexical target with a resolved root
    let a symlink inside the root pointing outside pass as "within",
    and rejected legitimate paths when the root itself was passed
    through an alias.
    """
    if not path or not root:
        return False
    target = normalize_path(path)
    base = normalize_path(root)
    try:
        common = os.path.commonpath((target, base))
    except (OSError, ValueError):
        return False
    if common != base:
        return False
    return include_root or target != base


def _reject_symlink_components(path, root):
    target = _absolute_path(path)
    base = _absolute_path(root)
    if not is_within(target, base, include_root=False):
        raise SafetyError("目标文件不在允许的目录范围内")
    if normalize_path(target) != target or normalize_path(base) != base:
        raise SafetyError("路径包含符号链接或路径别名，拒绝破坏性操作")
    relative = os.path.relpath(target, base)
    current = base
    for part in relative.split(os.sep):
        if not part or part == os.curdir:
            continue
        current = os.path.join(current, part)
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise SafetyError("无法验证目标路径") from exc
        if stat.S_ISLNK(mode):
            raise SafetyError("路径包含符号链接，拒绝破坏性操作")
    return target


def validate_path(path, root, include_root=False):
    """Reject aliases and symlink components before linking, writing or deleting."""
    target = _absolute_path(path)
    base = _absolute_path(root)
    if include_root and target == base:
        if normalize_path(base) != base or not os.path.isdir(base):
            raise SafetyError("根目录包含路径别名或无法读取")
        return target
    return _reject_symlink_components(target, base)


def verify_written_file(path, root, identity=None):
    """Re-verify a file immediately after creating it (review
    2026-11-30 S-2).

    Path validation happens before the write, but between check and
    use a component can be swapped (TOCTOU). This post-check proves
    the created file is a regular file at its real location inside
    the root — and, when ``identity`` is given, that it is the exact
    inode the caller intended (e.g. the hard link's source). Raises
    SafetyError so the caller's rollback path runs.
    """
    target = _absolute_path(path)
    try:
        mode = os.lstat(target)
    except OSError as exc:
        raise SafetyError("写入后复核失败：文件不存在") from exc
    if not stat.S_ISREG(mode.st_mode):
        raise SafetyError("写入后复核失败：目标不是普通文件")
    if not is_within(target, root, include_root=False):
        raise SafetyError("写入后复核失败：目标不在允许目录内")
    if identity is not None and (mode.st_dev, mode.st_ino) != tuple(identity):
        raise SafetyError("写入后复核失败：文件身份不符")
    return target


def validate_directory_pair(source, destination):
    """Validate two configured hard-link roots and return their normalized paths."""
    if not source or not destination or not os.path.isabs(os.path.expanduser(str(source))) or not os.path.isabs(os.path.expanduser(str(destination))):
        raise SafetyError("目录必须配置为非空绝对路径")
    src = normalize_path(source)
    dst = normalize_path(destination)
    if src != _absolute_path(source) or dst != _absolute_path(destination):
        raise SafetyError("配置根目录不能包含符号链接或路径别名")
    # Review S-13: never accept the filesystem root itself as a
    # configured library/download root.
    fs_root = os.path.abspath(os.sep)
    if src == fs_root or dst == fs_root:
        raise SafetyError("根目录不能是文件系统根目录")
    if src == dst or is_within(src, dst, include_root=False) or is_within(dst, src, include_root=False):
        raise SafetyError("来源目录与目标目录不能相同或互相嵌套")
    if not os.path.isdir(src) or not os.path.isdir(dst):
        raise SafetyError("来源目录和目标目录都必须已存在")
    try:
        if os.stat(src).st_dev != os.stat(dst).st_dev:
            raise SafetyError("来源目录与目标目录必须位于同一文件系统，才能使用硬链接")
    except OSError as exc:
        raise SafetyError("无法读取来源或目标目录") from exc
    return src, dst


def parse_identity_key(key):
    if not isinstance(key, str) or key.count(":") != 1:
        raise SafetyError("缺少有效的文件身份记录")
    dev, ino = key.split(":", 1)
    # isascii first (review S-3): "²".isdigit() is True but int("²")
    # raises ValueError, which would escape this function's
    # SafetyError-only failure contract.
    if not (dev.isascii() and dev.isdigit()) or not (ino.isascii() and ino.isdigit()):
        raise SafetyError("文件身份记录格式无效")
    return int(dev), int(ino)


def identity_key(path):
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise SafetyError("无法读取文件身份") from exc
    if not stat.S_ISREG(st.st_mode):
        raise SafetyError("只允许处理普通文件，不允许符号链接或特殊文件")
    return f"{st.st_dev}:{st.st_ino}"


def _restore_quarantine(quarantine, original):
    """Restore without overwriting a path concurrently created by another actor."""
    try:
        if os.path.lexists(original):
            return False
        os.link(quarantine, original)
        os.unlink(quarantine)
        return True
    except OSError:
        return False


def _check_fingerprint(st, expected_size, expected_mtime):
    """Reject when the file no longer matches its registered
    size/mtime fingerprint: the inode identity alone cannot tell a
    reused inode (original deleted, new file landed on the same
    inode) from the recorded file, but size+mtime practically can.
    Either expectation may be None (legacy records), which skips
    that half of the check."""
    if expected_size is not None and st.st_size != expected_size:
        raise SafetyError("目标文件大小与登记指纹不一致，疑似已被新文件复用")
    if expected_mtime is not None and int(st.st_mtime) != int(expected_mtime):
        raise SafetyError("目标文件修改时间与登记指纹不一致，疑似已被新文件复用")


def verify_delete_target(twin, expected_key, twin_root, source, source_root,
                         fp_size=None, fp_mtime=None, check_counterpart=True):
    """Shared delete-gate core for the video / music / adult flows
    (UNIFY-DESIGN §G): the checks that are identical across the
    three kinds, in the same order the gates always ran them —
    path scope, counterpart still absent (resurrection check),
    identity (dev:ino), per-item fingerprint, single regular file.
    Returns ``(True, "")`` or ``(False, code)`` where ``code`` is
    one of: ``target_out_of_scope``, ``counterpart_restored``,
    ``target_missing``, ``identity_unverifiable``,
    ``identity_mismatch``, ``fingerprint_mismatch``,
    ``not_regular_file``, ``not_single_link``. Callers map codes
    to their own kind-specific reason strings (the reason wording
    differs per kind and is asserted by tests); the codes are the
    shared contract.

    Fingerprint is per-item (``_check_fingerprint``): an item that
    is present is compared, an absent (None) one is skipped, and
    ``0`` is a legal value. The old video "both present or skip
    both" reading is retired here.

    ``check_counterpart`` is False only for the video generation
    case: the counterpart path is occupied by a new-generation
    file, so "counterpart exists" is the expected state and only
    its identity (checked by the caller before invoking this) can
    tell a real resurrection apart. That fork stays in the video
    gate; it is not a property of this helper."""
    if not twin or not source:
        return False, "target_out_of_scope"
    if not is_within(twin, twin_root, include_root=False) \
            or not is_within(source, source_root, include_root=False):
        return False, "target_out_of_scope"
    if check_counterpart and os.path.lexists(source):
        return False, "counterpart_restored"
    try:
        expected = parse_identity_key(expected_key)
        validate_path(twin, twin_root, include_root=False)
        validate_path(source, source_root, include_root=False)
        st = os.lstat(twin)
    except FileNotFoundError:
        return False, "target_missing"
    except (OSError, TypeError, ValueError, SafetyError):
        return False, "identity_unverifiable"
    if (st.st_dev, st.st_ino) != expected:
        return False, "identity_mismatch"
    try:
        _check_fingerprint(st, fp_size, fp_mtime)
    except SafetyError:
        return False, "fingerprint_mismatch"
    if not stat.S_ISREG(st.st_mode):
        return False, "not_regular_file"
    if st.st_nlink != 1:
        return False, "not_single_link"
    return True, ""


def safe_remove_file(path, expected_key, allowed_roots, source_path=None, protected_roots=None,
                     expected_size=None, expected_mtime=None):
    """Remove only the recorded regular file after atomically quarantining it."""
    target = _absolute_path(path)
    roots = [_absolute_path(root) for root in (allowed_roots or []) if root]
    valid_roots = [root for root in roots if is_within(target, root, include_root=False)]
    if not target or not valid_roots:
        raise SafetyError("目标文件不在允许的目录范围内")
    expected = parse_identity_key(expected_key)
    # Deepest root by path components, not string length (review
    # S-13: multibyte or long alias components made length order
    # disagree with depth order).
    root = max(valid_roots, key=lambda r: len(os.path.normpath(r).split(os.sep)))
    target = _reject_symlink_components(target, root)
    if any(is_within(target, protected) for protected in (protected_roots or []) if protected):
        raise SafetyError("目标位于受保护的基础库，禁止删除")
    if source_path and os.path.lexists(source_path):
        raise SafetyError("配对的另一侧已恢复或仍然存在")
    try:
        st = os.lstat(target)
    except OSError as exc:
        raise SafetyError("目标文件不存在或无法读取") from exc
    if not stat.S_ISREG(st.st_mode):
        raise SafetyError("目标不再是普通文件")
    if (st.st_dev, st.st_ino) != expected:
        raise SafetyError("目标文件身份与登记不一致")
    _check_fingerprint(st, expected_size, expected_mtime)
    if st.st_nlink != 1:
        raise SafetyError("目标文件仍有其他硬链接")

    quarantine = os.path.join(os.path.dirname(target), f".raccoonlinkclean-delete-{uuid.uuid4().hex}")
    try:
        os.rename(target, quarantine)
    except OSError as exc:
        raise SafetyError("无法将目标移入安全隔离路径") from exc

    try:
        moved = os.lstat(quarantine)
        if not stat.S_ISREG(moved.st_mode) or (moved.st_dev, moved.st_ino) != expected:
            raise SafetyError("隔离后的文件身份与登记不一致，拒绝删除")
        _check_fingerprint(moved, expected_size, expected_mtime)
        if moved.st_nlink != 1:
            raise SafetyError("隔离后的文件仍有其他硬链接")
        if source_path and os.path.lexists(source_path):
            raise SafetyError("删除期间配对的另一侧已恢复")
        # Re-resolve the (now vacated) target path: since is_within
        # realpaths both sides, this catches a path component swapped
        # for a symlink into a protected root during the quarantine
        # window (it is not a repeat of the first check).
        if any(is_within(target, protected) for protected in (protected_roots or []) if protected):
            raise SafetyError("删除期间目标属于受保护的基础库")
        size = moved.st_size
        os.unlink(quarantine)
        return size
    except Exception as exc:
        if not _restore_quarantine(quarantine, target):
            raise SafetyError(
                f"安全核验失败，文件保留在隔离路径 {quarantine}，需人工恢复") from exc
        if isinstance(exc, SafetyError):
            raise
        raise SafetyError("安全核验失败，已恢复目标文件") from exc


def cleanup_empty_dirs(file_path, allowed_roots):
    """Remove empty parent directories only, never crossing configured roots.

    Returns how many directories were actually removed (review S-5:
    callers previously could not distinguish "cleaned" from
    "silently did nothing").
    """
    removed = 0
    current = os.path.dirname(os.path.abspath(file_path))
    roots = [normalize_path(root) for root in (allowed_roots or []) if root]
    while current and any(is_within(current, root, include_root=False) for root in roots):
        if os.path.islink(current):
            break
        try:
            os.rmdir(current)
        except OSError:
            break
        removed += 1
        current = os.path.dirname(current)
    return removed
