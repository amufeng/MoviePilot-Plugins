# -*- coding: utf-8 -*-
"""Adult library organizing: intake by code with the
scrape-conclusion gate, hardlink placement (videos
linked LAST, after NFO and covers are on disk) and
delete linkage. Scraping lives in
adult_scrape_mixin, the cover pipeline in
adult_cover_mixin (split v0.9.75 — pure code motion).
"""
import hashlib
import json
import os
import stat
import time
import uuid
from .adult import (ADULT_CATEGORY_FOLDER_NAMES,
                    ADULT_CATEGORY_FOLDERS, adult_category_folder,
                    adult_classify_category,
                    adult_code_of, adult_codes_of, adult_folder_name,
                    classify_part_name, creator_pack_videos,
                    episode_assignments,
                    episode_stem_name, parse_cd_stem,
                    parse_episode_stem, residue_search_token,
                    unknown_meta_from_name, western_fallback_meta,
                    western_identity_name)
from .common import (FALLBACK_RETRY_SECONDS, SCRAPE_CONFLICT, SCRAPE_HIT,
                     SCRAPE_MISS, SCRAPE_RETRY, _pass_serialized,
                     _serialized_state, _state_guard, logger)
from .javdb import JavDBError, JavDBProtocolError, JavDBRateLimitError
from .metadata import CoverFetchError
from .safety import (SafetyError, cleanup_empty_dirs, is_within, parse_identity_key,
                     safe_remove_file, validate_path, verify_written_file)


# --- Delivered-set reconciliation (RT39) -------------------
# feng 2026-12-05: 「需要在流程上杜绝此类事情发生」——
# RT36 conversion exposed the gap: the identity rename carried
# EVERY stem-bound sidecar of the old delivery into the new
# naming, and no step ever compared the folder against what
# the new delivery actually ships, so the superseded per-part
# posters of the movie-form era survived inside the TV-form
# folder as duplicates. The reconcile below is part of the
# landing sequence itself: every apply path ends with it, and
# the organize pass re-verifies concluded works as a backstop,
# so a folder's contents converge to the work's delivered set
# by construction, not by cleanup rounds.

_DELIVERED_SIDECAR_SUFFIXES = ("-poster.jpg", "-fanart.jpg",
                               ".nfo", ".jpg")
_DELIVERED_FOLDER_FILES = ("movie.nfo", "tvshow.nfo", "poster.jpg",
                           "folder.jpg", "backdrop.jpg", "fanart.jpg",
                           "background.jpg")


class AdultMixin:
    @staticmethod
    def _adult_code_of(text):
        return adult_code_of(text)

    def _adult_identity_codes(self, name, files):
        codes = set(adult_codes_of(name))
        for path in files:
            if os.path.splitext(path)[1].lower() \
                    in self._ADULT_VIDEO_EXTS:
                codes.update(adult_codes_of(os.path.basename(path)))
        return tuple(sorted(codes))

    def _adult_creator_pack(self, name, files):
        """Creator pack (feng 2026-12-22): a folder with no
        real code whose videos are all camera generic
        numbering (IMG-0007 / VIDEO-20 …) lands as a creator
        work — folder name is the identity, parts ship in TV
        form. A bare video file is never a pack."""
        if os.path.splitext(name)[1].lower() \
                in self._ADULT_VIDEO_EXTS:
            return False
        videos = [os.path.basename(p) for p in files
                  if os.path.splitext(p)[1].lower()
                  in self._ADULT_VIDEO_EXTS]
        return creator_pack_videos(name, videos)

    def _adult_set_code_conflict(self, name, codes):
        # 冲突产生/变化/解除都入统一事件账（2026-12-22 feng
        # 报告：状态行说看动态，动态里却没有——此前只写审计）。
        # 存量冲突无事件时补记一次，升级后下一轮巡检即在动态
        # 可见，不擅自解除冲突本身。
        with _state_guard(self):
            conflicts = self._state.setdefault(
                "adult_code_conflicts", {})
            if len(codes) > 1:
                normalized = list(codes)
                current = conflicts.get(name)
                unchanged = isinstance(current, dict) \
                    and current.get("codes") == normalized
                if not unchanged:
                    conflicts[name] = {"codes": normalized,
                                       "updated_at": int(time.time())}
                logged = any(
                    e.get("kind") == "conflict"
                    and name in str(e.get("detail") or "")
                    for e in self._state.get("event_log") or [])
                if not unchanged or not logged:
                    shown = "、".join(normalized[:3])
                    if len(normalized) > 3:
                        shown += f" 等 {len(normalized)} 个"
                    getattr(self, "_record_event", lambda *a: None)(
                        "conflict", "番号冲突",
                        f"《{name}》里认出多个番号（{shown}），"
                        "已暂停自动处理；核对文件名，同一作品只留"
                        "一个番号，不同作品拆到各自文件夹后自动继续")
                    return True
                return False
            cleared = conflicts.pop(name, None) is not None
            if cleared:
                getattr(self, "_record_event", lambda *a: None)(
                    "conflict", "番号冲突已解除",
                    f"《{name}》只剩一个番号，恢复自动处理")
            return cleared

    def _adult_has_code_conflict(self, name, files=None):
        # Identity is computed where the source files are
        # already scanned (organize scan, process entry,
        # bootstrap) and stored; scrape-side callers only
        # consult the stored verdict -- rescanning here would
        # walk the source entry a second time per pass
        # (finding 5 single-walk invariant).
        if files is None:
            with _state_guard(self):
                conflicts = self._state.get(
                    "adult_code_conflicts") or {}
                return name in conflicts
        codes = self._adult_identity_codes(name, files)
        changed = self._adult_set_code_conflict(name, codes)
        if changed:
            self._save_state()
        return len(codes) > 1

    def _adult_mark_waiting_config(self, name):
        """未配置积压落账（feng 2026-12-17）：有番号的日系条目
        因 JavDB 未配置而暂不入库时记一行，界面才数得出有多少
        部在等配置。只记首次等待时刻，重复巡检不刷新。"""
        with _state_guard(self):
            waiting = self._state.setdefault(
                "adult_waiting_config", {})
            if name not in waiting:
                waiting[name] = int(time.time())
                getattr(self, "_record_event", lambda *a: None)(
                    "review", "等 JavDB 配置",
                    f"《{name}》在等 JavDB 配置，配好后自动继续入库")
                return True
            return False

    def _adult_clear_waiting_config(self, name):
        with _state_guard(self):
            waiting = self._state.get("adult_waiting_config") or {}
            return waiting.pop(name, None) is not None

    # --- 飞牛目录权限标记巡逻自检（feng 2026-12-22「这个得做」）
    # 成人库根与品类目录的 system.trim_acl 应用授权条目反复
    # 丢失（12-20、12-22 凌晨各一次），丢失后整理建目录被拒、
    # 飞牛删片不清文件，且此前静默失败。实测插件进程可读可写
    # 该 xattr；条目目录层本就无标记（74 个条目实测全无且删片
    # 正常），校验深度只到根与品类层。品类目录标记与根逐字节
    # 一致是飞牛的正常形态，补齐即整表复制根标记（格式私有
    # 无公开解析，合并条目不可行）；写入前原标记 base64 备份
    # 进状态可追溯。根标记本身丢失时无源可复制，只告警不静默。
    _TRIM_ACL = "system.trim_acl"

    def _adult_trim_acl_guard(self):
        # 防 tick 重入：自愈迁移平移条目期间另一轮巡检不得
        # 同时动同一品类目录。
        if getattr(self, "_trim_acl_guard_running", False):
            return
        self._trim_acl_guard_running = True
        try:
            self._adult_trim_acl_guard_inner()
        finally:
            self._trim_acl_guard_running = False

    def _adult_trim_acl_guard_inner(self):
        root = getattr(self, "_adult_library_root", "") or ""
        if not root or not hasattr(os, "getxattr") \
                or not os.path.isdir(root):
            return
        try:
            root_acl = os.getxattr(root, self._TRIM_ACL)
        except OSError:
            root_acl = None
        if not root_acl:
            # 根标记丢失是唯一人工项：库根父目录插件无写权，
            # 无法像品类层那样换自有目录自愈，只能明确告警。
            self._adult_trim_acl_alert(
                "成人库根目录的权限标记丢失，整理和删片会失败，"
                "请在飞牛应用中心重新授权成人库目录")
            return
        self._adult_trim_acl_recover_leftovers(root, root_acl)
        fixed, failed = [], []
        for name in ADULT_CATEGORY_FOLDER_NAMES:
            path = os.path.join(root, name)
            if not os.path.isdir(path):
                continue
            try:
                current = os.getxattr(path, self._TRIM_ACL)
            except OSError:
                current = None
            if current == root_acl:
                continue
            self._adult_trim_acl_backup(name, current)
            try:
                os.setxattr(path, self._TRIM_ACL, root_acl)
                if os.getxattr(path, self._TRIM_ACL) != root_acl:
                    raise OSError("readback mismatch")
                fixed.append(name)
                continue
            except OSError as e:
                logger.info(
                    f"浣熊 {name} 标记无权直写（{e}），走自愈迁移")
            # 真自愈（feng 2026-12-22「插件跑起来自己解决」）：
            # 品类目录非插件属主时写标记被拒，换成插件自有
            # 目录——新建临时品类目录写好标记，条目逐个 rename
            # 平移（同文件系统硬链接不断、最终路径同名，账本
            # 与飞牛条目路径不变），空旧目录移除后改名就位。
            try:
                self._adult_trim_acl_self_heal(root, name, root_acl)
                fixed.append(name)
            except OSError as e:
                failed.append(name)
                logger.error(
                    f"浣熊 目录权限标记自愈失败 {name}: {e}")
        if fixed:
            with _state_guard(self):
                getattr(self, "_record_event", lambda *a: None)(
                    "review", "已修复目录权限标记",
                    f"{'、'.join(fixed)} 文件夹的权限标记丢失，"
                    "已自动补齐")
                if not failed:
                    self._state.pop("adult_trim_acl_alert", None)
            self._save_state()
            logger.info(
                f"浣熊 目录权限标记已补齐: {'、'.join(fixed)}")
        if failed:
            # 部分修复、部分失败时失败必须照常告警，不能被
            # 修复成功的动态盖住。自愈迁移也失败才走到这里，
            # 下一轮巡检会重试；人工补救按实测写：重新授权
            # 根目录不会传到已存在的品类文件夹（fnos-MoviePilot
            # issue #5），须把品类文件夹单独加入可访问目录。
            self._adult_trim_acl_alert(
                f"{'、'.join(failed)} 文件夹的权限标记丢失，"
                "自动修复未成功，整理和删片会失败，下一轮巡检"
                "会重试；也可请在飞牛应用中心把这些品类文件夹"
                "单独加入可访问目录，只重新授权成人库根目录"
                "不会传到已存在的品类文件夹")
        elif not fixed:
            with _state_guard(self):
                if self._state.pop("adult_trim_acl_alert", None):
                    self._save_state()

    def _adult_trim_acl_backup(self, name, current):
        import base64
        with _state_guard(self):
            backups = self._state.setdefault(
                "adult_trim_acl_backups", [])
            backups.append({
                "ts": int(time.time()), "folder": name,
                "acl_b64": base64.b64encode(current).decode()
                if current else None})
            del backups[:-20]

    def _adult_trim_acl_self_heal(self, root, name, root_acl):
        """换自有品类目录自愈：临时目录写标记→条目平移→
        空旧目录移除→改名就位。任一步失败回滚条目并抛错，
        原目录保持原样。迁移清单入状态备份可追溯。"""
        path = os.path.join(root, name)
        mode = os.stat(path).st_mode & 0o7777
        entries = sorted(os.listdir(path))
        with _state_guard(self):
            backups = self._state.setdefault(
                "adult_trim_acl_backups", [])
            backups.append({
                "ts": int(time.time()), "folder": name,
                "self_heal_entries": entries})
            del backups[:-20]
        tmp = os.path.join(
            root, f".{name}.selfheal-{os.getpid()}-{int(time.time())}")
        os.mkdir(tmp)
        moved = []
        try:
            os.chmod(tmp, mode)
            os.setxattr(tmp, self._TRIM_ACL, root_acl)
            if os.getxattr(tmp, self._TRIM_ACL) != root_acl:
                raise OSError("readback mismatch")
            for entry in entries:
                os.rename(os.path.join(path, entry),
                          os.path.join(tmp, entry))
                moved.append(entry)
            os.rmdir(path)
        except OSError:
            for entry in reversed(moved):
                try:
                    os.rename(os.path.join(tmp, entry),
                              os.path.join(path, entry))
                except OSError:
                    pass
            try:
                os.rmdir(tmp)
            except OSError:
                pass
            raise
        try:
            os.rename(tmp, path)
        except OSError:
            # 旧目录已移除、条目在临时目录：重试一次，仍失败
            # 抛错告警，下一轮巡检的残留恢复会改名就位。
            os.rename(tmp, path)
        if os.getxattr(path, self._TRIM_ACL) != root_acl:
            raise OSError("readback mismatch after self-heal")
        logger.info(
            f"浣熊 {name} 权限标记自愈完成，平移 {len(moved)} 项")

    def _adult_trim_acl_recover_leftovers(self, root, root_acl):
        """上轮自愈中断残留的临时品类目录：品类名缺失时
        改名就位；品类名已存在且残留为空则清理。"""
        try:
            names = os.listdir(root)
        except OSError:
            return
        for entry in names:
            if ".selfheal-" not in entry or not entry.startswith("."):
                continue
            category = entry[1:].split(".selfheal-")[0]
            if category not in ADULT_CATEGORY_FOLDER_NAMES:
                continue
            tmp = os.path.join(root, entry)
            path = os.path.join(root, category)
            if not os.path.isdir(tmp):
                continue
            try:
                if not os.path.isdir(path):
                    os.rename(tmp, path)
                    logger.info(
                        f"浣熊 自愈残留 {entry} 已改名就位")
                elif not os.listdir(tmp):
                    os.rmdir(tmp)
            except OSError as e:
                logger.error(f"浣熊 自愈残留恢复失败 {entry}: {e}")

    def _adult_trim_acl_alert(self, text):
        with _state_guard(self):
            if self._state.get("adult_trim_acl_alert") == text:
                return
            self._state["adult_trim_acl_alert"] = text
            getattr(self, "_record_event", lambda *a: None)(
                "review", "目录权限标记丢失", text)
        self._save_state()
        logger.error(f"浣熊 {text}")

    def _adult_classify_folder(self, name, code, source=None):
        """The category folder for one entry under this
        configuration's prefix supplements. The category table
        in adult.py is the single definition; this wrapper only
        feeds it the settings."""
        return adult_category_folder(
            name, code,
            extra_domestic=getattr(
                self, "_adult_extra_domestic_prefixes", ()),
            extra_amateur=getattr(
                self, "_adult_extra_amateur_prefixes", ()),
            source=source)

    def _adult_classify_on(self):
        return getattr(self, "_classify_mode", "off") == "category"

    def _adult_classify_key(self, name, code, source=None):
        """The classify-by-category key under this
        configuration's prefix supplements, from the same
        table row the folder name derives from."""
        return adult_classify_category(
            name, code,
            extra_domestic=getattr(
                self, "_adult_extra_domestic_prefixes", ()),
            extra_amateur=getattr(
                self, "_adult_extra_amateur_prefixes", ()),
            source=source)

    def _adult_unknown_eligible(self, name, code):
        """Whether one entry may land in the 未知 folder on a
        filename fallback (feng 2026-12-18): only with
        classify-by-category on (the 未知 folder exists only
        inside the category layer), only code-less, and only
        when no category row claims it — western and creator
        entries keep their own routes and holds, coded entries
        keep the coded gate."""
        return self._adult_classify_on() and not code \
            and self._adult_classify_key(name, None) == "other"

    def _adult_keyword_domestic_eligible(self, name, code):
        """Whether one entry may land in the 国产 folder on a
        filename fallback: code-less, claimed domestic only by
        a maker keyword in its name （糖心Vlog and kin — no code
        system, so Javrate has nothing to look up). Same
        classify-switch binding as the unknown fallback: the
        keyword layer exists only inside the category layer,
        and classify off keeps these entries out exactly as
        before. A code-less domestic classify key can only be
        the keyword claim — every coded tier needs a code."""
        return self._adult_classify_on() and not code \
            and self._adult_classify_key(name, None) == "domestic"

    def _adult_expected_lib_dir(self, name, code, identity=None,
                                source=None):
        """Where one entry's library folder belongs under the
        current classify setting: flat at the library root, or
        one category folder down when classify-by-category is
        on. Every planned library path resolves through here —
        the organizer's landing plan, the scrape applies'
        expected folder, the identity rename's target — so the
        two layouts can never drift apart per call site."""
        lib_root = self._adult_library_root
        folder = adult_folder_name(name, code, identity)
        if getattr(self, "_classify_mode", "off") == "category":
            return os.path.join(
                lib_root,
                self._adult_classify_folder(name, code, source),
                folder)
        return os.path.join(lib_root, folder)

    def _adult_repoint_ledger_paths(self, repoint):
        """Rewrite every ledger path a folder move invalidates,
        through ``repoint``: every pairing's library path, any
        pending-delete / approval item quoting one, and every
        done record's delivered / unknown_seen sets.

        Scoped by PATH, never by entry name (2026-12-18,
        SSIS-816): two done records can share one library
        folder under different names, and a name-scoped
        repoint left the other record — and its pairings —
        quoting the vanished flat path, which deletion
        detection then read as a library-side deletion and
        queued for sync-delete. ``repoint`` itself only
        rewrites paths inside the moved folder (or the exact
        files a rename moved), so sweeping the whole ledger
        touches nothing else. Shared by the identity rename
        and the classify migration so a folder move can never
        leave one store pointing at the vanished path."""
        for pair in (self._state.get("adult_links", {})
                     or {}).values():
            if isinstance(pair, dict) \
                    and isinstance(pair.get("lib"), str) \
                    and pair["lib"]:
                pair["lib"] = repoint(pair["lib"])
        for store_key in ("adult_pending", "pending_approval"):
            for item in self._state.get(store_key, []) or []:
                if not isinstance(item, dict):
                    continue
                if store_key == "pending_approval" \
                        and item.get("kind") != "adult":
                    continue
                for field in ("lib", "twin"):
                    if isinstance(item.get(field), str) \
                            and item[field]:
                        item[field] = repoint(item[field])
        for done_entry in (self._state.get("adult_done", {})
                           or {}).values():
            if not isinstance(done_entry, dict):
                continue
            for field in ("delivered", "unknown_seen"):
                paths = done_entry.get(field)
                if isinstance(paths, list) and paths:
                    done_entry[field] = [
                        repoint(path) if isinstance(path, str)
                        else path for path in paths]

    def _adult_prune_empty_category_dir(self, directory):
        """Remove a category folder a move just emptied. Only an
        empty directory whose name is a category folder and
        whose parent is the library root is touched; anything
        holding files stays."""
        lib_root = self._adult_library_root
        if not directory or not lib_root:
            return
        parent = os.path.dirname(os.path.normpath(directory))
        if parent != os.path.normpath(lib_root):
            return
        if os.path.basename(os.path.normpath(directory)) \
                not in ADULT_CATEGORY_FOLDERS:
            return
        if os.path.islink(directory):
            return
        try:
            os.rmdir(directory)
        except OSError:
            pass

    @_serialized_state
    def _adult_bootstrap(self):
        if not self._validated_pair("成人", self._adult_download_root, self._adult_library_root):
            return
        try:
            lib_root = self._adult_library_root
            dl_root = self._adult_download_root
            lib_by_inode = {}
            if lib_root and os.path.isdir(lib_root):
                for dp, _dn, fn in os.walk(lib_root):
                    for f in fn:
                        p = os.path.join(dp, f)
                        try:
                            st = os.stat(p)
                        except OSError:
                            continue
                        lib_by_inode[f"{st.st_dev}:{st.st_ino}"] = p
            links = self._state.setdefault("adult_links", {})
            changed = False
            identity_files = {}
            if dl_root and os.path.isdir(dl_root):
                for dp, _dn, fn in os.walk(dl_root):
                    relative = os.path.relpath(dp, dl_root)
                    top_name = None if relative == "." else relative.split(os.sep, 1)[0]
                    for f in fn:
                        p = os.path.join(dp, f)
                        if os.path.splitext(f)[1].lower() \
                                in self._ADULT_VIDEO_EXTS:
                            entry_name = top_name or f
                            identity_files.setdefault(entry_name, []).append(f)
                        try:
                            st = os.stat(p)
                        except OSError:
                            continue
                        key = f"{st.st_dev}:{st.st_ino}"
                        if key in lib_by_inode and key not in links:
                            rel = os.path.relpath(p, dl_root)
                            links[key] = {"lib": lib_by_inode[key], "dl": p,
                                          "title": rel.split(os.sep)[0]}
                            changed = True
                for entry_name in os.listdir(dl_root):
                    entry_path = os.path.join(dl_root, entry_name)
                    if not (os.path.isdir(entry_path)
                            or os.path.splitext(entry_name)[1].lower()
                            in self._ADULT_VIDEO_EXTS):
                        continue
                    codes = self._adult_identity_codes(
                        entry_name, identity_files.get(entry_name, ()))
                    if self._adult_set_code_conflict(entry_name, codes):
                        changed = True
            for key in list(links.keys()):
                lk = links[key]
                if not os.path.exists(lk.get("lib", "")) and not os.path.exists(lk.get("dl", "")):
                    links.pop(key, None)
                    changed = True
            if changed:
                self._save_state()
            self._adult_ready = True
            logger.info(f"浣熊 成人模块就绪：已整理 {len(self._state.get('adult_done', {}))} 部")
        except Exception as e:
            logger.error(f"浣熊 成人模块启动失败: {e}", exc_info=True)

    def _adult_source_scan(self, name):
        """一次遍历源条目，同时产出清单指纹与文件列表（发现 5）。

        此前同一轮整理对同一源目录走三遍：扫描段算一遍指纹、
        process 里再算一遍、紧接着为收集 files 再 walk 一遍；三遍
        之间文件若变动，指纹与 files 还可能来自不同瞬间。现在一
        遍遍历同时产出两者，扫描段的结果随参数传给 process 复用。
        指纹的行内容、排序与 sha256 口径逐字不变；严格校验（非
        普通文件/符号链接即抛）仍在这遍遍历里先行执行。返回
        (manifest, files)：目录条目的 files 是 walk 顺序的路径
        列表，单文件条目是 [entry]，空目录是 ("", [])。
        """
        root = os.path.abspath(os.path.expanduser(self._adult_download_root))
        entry = os.path.join(root, name)
        validate_path(entry, root, include_root=False)
        st = os.lstat(entry)
        if os.path.islink(entry):
            raise SafetyError("成人下载条目不能是符号链接")
        collected = []
        if os.path.isdir(entry):
            rows = []
            for directory, dirs, filenames in os.walk(entry, followlinks=False):
                validate_path(directory, root, include_root=False)
                dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(directory, d))]
                for filename in filenames:
                    if filename.endswith((".!qB", ".parts")):
                        continue
                    path = os.path.join(directory, filename)
                    validate_path(path, root, include_root=False)
                    current = os.lstat(path)
                    if not os.path.isfile(path) or os.path.islink(path):
                        raise SafetyError("成人源包含非普通文件")
                    rows.append((os.path.relpath(path, entry).replace(os.sep, "/"),
                                 current.st_dev, current.st_ino, current.st_size,
                                 getattr(current, "st_mtime_ns", int(current.st_mtime * 1e9))))
                    collected.append(path)
        elif os.path.isfile(entry):
            rows = [(name, st.st_dev, st.st_ino, st.st_size,
                     getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)))]
            collected = [entry]
        else:
            raise SafetyError("成人源不是普通文件或目录")
        if not rows:
            return "", collected
        payload = json.dumps(sorted(rows), ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest(), collected

    def _adult_source_manifest(self, name):
        """清单指纹（兼容口）：只取 _adult_source_scan 的指纹部分。"""
        return self._adult_source_scan(name)[0]

    def _adult_dest_plan(self, name, code, files, is_dir, src_entry,
                         identity=None, tv_form=False, source=None):
        """The landing plan for one entry: (dest_dir, dest_rels).

        dest_rels maps each source file to its library-side
        relative name. Extracted from _adult_process_entry so
        the residue gate can recompute the plan when it adopts
        a code for an entry that entered planning code-less
        (RT16). ``identity`` is the code-less counterpart: a
        western conclusion's scraped title, which names the
        folder and the video stems exactly as a code names a
        coded entry's (RT22). Raises SafetyError for an unsafe
        destination; the caller formats the failure.
        """
        lib_root = self._adult_library_root
        dest_dir = self._adult_expected_lib_dir(
            name, code, identity, source)
        validate_path(dest_dir, lib_root, include_root=False)
        # 库侧文件名按主流刮削方案归一：带番号条目的视频改纯番号名
        # （单文件用番号本身，多文件按原名排序编号 -CD1、-CD2；
        # tv_form 时改按集号命名，见下面的剧集形分支），字幕
        # 附属文件跟随对应视频改名；下载侧是做种文件，名字不动
        # （硬链接两边名字本来就独立，台账按 inode 记账不受影响）。
        # 无番号条目没有可依的番号，保持原名——欧美条目例外：刮削
        # 结论的标题就是它的身份（identity），与番号同口径归一。
        def _rel_of(source):
            return os.path.relpath(source, src_entry) if is_dir else os.path.basename(source)

        base = code or identity
        dest_rels = {}
        if base:
            videos = [p for p in sorted(files)
                      if os.path.splitext(p)[1].lower() in self._ADULT_VIDEO_EXTS]
            new_stems = {}
            if len(videos) == 1:
                new_stems[videos[0]] = base
            elif tv_form:
                # 剧集形（RT36）：结论已定的多分片作品按集号
                # 命名——本篇 S01E01..、特典 S00E01..，分类看
                # 下载侧原名（卖家自己的分法）。文件夹名仍是
                # 身份本身，一个作品一个文件夹。
                part_names = [
                    os.path.splitext(os.path.basename(video))[0]
                    for video in videos]
                for video, (season, episode) in zip(
                        videos, episode_assignments(part_names)):
                    new_stems[video] = episode_stem_name(
                        base, season, episode)
            else:
                for index, video in enumerate(videos, 1):
                    new_stems[video] = f"{base}-CD{index}"
            match_order = sorted(
                ((p, os.path.splitext(os.path.basename(p))[0]) for p in videos),
                key=lambda kv: -len(kv[1]))
            for source in files:
                rel = _rel_of(source)
                folder = os.path.dirname(rel)
                ext = os.path.splitext(source)[1]
                if source in new_stems:
                    new_name = new_stems[source] + ext
                else:
                    stem = os.path.splitext(os.path.basename(source))[0]
                    new_name = None
                    # 跟随改名只给字幕（审查 P0-2）：种子自带的
                    # poster.jpg / cover.jpg / movie.nfo 等附属文件若也
                    # 按视频 stem 改名，会被改成 <番号>.jpg / <番号>.nfo，
                    # 与刮削预置的背景图和随后落盘的同名 NFO 撞名，整条
                    # 整理回滚。非字幕附属一律保持原名。
                    if ext.lower() in self._ADULT_SUBTITLE_EXTS:
                        for video, video_stem in match_order:
                            if stem == video_stem or (
                                stem.startswith(video_stem)
                                and stem[len(video_stem):len(video_stem) + 1] in (".", "_", "-", " ")
                            ):
                                new_name = new_stems[video] + stem[len(video_stem):] + ext
                                break
                        if new_name is None and len(videos) == 1:
                            tail = stem[stem.index("."):] if "." in stem else ""
                            new_name = base + tail + ext
                    if new_name is None:
                        new_name = os.path.basename(source)
                if tv_form and (source in new_stems
                                or new_name != os.path.basename(source)):
                    # TV form is flat by design (RT36): episodes
                    # and their renamed subtitles land in the
                    # entry folder root even when the download
                    # pack nests them in a subfolder (creator
                    # pack 生活/…, 2026-12-22) — a nested episode
                    # is not part of the series shape 飞牛 reads.
                    folder = ""
                dest_rels[source] = os.path.join(folder, new_name) if folder else new_name
            taken = set()
            for source in sorted(files):
                if dest_rels[source] in taken:
                    dest_rels[source] = _rel_of(source)
                taken.add(dest_rels[source])
        else:
            dest_rels = {source: _rel_of(source) for source in files}
        return dest_dir, dest_rels

    def _adult_gate_lookup(self, lookup):
        """Run one JavDB lookup under the organize gate's account
        discipline （审查 P1-1): the global rate-limit pause, the
        serving account's title slot, per-account success/failure
        accounting and rotation — the same doors the scrape pass
        keeps, so the organize path (a manual run-once above all)
        can never burst an account into a ban. Returns the shared
        hit, miss, retry, or conflict outcome; a transient failure
        is never collapsed into a definite miss."""
        if time.time() < float(
                self._state.get("adult_scrape_global_retry_at", 0) or 0):
            return SCRAPE_RETRY, "JavDB 限流冷却中，暂不入库"
        served_by = self._adult_peek_user()
        if served_by is None:
            return SCRAPE_RETRY, "JavDB 通道都在冷却中，暂不入库"
        self._adult_current_user = served_by
        self._adult_wait_title_slot(served_by)
        try:
            found = lookup()
        except JavDBRateLimitError as exc:
            retry_after = max(float(exc.retry_after or 300), 60)
            with _state_guard(self):
                self._state["adult_scrape_global_retry_at"] = \
                    time.time() + retry_after
            self._notify(
                "浣熊 · JavDB 限流",
                f"JavDB 请求受限，将在约 {int(retry_after)} 秒后重试。")
            self._adult_rotate_account()
            return SCRAPE_RETRY, "JavDB 限流，暂不入库"
        except Exception as exc:
            if isinstance(exc, JavDBError):
                self._adult_note_scrape_failure(served_by)
            self._adult_rotate_account()
            return (SCRAPE_RETRY,
                    f"刮削暂不可用（{type(exc).__name__}），暂不入库")
        self._adult_note_scrape_success(served_by)
        # 本条的搜索已用完当前账号：轮巡到下一个账号，下一条
        # 入库从新账号开始（v0.9.86 多账号轮巡）。
        self._adult_rotate_account()
        return (SCRAPE_HIT, found) if found else (SCRAPE_MISS, None)

    def _adult_process_entry(self, name, prefetched=None,
                             prior_poster_source=None):
        """整理一个条目，返回 (状态, 清单指纹, 番号, 文件数, 刮削预取,
        延迟落盘计划)。计划随返回值显式传递（主-14），不再借实例
        属性在方法之间接力。prefetched 是整理扫描段同一轮一次遍历
        的结果 (清单指纹, 文件列表)（发现 5）：给了就直接复用、
        本方法内不再走源目录；没给（独立调用）才自己扫一遍。"""
        if not self._side_effects_allowed():
            return "blocked", "安全状态下不执行整理", None, 0, None, []
        dl_root = self._adult_download_root
        lib_root = self._adult_library_root
        if not self._validated_pair("成人", dl_root, lib_root):
            return "blocked", "成人目录未通过路径检查", None, 0, None, []
        src_entry = os.path.join(dl_root, name)
        try:
            validate_path(src_entry, dl_root, include_root=False)
            if prefetched is not None:
                manifest, files = prefetched
            else:
                manifest, files = self._adult_source_scan(name)
            if not manifest:
                return "failed", "里面没有文件", None, 0, None, []
            is_dir = os.path.isdir(src_entry)
        except (OSError, SafetyError) as exc:
            return "failed", f"成人源路径无法安全读取：{exc}", None, 0, None, []
        if not files:
            return "failed", "里面没有文件", None, 0, None, []
        codes = self._adult_identity_codes(name, files)
        if self._adult_set_code_conflict(name, codes):
            self._save_state()
        if len(codes) > 1:
            self._audit(
                "adult_code_conflict", name,
                "目录与视频文件番号冲突：" + ", ".join(codes)
                + "；阻断自动刮削和首次入库")
            return (SCRAPE_CONFLICT, "目录与视频文件番号冲突，暂不处理",
                    None, 0, None, [])
        code = self._adult_code_of(name)
        if not code and codes:
            code = codes[0]
        if self._adult_scrape_configured():
            # 配置已补齐、条目重新被处理：不再算等配置积压。
            self._adult_clear_waiting_config(name)

        try:
            dest_dir, dest_rels = self._adult_dest_plan(
                name, code, files, is_dir, src_entry)
        except SafetyError as exc:
            return "failed", f"成人目标目录不安全：{exc}", code, 0, None, []
        # 飞牛「优先本地图片」只认视频同目录下的 <视频文件名>-poster.jpg
        # （海报）与 <视频文件名>.jpg（背景图），且只在条目初次构建那一
        # 刻读一次：图片必须赶在视频硬链接落地之前就位，事后补放不会
        # 被追认。JavDB 封面是横向包装图（背面+书脊+正面），海报位是
        # 纵向的，所以 -poster.jpg 只裁右边的正面封面，.jpg 放整张横图
        # 作背景并兼作存档。emby 配置下另以硬链接补 folder.jpg /
        # poster.jpg / backdrop.jpg 供 Emby 读取（见 mediaprofile）。
        # 入库闸门（feng 2026-11-29 定，从流程上杜绝未处理刮削的资源
        # 进硬链接目录）：带番号条目先把刮削结论定下来才允许硬链接
        # ——刮到正式信息、或确认未收录（走兜底），都算处理完毕，
        # 结论随整理结果交给整理扫描在同一轮里落盘；刮削出错（网络、
        # 登录态失效等）属于未决，本轮不入库、记失败退避后重试。
        # 没有可用刮削路线时也属于未决：不创建视频硬链接，按失败退避重试。
        resolved = None
        western_identity = None
        unknown_identity = None
        if code and self._adult_category(name, code) == "domestic" \
                and self._adult_javrate_available():
            # 国产直查 Javrate（feng 2026-12-03 品类直查口径）：
            # 不查 JavDB（对国产近乎零收录，还白耗轮巡账号的
            # 风控额度）、不查 TPDB（已实证近乎零收录）。Javrate
            # 明确未收录才算结论已定（走兜底）；Javrate 出错属于
            # 未决，本轮不入库、下轮再来，与其他源的闸门语义
            # 一致。Javrate 不可用（curl_cffi 依赖缺失）时不设
            # 闸，与刮削未配置时同理。
            try:
                jr_meta = self._adult_javrate(code)
            except Exception as exc:
                return ("deferred",
                        f"Javrate 暂不可用（{type(exc).__name__}），暂不入库",
                        code, 0, None, [])
            resolved = ("meta", jr_meta) if jr_meta else ("miss", None)
        elif code and self._adult_scrape_configured():
            # 入库闸门与刮削扫描同一套标题级纪律（审查 P1-1）：
            # 全局限流冷却、该账号 5 秒标题槽、连续失败熔断此前
            # 只活在刮削 pass 里，整理路径（尤其手动「立即整理
            # 一次」limit=999）直调刮削全部绕过，请求节奏只剩
            # 3 秒请求闸——正是账号被风控的形状。三道门在这里
            # 补齐，口径与 _adult_scrape_pass 逐项对齐；过不了门
            # 的条目按未决处理，本轮不入库、下轮再来。
            outcome, payload = self._adult_gate_lookup(
                lambda: self._adult_scrape_routed(name, code))
            if outcome == SCRAPE_RETRY:
                return "deferred", payload, code, 0, None, []
            resolved = ("meta" if outcome == SCRAPE_HIT else "miss",
                        payload)
        # 欧美条目没有番号，上面那道 JavDB 闸门与它无关：它的刮削
        # 结论在 ThePornDB 上定（JavDB 对欧美是确定的零覆盖）。
        # 备用源没配时不设闸（与 JavDB 未配置时同理）；备用源出
        # 错属于未决，本轮不入库、下轮再来；令牌被拒按未启用
        # 处理（_adult_tpdb_scene 内部已吞），不会把条目卡死。
        # 结论在本闸门里定全（TPDB → 原站层）：欧美条目的库内身
        # 份是刮到的标题（RT22），文件夹与视频 stem 都由它定，
        # 身份必须赶在落盘计划定型之前定下来——与创作者闸门同
        # 形，落盘步只消费结论。两源都未命中时结论是文件名兜
        # 底，其标题同样在此定下、随 ("miss", …) 载荷交给落盘
        # 步，落盘步按同一身份落盘（它内部重走原站层只是复核，
        # 结论标题若与计划身份不同，以计划身份落盘、待日后重
        # 刮再对齐，绝不让资源与视频分家）。
        if not code and resolved is None \
                and self._adult_creator_pack(name, files):
            # Creator pack gate (feng 2026-12-22): generic
            # numbering is not a catalogue code, so the pack
            # concludes here on the filename fallback as a
            # creator work — no source query, frame poster,
            # TV-form parts. Classify on lands it in the
            # creator folder, off at the library root (the
            # category layer is the only thing the switch
            # moves; unlike unknown, a creator pack has a
            # decided identity either way).
            pack_meta = unknown_meta_from_name(name)
            unknown_identity = western_identity_name(
                pack_meta.get("title")) or western_identity_name(
                    adult_folder_name(name, None)) \
                or adult_folder_name(name, None)
            resolved = ("unknown", {
                "meta": pack_meta,
                "identity": unknown_identity,
                "category": "creator"})
            (self._state.get("adult_organize_hold")
             or {}).pop(name, None)
            try:
                dest_dir, dest_rels = self._adult_dest_plan(
                    name, None, files, is_dir, src_entry,
                    identity=unknown_identity,
                    source="creator-pack")
            except SafetyError as exc:
                return ("failed",
                        f"成人目标目录不安全：{exc}",
                        code, 0, None, [])
        if not code and resolved is None \
                and self._adult_tpdb_enabled() \
                and self._adult_category(name, None) == "western":
            try:
                western_meta = self._adult_tpdb_scene(name)
            except Exception as exc:
                return ("deferred",
                        f"备用源暂不可用（{type(exc).__name__}），暂不入库",
                        code, 0, None, [])
            if western_meta is None:
                # 原站层在闸门里先问：时长从下载侧源文件探（库
                # 侧视频此刻还没落盘，_adult_frame_source 本就
                # 回退下载侧）。原站层失败照旧是安静的 None，
                # 不改变未决语义——落盘步会按同一链条复核。
                western_meta = self._adult_site_lookup(
                    name, self._adult_local_duration(name, []))
            if western_meta is not None:
                resolved = ("meta", western_meta)
                western_identity = western_identity_name(
                    western_meta.get("title"))
            else:
                western_identity = western_identity_name(
                    western_fallback_meta(name).get("title"))
                resolved = ("miss", {"identity": western_identity}
                            if western_identity else None)
            if western_identity:
                try:
                    dest_dir, dest_rels = self._adult_dest_plan(
                        name, None, files, is_dir, src_entry,
                        identity=western_identity)
                except SafetyError as exc:
                    return ("failed",
                            f"成人目标目录不安全：{exc}",
                            code, 0, None, [])
        if not code and resolved is None \
                and self._adult_creator_for(name) is not None \
                and self._adult_javrate_available():
            # 创作者路线闸门（RT16）：签名形条目此前没有闸门，
            # 视频裸链接先进库，刮削扫描随后才把封面与 NFO 写到
            # 已存在的视频旁边——飞牛早已按裸视频建条目且永不
            # 重读。与其他路线同一框架：结论在整理轮先定，落盘
            # 步备齐资源后才建链。镜像无结论是平台阶梯的等待
            # 态、不是终局：条目留在下载侧按 30 天节奏等
            # （adult_organize_hold），不裸奔进库；镜像出错属
            # 未决，按失败退避下轮再来。镜像通道不可用（指纹
            # 依赖缺失）时不设闸，与其他源不可用时同理。
            signature = self._adult_creator_for(name)
            outcome, payload = self._adult_myfans_detailed(
                signature,
                self._adult_creator_known_account(signature["creator"]))
            if outcome == "error":
                return ("deferred",
                        "创作者平台镜像暂不可用，暂不入库",
                        code, 0, None, [])
            if outcome == "miss":
                hold = self._state.setdefault(
                    "adult_organize_hold", {})
                hold[name] = time.time() + FALLBACK_RETRY_SECONDS
                return ("deferred",
                        "创作者平台暂无结论，按平台节奏等待，暂不入库",
                        code, 0, None, [])
            resolved = ("meta", payload)
        residue_stamp = None
        if not code and resolved is None \
                and self._adult_scrape_configured() \
                and self._adult_creator_for(name) is None \
                and self._adult_classify_key(name, None) \
                != "domestic":
            token = residue_search_token(name)
            if token:
                # 残差路线闸门（RT16）：无番号的日本向未知条目
                # 此前裸链接先进库，JavDB 命中要等刮削扫描，命
                # 中时资源只能写在已存在的视频旁边。与番号闸门
                # 同一套账号纪律、用原始 token 不变形查一次：
                # 命中即采纳 token 为番号、按番号重算落盘计划，
                # 结论随本轮落盘步备齐资源后才建链；明确未命中
                # 属无结论，保留 30 天复查戳并阻断首次入库。
                # 源出错属未决。创作者签名形不走这条（其日期
                # 串会被误读成 token），与刮削扫描的分发序一致。
                outcome, payload = self._adult_gate_lookup(
                    lambda: self._adult_scrape(token))
                if outcome == SCRAPE_RETRY:
                    return "deferred", payload, code, 0, None, []
                if outcome == SCRAPE_HIT:
                    code = token
                    try:
                        dest_dir, dest_rels = self._adult_dest_plan(
                            name, code, files, is_dir, src_entry)
                    except SafetyError as exc:
                        return ("failed",
                                f"成人目标目录不安全：{exc}",
                                code, 0, None, [])
                    resolved = ("meta", payload)
                    self._audit(
                        "adult_residue_hit", name,
                        f"残差 JavDB 精确命中，采纳番号 {token}")
                else:
                    residue_stamp = \
                        time.time() + FALLBACK_RETRY_SECONDS
                    self._audit(
                        "adult_residue_miss", name,
                        f"残差 JavDB 查询（{token}）明确未命中，"
                        + ("按未知类文件名兜底入库，30 天后复查"
                           if self._adult_unknown_eligible(
                               name, code)
                           else "暂不入库，30 天后复查"))
        if resolved is None and (
                self._adult_unknown_eligible(name, code)
                or self._adult_keyword_domestic_eligible(
                    name, code)):
            # 文件名兜底入库（feng 2026-12-18）：韩国、自拍
            # 流出、探花这类没有刮削源的未知条目，与糖心Vlog
            # 这类只有厂牌名、没有番号体系的国产条目，分类
            # 开启时不再留在下载侧——标题用文件名清洗结果作
            # 身份，海报抽帧，落盘步备齐资源后才建链，与欧美
            # 兜底同一框架，落点由品类判定决定（未知/国产
            # 文件夹）。残差明确未命中的条目同样走这里，复查
            # 戳随账本保留，30 天后刮削 pass 复查能否升级
            # 正式结论；旧 hold 戳清掉，不让存量条目被挡。
            # 分类关闭时本分支不存在，行为与此前完全一致。
            unknown_meta = unknown_meta_from_name(name)
            unknown_identity = western_identity_name(
                unknown_meta.get("title")) or western_identity_name(
                    adult_folder_name(name, None)) \
                or adult_folder_name(name, None)
            resolved = ("unknown", {
                "meta": unknown_meta,
                "identity": unknown_identity,
                "category": self._adult_classify_key(
                    name, None)})
            if residue_stamp is not None:
                done_entry = self._state.setdefault(
                    "adult_done", {}).setdefault(name, {})
                done_entry["residue_retry_at"] = residue_stamp
            (self._state.get("adult_organize_hold")
             or {}).pop(name, None)
            try:
                dest_dir, dest_rels = self._adult_dest_plan(
                    name, None, files, is_dir, src_entry,
                    identity=unknown_identity, source="filename")
            except SafetyError as exc:
                return ("failed",
                        f"成人目标目录不安全：{exc}",
                        code, 0, None, [])
        if resolved is None:
            if residue_stamp is not None:
                self._state.setdefault(
                    "adult_organize_hold", {})[name] = residue_stamp
                done_entry = self._state.get("adult_done", {}).get(name)
                if isinstance(done_entry, dict):
                    done_entry["residue_retry_at"] = residue_stamp
                self._save_state()
                return ("deferred",
                        "残差查询明确未命中，30 天后复查，暂不入库",
                        code, 0, None, [])
            if code and not self._adult_scrape_configured():
                # 有番号、非国产直查、JavDB 未配置：这部在等
                # 配置，落账供界面报积压数量；配好后自动继续。
                if self._adult_mark_waiting_config(name):
                    self._save_state()
                return ("deferred",
                        "JavDB 还没配置，配好后自动继续入库",
                        code, 0, None, [])
            return ("deferred", "没有可用刮削结论，暂不入库",
                    code, 0, None, [])
        # 剧集形落盘计划（RT36）：本轮有结论落盘（resolved 非
        # 空）且带身份、多分片的条目，落盘计划改按集号命名。
        # 结论的种类（正式 / AVE / 兜底）要到落盘步内部才分
        # 晓，而「一份同名 NFO 一部电影卡」的病对任何带插件
        # NFO 的多分片作品都成立（RT34），故触发点是「有结论
        # 落盘」而非某个源；没有结论时条目留在下载侧等待重试。
        # 文件夹名不随形状变——身份即文件夹名。
        tv_form = False
        if resolved is not None:
            plan_videos = [p for p in files
                           if os.path.splitext(p)[1].lower()
                           in self._ADULT_VIDEO_EXTS]
            plan_identity = western_identity or unknown_identity
            if (code or plan_identity) and len(plan_videos) > 1:
                try:
                    dest_dir, dest_rels = self._adult_dest_plan(
                        name, code, files, is_dir, src_entry,
                        identity=plan_identity, tv_form=True,
                        source=("creator-pack"
                                if resolved[0] == "unknown"
                                and isinstance(resolved[1], dict)
                                and resolved[1].get("category")
                                == "creator"
                                else "filename"
                                if resolved[0] == "unknown"
                                else resolved[1].get("source")
                                if isinstance(resolved[1], dict)
                                else None))
                    tv_form = True
                except SafetyError as exc:
                    return ("failed",
                            f"成人目标目录不安全：{exc}",
                            code, 0, None, [])
        # 保留产物名（审查 P0-2 第二道防线，RT16 统一完备化）：
        # 刮削结论已定时，落盘步拥有的文件名一律保留——每个视频
        # stem 的同名 NFO、海报（-poster.jpg）、背景图（.jpg）、
        # fanart（-fanart.jpg）与文件夹级 movie.nfo，emby
        # 配置另加 poster.jpg / backdrop.jpg / folder.jpg。种子
        # 自带的同名附属文件链到这些位置必然撞名——在链接循环
        # 里跳过它并记日志，绝不让一个附属文件把整条整理拖进
        # 回滚。旧顺序下附属文件先于落盘步链接、靠落盘步的替换
        # 与清理兜底；资源先行（RT16）后落盘步先写、计划后链，
        # 保留必须先于计划完备，完备集按落盘计划的 stem 推导，
        # 带番号与无番号结论同一口径。
        reserved_dests = set()
        if resolved is not None:
            for source in files:
                if os.path.splitext(source)[1].lower() \
                        not in self._ADULT_VIDEO_EXTS:
                    continue
                stem_path = os.path.splitext(
                    os.path.join(dest_dir, dest_rels[source]))[0]
                for suffix in (".nfo", "-poster.jpg", ".jpg",
                               "-fanart.jpg"):
                    reserved_dests.add(stem_path + suffix)
            reserved_dests.add(os.path.join(dest_dir, "movie.nfo"))
            if tv_form:
                # 剧集形的系列级产物同样先行保留：tvshow.nfo、
                # 文件夹名 stem 的海报对与文件夹级海报名——
                # 种子自带同名文件链到这些位置会与落盘步产物
                # 撞名，同一口径跳过。
                series_stem = os.path.join(
                    dest_dir, os.path.basename(dest_dir))
                for suffix in ("-poster.jpg", ".jpg", "-fanart.jpg"):
                    reserved_dests.add(series_stem + suffix)
                reserved_dests.add(
                    os.path.join(dest_dir, "tvshow.nfo"))
                for folder_art in ("poster.jpg", "folder.jpg",
                                   "backdrop.jpg"):
                    reserved_dests.add(
                        os.path.join(dest_dir, folder_art))
            from .mediaprofile import PROFILE_EMBY, PROFILE_UGREEN
            profile = getattr(self, "_media_profile", "feiniu")
            if profile == PROFILE_EMBY:
                for emby_name in ("poster.jpg", "backdrop.jpg",
                                  "folder.jpg"):
                    reserved_dests.add(os.path.join(dest_dir, emby_name))
            elif profile == PROFILE_UGREEN:
                for ugreen_name in ("poster.jpg", "fanart.jpg",
                                    "background.jpg"):
                    reserved_dests.add(
                        os.path.join(dest_dir, ugreen_name))
        # 国产 Javrate 命中不走 JAV 封面管线的预置：DMM/AVE
        # 查证与 1200px 门槛对国产官方封面（最大 700×394）无
        # 意义，封面由落盘步的 Javrate 专用分支原图放置（feng
        # 2026-12-03 17:14：官方封面优先、抽帧兜底）；两张产
        # 物图的目标名已在上面的统一保留里防撞。
        if code and resolved and resolved[0] == "meta" \
                and (resolved[1].get("cover") or code) \
                and resolved[1].get("source") != "javrate":
            try:
                stems = []
                for source in sorted(files):
                    if os.path.splitext(source)[1].lower() not in self._ADULT_VIDEO_EXTS:
                        continue
                    stems.append(os.path.splitext(os.path.join(dest_dir, dest_rels[source]))[0])
                if tv_form:
                    # 剧集形（RT36）：封面预置只放系列级一份
                    # （文件夹名 stem 的海报对），不给每集复制
                    # 一套——飞牛逐文件建卡的病根正在于此。
                    stems = [os.path.join(
                        dest_dir, os.path.basename(dest_dir))]
                # 只把封面 URL 交给管线（审计 发现11）：JavDB 封面
                # 在管线内惰性下载——DMM pl 或 AVE 命中时字节根本
                # 用不上，原先在管线外先全量下载、再整张丢弃。管
                # 线真需要它时（DMM ps 命中作背景图、全落空作裁切
                # 源）下载失败抛 JavDBProtocolError，落到下面的
                # except 里不打封面已备标记，与原先管线外预下载失
                # 败被吞掉的净效果一致：落盘步照常重试完整管线。
                poster_source = self._adult_place_cover_images(
                    stems, resolved[1].get("cover"), code=code,
                    previews=resolved[1].get("previews"), name=name,
                    existing_source=prior_poster_source)
                # 预置成功：给刮削结论打上封面已备标记，同一轮
                # 的落盘步据此跳过第二次封面拉取与海报管线
                # （审查 P1-1）；预置失败走不到这里，落盘步
                # 照常走完整管线。
                resolved[1]["_cover_done"] = True
                if poster_source:
                    resolved[1]["poster_source"] = poster_source
                if getattr(self, "_last_cover_detail", None):
                    resolved[1]["poster_detail"] = \
                        self._last_cover_detail
                # 两张产物图与 Emby 文件夹级图片的目标名已在
                # 上面的统一保留里防撞（RT16）。
            except (OSError, SafetyError, JavDBProtocolError,
                    CoverFetchError) as exc:
                logger.warning(f"浣熊 成人封面预置失败（不阻塞整理） {name}: {exc}")
                chain = getattr(self, "_cover_chain", None)
                if chain:
                    logger.warning(
                        f"浣熊 封面管线诊断 {name}: "
                        f"{chain[-6:]}")
        links = self._state.setdefault("adult_links", {})
        pending_links = {}
        created_paths = []
        deferred = []
        try:
            for source in sorted(files):
                validate_path(source, dl_root, include_root=False)
                if os.path.islink(source):
                    raise SafetyError(f"拒绝处理符号链接：{source}")
                rel = dest_rels[source]
                destination = os.path.join(dest_dir, rel)
                validate_path(destination, lib_root, include_root=False)
                if destination in reserved_dests and (
                    os.path.splitext(source)[1].lower()
                    not in self._ADULT_VIDEO_EXTS
                ):
                    logger.warning(
                        f"浣熊 成人整理跳过与刮削产物同名的附属文件 {name}: {rel}")
                    continue
                source_stat = os.lstat(source)
                if not os.path.isfile(source) or os.path.islink(source):
                    raise SafetyError(f"源不是普通文件：{rel}")
                os.makedirs(os.path.dirname(destination), exist_ok=True)
                validate_path(destination, lib_root, include_root=False)
                # 落盘顺序（feng 2026-12-04 立规：任何时候先备齐
                # 刮削资源，再建视频硬链接）：刮削结论已定的条目，
                # 全部文件都先进延迟计划——整理扫描先让落盘步把
                # NFO、海报、背景图与演员头像备齐，最后才执行计划
                # 建链。视频是飞牛建条目的触发点（2026-11-30 定位：
                # 视频先于 NFO 出现，飞牛会抢先按裸文件建条目且永
                # 不重读 NFO）；字幕等附属文件与视频同批落地，不抢
                # 先出现在资源未齐的目录里（RT16）。
                defer = resolved is not None
                if os.path.lexists(destination):
                    if os.path.islink(destination):
                        raise SafetyError(f"目标是符号链接：{rel}")
                    destination_stat = os.lstat(destination)
                    if (source_stat.st_dev, source_stat.st_ino) != (
                        destination_stat.st_dev, destination_stat.st_ino
                    ):
                        raise SafetyError(f"目标已存在且内容身份不同：{rel}")
                elif defer:
                    deferred.append({
                        "source": source,
                        "destination": destination,
                        "title": name,
                        "dev": source_stat.st_dev,
                        "ino": source_stat.st_ino,
                    })
                    continue
                else:
                    os.link(source, destination)
                    created_paths.append((destination, source_stat.st_dev, source_stat.st_ino))
                    destination_stat = os.lstat(destination)
                    if (source_stat.st_dev, source_stat.st_ino) != (
                        destination_stat.st_dev, destination_stat.st_ino
                    ):
                        raise SafetyError(f"硬链接身份核验失败：{rel}")
                verify_written_file(
                    destination, lib_root,
                    (source_stat.st_dev, source_stat.st_ino))
                key = f"{source_stat.st_dev}:{source_stat.st_ino}"
                pending_links[key] = {"lib": destination, "dl": source, "title": name}
        except (OSError, SafetyError) as e:
            for destination, dev, ino in reversed(created_paths):
                try:
                    current = os.lstat(destination)
                    if (current.st_dev, current.st_ino) == (dev, ino):
                        os.unlink(destination)
                except OSError:
                    logger.error(f"浣熊 成人整理回滚失败，需要人工检查: {destination}")
            return "failed", f"成人整理安全检查失败：{e}", code, 0, None, []
        links.update(pending_links)
        # 必须回传真实清单指纹：整理扫描靠它判断源目录没变、跳过条目；
        # 回传空串会让账本里的指纹永远对不上，条目被每轮扫描重做、
        # 刮削信息（meta）也随之被反复清掉（2026-11-28 实机定位）。
        return "done", manifest, code, len(pending_links) + len(deferred), resolved, deferred

    def _adult_link_deferred(self, plan):
        """Execute the file links an organize pass held back.

        The plan carries EVERY file of a scrape-concluded entry
        (videos, subtitles, the rest): it runs only after the
        scrape artifacts (NFO, covers, actor thumbs) are written
        into the library folder, so the moment a video becomes
        visible to the media server's folder watcher, everything
        it reads at item-creation time is already in place
        (feng 2026-12-04: resources first, at all times). Each
        link re-verifies the source identity captured during
        planning; a mismatch aborts so the pass can record a
        failure and retry later. The plan arrives as an argument
        (主-14): it is produced by _adult_process_entry's return
        value, never via instance state.
        """
        if not plan:
            return 0
        links = self._state.setdefault("adult_links", {})
        linked = 0
        for item in plan:
            source = item["source"]
            destination = item["destination"]
            validate_path(source, self._adult_download_root,
                          include_root=False)
            validate_path(destination, self._adult_library_root,
                          include_root=False)
            if os.path.islink(source) or not os.path.isfile(source):
                raise SafetyError(f"延迟链接源不是普通文件：{source}")
            source_stat = os.lstat(source)
            if (source_stat.st_dev, source_stat.st_ino) != (
                    item["dev"], item["ino"]):
                raise SafetyError("延迟链接的源文件身份已变化")
            if os.path.lexists(destination):
                if os.path.islink(destination):
                    raise SafetyError("延迟链接目标是符号链接")
                destination_stat = os.lstat(destination)
                if (destination_stat.st_dev, destination_stat.st_ino) != (
                        item["dev"], item["ino"]):
                    raise SafetyError("延迟链接目标已存在且内容身份不同")
            else:
                os.makedirs(os.path.dirname(destination), exist_ok=True)
                os.link(source, destination)
                destination_stat = os.lstat(destination)
                if (destination_stat.st_dev, destination_stat.st_ino) != (
                        item["dev"], item["ino"]):
                    raise SafetyError("延迟硬链接身份核验失败")
            verify_written_file(
                destination, self._adult_library_root,
                (item["dev"], item["ino"]))
            key = f"{item['dev']}:{item['ino']}"
            links[key] = {"lib": destination, "dl": source,
                          "title": item["title"]}
            linked += 1
        return linked

    def _adult_effective_stems(self, lib_dir, stems_override):
        """Stems the scrape-apply step should write artifacts for:
        videos already in the folder, plus any planned stems whose
        videos are deliberately not linked yet (video-last ordering).
        """
        walked = self._adult_lib_stems(lib_dir)
        if not stems_override:
            return walked
        return sorted(set(walked) | set(stems_override))

    @_pass_serialized("_adult_pass_lock")
    def _adult_organize_pass(self, limit=5):
        if self._adult_org_busy or not self._adult_ready or not self._side_effects_allowed():
            return
        if not self._validated_pair("成人", self._adult_download_root, self._adult_library_root):
            return
        self._adult_org_busy = True
        try:
            if not self._side_effects_allowed():
                return
            root = self._adult_download_root
            done = self._state.setdefault("adult_done", {})
            failed = self._state.setdefault("adult_failed", {})
            try:
                names = sorted(n for n in os.listdir(root)
                               if os.path.isdir(os.path.join(root, n))
                               or os.path.splitext(n)[1].lower() in self._ADULT_VIDEO_EXTS)
            except OSError:
                return
            # 闸门等待态的垃圾回收：源条目已消失的 hold 随之
            # 作废，不让账本为不存在的条目留行（RT16）。
            holds = self._state.get("adult_organize_hold") or {}
            for held_name in list(holds):
                if held_name not in names:
                    holds.pop(held_name, None)
            waiting_config = self._state.get(
                "adult_waiting_config") or {}
            for waiting_name in list(waiting_config):
                if waiting_name not in names:
                    waiting_config.pop(waiting_name, None)
            todo = []
            scanned = {}
            changed = False
            conflicts = self._state.setdefault(
                "adult_code_conflicts", {})
            for conflict_name in list(conflicts):
                if conflict_name not in names:
                    conflicts.pop(conflict_name, None)
                    changed = True
            for n in names:
                try:
                    # 一次遍历同时拿指纹与文件列表（发现 5）：指纹
                    # 在这里判「源目录变没变」，文件列表留给 process
                    # 随参数复用，同一轮不再重走源目录。
                    scan = self._adult_source_scan(n)
                except (OSError, SafetyError) as exc:
                    entry = failed.setdefault(n, {"count": 0})
                    entry["count"] = min(int(entry.get("count", 0)) + 1, 12)
                    entry["reason"] = str(exc)[:120]
                    retry_at = time.time() + min(
                        300 * (2 ** (entry["count"] - 1)), 86400)
                    entry["retry_at"] = retry_at
                    retry_label = time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(retry_at))
                    logger.warning(
                        f"浣熊 成人源扫描失败 {n}: {type(exc).__name__}；"
                        f"下次重试 {retry_label}")
                    continue
                manifest = scan[0]
                codes = self._adult_identity_codes(n, scan[1])
                conflict_changed = self._adult_set_code_conflict(n, codes)
                changed = changed or conflict_changed
                if len(codes) > 1:
                    if conflict_changed:
                        self._audit(
                            "adult_code_conflict", n,
                            "目录与视频文件番号冲突：" + ", ".join(codes)
                            + "；阻断自动刮削和首次入库")
                    continue
                recorded = done.get(n)
                retry = float(failed.get(n, {}).get("retry_at", 0) or 0)
                if recorded and "manifest" not in recorded:
                    # 旧版账本没有清单指纹：按当前源目录清单补登，
                    # 不重做整理、不注销配对（否则升级后首轮扫描会把整本账注销掉）
                    recorded["manifest"] = manifest
                    failed.pop(n, None)
                    continue
                if recorded and recorded.get("manifest") == manifest \
                        and not recorded.get("organize_incomplete"):
                    # 已登记且源目录没变：若还挂着失败记录，那是旧账，一并清掉
                    # （organize_incomplete 的条目是上轮整理在视频落盘前
                    # 中断留下的，账面完成但视频可能还没进库，必须重做，
                    # 见 _adult_organize_pass 的落盘顺序说明）
                    failed.pop(n, None)
                    continue
                if retry and time.time() < retry:
                    # 分类开启后未知类与关键词国产走文件名兜
                    # 底入库：分类关闭时「暂不入库」记下的退避
                    # 不再挡它，开关一切换下一轮即兜底（与下方
                    # 清旧 hold 同一口径，2026-12-18 隔离实测
                    # 曾等满约 5 分钟退避）。只清 deferred 类
                    # 退避（reason 以「暂不入库」结尾）——落
                    # 盘失败、源扫描失败等真失败的退避照常生
                    # 效，不让身份撞名之类的条目每轮重试刷屏；
                    # 创作者条目品类不是未知/国产，不在此列。
                    failed_entry = failed.get(n) or {}
                    if not codes and str(
                            failed_entry.get("reason") or ""
                    ).endswith("暂不入库") and (
                            self._adult_unknown_eligible(n, None)
                            or self._adult_keyword_domestic_eligible(
                                n, None)):
                        failed.pop(n, None)
                        changed = True
                    else:
                        continue
                hold_until = float(
                    (self._state.get("adult_organize_hold") or {}
                     ).get(n, 0) or 0)
                if hold_until and time.time() < hold_until:
                    if (self._adult_unknown_eligible(n, None)
                            or self._adult_keyword_domestic_eligible(
                                n, None)) and not codes:
                        # 分类开启后未知类与关键词国产走文件
                        # 名兜底入库，残差未命中留下的旧 hold
                        # 不再挡它（feng 2026-12-18）；创作者
                        # 的 hold 不在此列，其品类不是未知。
                        (self._state.get("adult_organize_hold")
                         or {}).pop(n, None)
                        changed = True
                    else:
                        # 闸门等待态（如创作者平台暂无结论的
                        # 30 天节奏）：条目留在下载侧，期满
                        # 自动重进整理。
                        continue
                todo.append(n)
                scanned[n] = scan
            # 公平排序（RT27）：失败条目按上次尝试的先后排，
            # 从没失败过的新条目（retry_at=0）排最前。原先纯
            # 字母序下，5 部永久失败的片子占满每轮的 limit 个
            # 名额，第 6 部（SSNI-497）永远轮不上、被饿死。
            waiting_now = self._state.get(
                "adult_waiting_config") or {}
            todo.sort(key=lambda n: (
                n in waiting_now,
                float(failed.get(n, {}).get("retry_at", 0) or 0), n))
            results = []
            for name in todo[:limit]:
                # Review 主-5: snapshot the old pairings and done
                # record BEFORE unregistering them. They used to be
                # dropped up front, so a redo that then deferred or
                # failed left files present on both sides with no
                # pairing registered — deletion detection was blind
                # to them until the next bootstrap rebuild.
                saved_done = None
                saved_pairs = {}
                if name in done:
                    # 只有真正轮到重做的条目才注销它的旧配对；
                    # 没轮到的条目账本原样保留，一轮扫描最多动 limit 个条目
                    saved_done = done.pop(name, None)
                    for key, pair in list(self._state.get("adult_links", {}).items()):
                        if pair.get("title") == name:
                            saved_pairs[key] = \
                                self._state["adult_links"].pop(key, None)
                try:
                    prior_meta = (saved_done or {}).get("meta") or {}
                    status, manifest, code, nfiles, resolved, deferred = \
                        self._adult_process_entry(
                            name, scanned.get(name),
                            prior_poster_source=prior_meta.get(
                                "poster_source"))
                except Exception as exc:
                    status, manifest, code, nfiles, resolved, deferred = \
                        "failed", f"整理异常：{exc}", None, 0, None, []
                if status != "done":
                    # Redo did not complete: put the snapshot back so
                    # the ledger matches the files still on disk.
                    if saved_done is not None:
                        done[name] = saved_done
                    if saved_pairs:
                        self._state.setdefault(
                            "adult_links", {}).update(saved_pairs)
                if status == SCRAPE_CONFLICT:
                    failed.pop(name, None)
                    changed = True
                    continue
                if status == "done":
                    # Review 主-4: the done record is stamped with an
                    # explicit incomplete marker BEFORE the scrape
                    # apply runs, and the marker is only cleared after
                    # the deferred video links land. _adult_scrape
                    # saves state mid-apply (direct route), so a crash
                    # in that window used to persist a clean-looking
                    # done record whose manifest then made every later
                    # pass skip the entry — with the video never
                    # linked. The scan phase redoes marked entries.
                    record = {"code": code, "files": nfiles,
                              "manifest": manifest, "ts": int(time.time()),
                              "organize_incomplete": True}
                    # 闸门在本轮登记的阶梯戳记（残差未命中的
                    # residue_retry_at 写在 done 占位上）随新记录
                    # 保留：整条覆盖会让刮削扫描立刻重查同一
                    # token、破坏 30 天节奏（RT16）。
                    placeholder = done.get(name) or {}
                    if placeholder.get("residue_retry_at"):
                        record["residue_retry_at"] = \
                            placeholder["residue_retry_at"]
                    done[name] = record
                    prior_fail_count = int(
                        (failed.get(name) or {}).get("count", 0) or 0)
                    failed.pop(name, None)
                    (self._state.get("adult_organize_hold")
                     or {}).pop(name, None)
                    self._adult_clear_waiting_config(name)
                    # 视频最后落盘：先让刮削落盘步把 NFO/封面写进库
                    # 目录，再执行被暂挂的视频硬链接；落盘步按计划中
                    # 的目标名写 NFO（视频此刻还没出现，飞牛监测不会
                    # 抢跑）。视频落盘失败则整条按失败记账、下轮重试。
                    planned_stems = [
                        os.path.splitext(d["destination"])[0]
                        for d in deferred
                        if os.path.splitext(d["destination"])[1].lower()
                        in self._ADULT_VIDEO_EXTS] or None
                    landing_error = None
                    landing_hard = False
                    if resolved is not None:
                        # 闸门已在整理前定下刮削结论，这里同一轮里
                        # 落盘（正式信息或兜底）：先把 NFO、海报、
                        # 背景图与演员头像全部备齐，才执行延迟计划
                        # 建链（feng 2026-12-04 立规）。落盘失败
                        # （异常或未落定）绝不建链：条目保持未入库，
                        # 按失败退避下轮重做——视频绝不裸奔进库
                        # （RT16，取代旧「先建链、刮削扫描兜底」序）。
                        apply_outcome = None
                        try:
                            apply_outcome = self._adult_apply_scrape(
                                name, prefetched=resolved,
                                stems_override=planned_stems)
                        except Exception as exc:
                            landing_hard = isinstance(
                                exc, JavDBProtocolError)
                            landing_error = (
                                f"刮削落盘失败：{type(exc).__name__}")
                            logger.warning(
                                f"浣熊 成人入库刮削落盘失败 {name}: "
                                f"{type(exc).__name__}")
                        if landing_error is None and apply_outcome \
                                not in ("ok", "fallback"):
                            landing_error = (
                                f"刮削落盘未完成（结果 {apply_outcome}）")
                    if landing_error is None and deferred:
                        try:
                            self._adult_link_deferred(deferred)
                        except Exception as exc:
                            landing_error = f"视频落盘失败：{exc}"
                    if landing_error is not None:
                        done.pop(name, None)
                        e = failed.setdefault(
                            name, {"count": prior_fail_count})
                        e["count"] = min(int(e.get("count", 0)) + 1, 12)
                        e["reason"] = landing_error[:120]
                        retry_at = time.time() + min(
                            300 * (2 ** (e["count"] - 1)), 86400)
                        e["retry_at"] = retry_at
                        retry_label = time.strftime(
                            "%Y-%m-%d %H:%M:%S", time.localtime(retry_at))
                        logger.warning(
                            f"浣熊 成人入库未完成 {name}: {landing_error}；"
                            f"下次重试 {retry_label}")
                        if landing_hard:
                            # 线路级熔断（RT27）：落盘阶段连续多部
                            # 撞上 JavDB 协议错误，说明是线路/源侧
                            # 的硬故障而非单片问题——复用刮削侧的
                            # 全局暂停戳记整线停 2 小时，而不是每
                            # 12 分钟把同一批片再撞一遍（2026-12-05
                            # 全天风暴的教训）。任一落盘成功即清零。
                            streak = int(self._state.get(
                                "adult_landing_hard_streak", 0) or 0) + 1
                            if streak >= 3:
                                streak = 0
                                pause_until = time.time() + 7200
                                if float(self._state.get(
                                        "adult_scrape_global_retry_at",
                                        0) or 0) < pause_until:
                                    self._state[
                                        "adult_scrape_global_retry_at"
                                    ] = pause_until
                                logger.warning(
                                    "浣熊 JavDB 线路熔断: 落盘阶段连续 "
                                    "3 部协议错误，全线暂停 2 小时")
                                self._notify(
                                    "浣熊 · JavDB 线路暂停",
                                    "连续多部片在落盘时撞上 JavDB 协议"
                                    "错误，刮削线路已暂停约 2 小时，"
                                    "到期自动恢复。")
                            self._state[
                                "adult_landing_hard_streak"] = streak
                        changed = True
                        continue
                    # Video links have landed (or none were planned):
                    # the entry is genuinely complete now.
                    if name in done:
                        done[name].pop("organize_incomplete", None)
                    self._state["adult_landing_hard_streak"] = 0
                    recent = self._state.setdefault("adult_recent", [])
                    recent.append({"ts": int(time.time()), "name": name,
                                   "code": code, "files": nfiles})
                    del recent[:-12]
                    results.append(f"{code or name}" + (f"（{nfiles} 份文件）" if nfiles > 1 else ""))
                    self._audit("adult_organized", name,
                                f"番号 {code or '无（按文件夹名）'}，硬链接 {nfiles} 份文件进成人库")
                    getattr(self, "_record_event", lambda *a: None)(
                        "organize", "成人整理",
                        f"{code or name} · 已入库")
                    changed = True
                else:
                    e = failed.setdefault(name, {"count": 0})
                    e["count"] = min(int(e.get("count", 0)) + 1, 12)
                    e["reason"] = manifest
                    retry_at = time.time() + min(
                        300 * (2 ** (e["count"] - 1)), 86400)
                    e["retry_at"] = retry_at
                    retry_label = time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(retry_at))
                    logger.warning(
                        f"浣熊 成人整理失败 {name}: {manifest}；"
                        f"下次重试 {retry_label}")
                    changed = True
            # 交付集巡检兜底（RT39）：本轮整理结束后，对全部
            # 已落结论的作品复查一遍文件夹与账本交付集——任何
            # 一条落盘路径万一漏掉了收尾对账，巡检在这里补上
            # 并审计，不让残留靠人工发现。
            if self._adult_verify_delivered_sets():
                changed = True
            if changed:
                self._save_state()
            if results:
                self._notify("浣熊 · 成人整理",
                             f"新整理了 {len(results)} 部进成人库：\n"
                             + "\n".join(results[:8]))
        except Exception as e:
            logger.error(f"浣熊 成人整理异常: {e}", exc_info=True)
        finally:
            self._adult_org_busy = False
            with _state_guard(self):
                self._state["adult_last_organize"] = time.time()
            self._save_state()

    def _adult_job_entry(self):
        run_once_skipped = False
        try:
            for _ in range(60):
                if self._adult_ready:
                    break
                time.sleep(5)
            # _pass_serialized 是非阻塞的：已有整理轮在飞时这一轮
            # 会被直接跳过，而 run_once 在 finally 里随即复位——
            # 「立即全量跑一轮」会静默丢失，只能等巡检的 600 秒
            # 节奏慢慢补（2026-12-03 实机：7 条待整理首轮只办了
            # 5 条，余下 2 条约 11 分钟后才被巡检轮办掉）。先等
            # 在飞的整理轮结束再发全量轮；等满 10 分钟仍尝试一次，
            # 若锁仍忙则保留 run_once 标志并记审计，供后续接手。
            for _ in range(120):
                if not self._adult_org_busy:
                    break
                time.sleep(5)
            # 此锁是 RLock；先占住它再调装饰后的 pass，才能可靠
            # 区分本次执行与非阻塞 wrapper 因忙跳过。
            pass_lock = getattr(self, "_adult_pass_lock", None)
            if pass_lock is not None and not pass_lock.acquire(blocking=False):
                run_once_skipped = True
            else:
                try:
                    self._adult_organize_pass(limit=999)
                finally:
                    if pass_lock is not None:
                        pass_lock.release()
        finally:
            # 复位只许由真正跑过（或有机会跑）的实例落盘：配置
            # 保存会连续重载两次插件，先加载的实例随即被停，
            # 它的 job entry 若也复位，新实例读到的就是 False、
            # 全量轮根本不会启动（2026-12-03 实机证实：flag 被
            # 旧实例消费、队列靠巡检轮慢慢补）。停机中的实例
            # 不复位——「立即跑一轮」还没跑成，留给接任实例。
            if self._adult_run_once and not self._stopping:
                if run_once_skipped:
                    self._audit(
                        "adult_run_once_skipped", "adult_run_once",
                        "整理 pass 锁仍忙，保留运行标志")
                    self._save_state()
                else:
                    self._adult_run_once = False
                    try:
                        cfg = self.get_config() or {}
                        cfg["adult_run_once"] = False
                        self.update_config(cfg)
                    except Exception as e:
                        logger.error(f"浣熊 复位 adult_run_once 失败: {e}")

    @_serialized_state
    def _adult_detect(self):
        """成人联动删除侦测已收敛到 RaccoonLinkClean（2026-12-22
        换目录误判修复）：双插件双账本双侦测是误判温床，本插件
        只保留刮削/整理与账本维护，不再入队任何联动删除。
        存量 adult_pending 的到期处置（_adult_execute_pendings）
        保留，排空后自然停摆；双侧都缺失的账本条目照常注销，
        双侧恢复的存量待删照常撤销。"""
        if self._adult_det_busy or not self._adult_ready:
            return
        if not self._validated_pair("成人", self._adult_download_root, self._adult_library_root):
            return
        self._adult_det_busy = True
        try:
            links = self._state.setdefault("adult_links", {})
            pend = self._state.setdefault("adult_pending", [])
            changed = False
            for key in list(links.keys()):
                pair = links[key]
                lib_ok = os.path.exists(pair["lib"])
                dl_ok = os.path.exists(pair["dl"])
                if lib_ok and dl_ok:
                    stale = [p for p in pend if p.get("key") == key]
                    if stale:
                        pend[:] = [p for p in pend if p.get("key") != key]
                        changed = True
                    if self._purge_stale_approvals("adult", key):
                        changed = True
                    continue
                if not lib_ok and not dl_ok:
                    links.pop(key, None)
                    pend[:] = [p for p in pend if p.get("key") != key]
                    self._purge_stale_approvals("adult", key)
                    changed = True
                    continue
                # 一侧缺失：不入队。联动删除由 RaccoonLinkClean
                # 统一侦测（含移动识别与批量熔断）。
            if changed:
                self._save_state()
        except Exception as e:
            logger.error(f"浣熊 成人账本维护异常: {e}", exc_info=True)
        finally:
            self._adult_det_busy = False
            self._state["adult_last_detect"] = time.time()
            self._save_state()

    def _adult_gates_pass(self, item):
        key = item.get("key")
        lib, dl = item.get("lib"), item.get("dl")
        if not isinstance(key, str) or not lib or not dl:
            return False, "成人待删项缺少配对记录"
        live = self._state.get("adult_links", {}).get(key)
        if isinstance(live, dict) and (live.get("lib") != lib or live.get("dl") != dl):
            return False, "成人配对账本与待删项不一致"
        # 账本里没有这条配对不作为否决理由：整理重做会先注销旧配对，
        # 待删项自带的配对记录就是侦测当时的登记快照；账本缺席时以它
        # 为准，后面的磁盘实况核验（源文件须已消失、目标身份须与登记
        # 一致、目标须为唯一链接）负责兜底。
        pair = {"lib": lib, "dl": dl}
        if not self._validated_pair("成人", self._adult_download_root, self._adult_library_root):
            return False, "成人目录配置未通过安全检查"
        twin = item.get("twin")
        if twin == pair.get("dl"):
            source, root = pair.get("lib"), self._adult_download_root
        elif twin == pair.get("lib"):
            source, root = pair.get("dl"), self._adult_library_root
        else:
            return False, "待删目标不属于登记配对"
        if not is_within(twin, root, include_root=False) or not source or not is_within(source, self._adult_library_root if twin == pair.get("dl") else self._adult_download_root, include_root=False):
            return False, "成人待删路径超出允许目录"
        if os.path.lexists(source):
            return False, "配对文件已恢复"
        try:
            expected = parse_identity_key(key)
            validate_path(twin, root, include_root=False)
            other_root = self._adult_library_root if twin == pair.get("dl") else self._adult_download_root
            validate_path(source, other_root, include_root=False)
            st = os.lstat(twin)
            if expected != (st.st_dev, st.st_ino):
                return False, "成人目标文件身份已变化"
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                if st.st_nlink > 1 and self._other_link_in_trash(twin, source):
                    label = "原件" if twin == pair.get("dl") else "整理份"
                    return False, f"{label}还有一份在飞牛回收站，先清回收站再删除"
                return False, "成人目标不是唯一普通文件"
        except FileNotFoundError:
            return False, "成人目标已不存在"
        except (OSError, TypeError, ValueError, SafetyError):
            return False, "成人目标身份无法核验"
        return True, ""

    def _adult_cleanup_dirs(self, file_path):
        cleanup_empty_dirs(file_path, [self._adult_library_root, self._adult_download_root])

    def _adult_sweep_orphan_sidecars(self, lib_file, dl_file):
        """Once an entry's LAST library video is gone, the NFO and
        images the plugin generated for it are orphans: no media
        server shows them, and Feiniu in particular keeps treating a
        folder with metadata as a library entry. Remove only the files
        this plugin writes (by exact name, under the entry folder that
        held ``lib_file``), and only when that folder holds no video
        anymore. Never touches the shared ``.actors`` pool — other
        titles still reference it."""
        if not lib_file:
            return
        entry_dir = os.path.dirname(lib_file)
        try:
            if not os.path.isdir(entry_dir):
                return
            walk_errors = []
            has_video = False
            for directory, dirs, filenames in os.walk(
                    entry_dir, followlinks=False, onerror=walk_errors.append):
                for child in dirs:
                    if os.path.islink(os.path.join(directory, child)):
                        walk_errors.append(OSError("symlinked child directory"))
                dirs[:] = [child for child in dirs
                           if not os.path.islink(os.path.join(directory, child))]
                if any(os.path.splitext(name)[1].lower()
                       in self._ADULT_VIDEO_EXTS for name in filenames):
                    has_video = True
                    break
            if has_video or walk_errors:
                return
            validate_path(entry_dir, self._adult_library_root, include_root=False)
        except (OSError, SafetyError):
            return
        stem = os.path.splitext(os.path.basename(lib_file))[0]
        code_dir = os.path.basename(entry_dir)
        candidates = {f"{stem}.nfo", f"{stem}-poster.jpg", f"{stem}.jpg",
                      f"{stem}-fanart.jpg", "movie.nfo", "poster.jpg",
                      "backdrop.jpg", "folder.jpg", "fanart.jpg",
                      "background.jpg"}
        # TV-form works (RT36): the series record is the
        # folder's reason to exist once the last episode is
        # gone, the series-level artwork sits beside it, and
        # the episode sidecars of parts deleted earlier linger
        # too — all plugin-written names for THIS folder's
        # base, swept on the same exact-name discipline.
        candidates.add("tvshow.nfo")
        candidates.add(f"{code_dir}-poster.jpg")
        candidates.add(f"{code_dir}.jpg")
        candidates.add(f"{code_dir}-fanart.jpg")
        try:
            for name in os.listdir(entry_dir):
                for suffix in ("-poster.jpg", "-fanart.jpg",
                               ".nfo", ".jpg"):
                    if name.endswith(suffix):
                        parsed = parse_episode_stem(
                            name[:-len(suffix)])
                        if parsed and parsed[0] == code_dir:
                            candidates.add(name)
                        break
        except OSError:
            pass
        removed = []
        for name in sorted(candidates):
            target = os.path.join(entry_dir, name)
            try:
                if not os.path.lexists(target) or os.path.islink(target):
                    continue
                validate_path(target, self._adult_library_root, include_root=False)
                if not stat.S_ISREG(os.lstat(target).st_mode):
                    continue
                os.unlink(target)
                removed.append(name)
            except (OSError, SafetyError):
                continue
        if removed:
            self._audit("adult_sidecars_removed", code_dir,
                        f"条目视频已全部删除，清理生成的元数据/图片 {len(removed)} 个")
        # Drop the folder itself when the plugin's files were all that
        # was left; a user's own extra file keeps it in place.
        try:
            if os.path.isdir(entry_dir) and not os.listdir(entry_dir):
                os.rmdir(entry_dir)
        except OSError:
            pass

    @staticmethod
    def _adult_sidecar_stem(filename):
        """The stem a plugin sidecar name belongs to, or None
        when the name is not one of the plugin's sidecar shapes
        (``<stem>.nfo`` / ``<stem>-poster.jpg`` / ``<stem>.jpg``
        / ``<stem>-fanart.jpg``)."""
        for suffix in _DELIVERED_SIDECAR_SUFFIXES:
            if filename.endswith(suffix) \
                    and len(filename) > len(suffix):
                return filename[:-len(suffix)]
        return None

    def _adult_folder_stems(self, name, lib_dir, extra_stems=None,
                            present_stems=None):
        """Every video stem this work can currently claim inside
        lib_dir: the ledger pairings' video paths, the videos on
        disk, and the stems a landing in flight is writing for
        (re-rooted into lib_dir by name). When present_stems is
        given, a candidate only counts while some file with that
        stem is actually in the folder — a rename in the same
        landing moves every file off the old stems, and those
        ghosts must not take part in deriving the delivery
        shape (a -CD ghost next to the episode stems reads as
        a mixed-form movie folder and the TV set falls out of
        the expected set)."""
        stems = set()
        for pair in (self._state.get("adult_links", {})
                     or {}).values():
            if not isinstance(pair, dict) \
                    or pair.get("title") != name:
                continue
            lib = pair.get("lib") or ""
            if lib and is_within(lib, lib_dir) \
                    and os.path.splitext(lib)[1].lower() \
                    in self._ADULT_VIDEO_EXTS:
                stems.add(os.path.splitext(lib)[0])
        stems.update(self._adult_lib_stems(lib_dir))
        root = os.path.normpath(lib_dir)
        for stem in extra_stems or []:
            if not stem:
                continue
            if os.path.normpath(os.path.dirname(stem)) == root:
                stems.add(stem)
            else:
                stems.add(os.path.join(lib_dir,
                                       os.path.basename(stem)))
        if present_stems is not None:
            stems = {stem for stem in stems
                     if os.path.basename(stem) in present_stems}
        return sorted(stems)

    def _adult_expected_delivered(self, name, lib_dir, stems):
        """The library files this work's current delivery is
        responsible for inside lib_dir: every ledger pairing
        that lands here, plus the plugin-written files of the
        delivery shape the folder now takes. TV form: tvshow.nfo
        + per-episode NFOs + ONE series poster set + the folder
        aliases (under the Emby profile the series jacket lives
        on as -fanart.jpg instead of <base>.jpg — the alias step
        unlinks the Feiniu name there). Movie form: per-stem
        NFO/poster/jacket, plus the Emby profile's fanart,
        movie.nfo and folder-level names."""
        from .mediaprofile import PROFILE_EMBY, PROFILE_UGREEN
        profile = getattr(self, "_media_profile", "feiniu")
        emby = profile == PROFILE_EMBY
        ugreen = profile == PROFILE_UGREEN
        expected = set()
        for pair in (self._state.get("adult_links", {})
                     or {}).values():
            if not isinstance(pair, dict) \
                    or pair.get("title") != name:
                continue
            lib = pair.get("lib") or ""
            if lib and is_within(lib, lib_dir):
                expected.add(lib)
        episode_map = self._adult_episode_map(lib_dir, stems)
        if episode_map:
            expected.add(os.path.join(lib_dir, "tvshow.nfo"))
            for stem in episode_map:
                expected.add(stem + ".nfo")
            series = os.path.join(
                lib_dir,
                os.path.basename(os.path.normpath(lib_dir)))
            expected.add(series + "-poster.jpg")
            if emby:
                expected.add(series + "-fanart.jpg")
            elif not ugreen:
                expected.add(series + ".jpg")
            if ugreen:
                # UGREEN series art: poster + the two background
                # aliases; folder.jpg / backdrop.jpg are Emby
                # names and the same-name series jacket would
                # take the cover slot, so neither is delivered.
                for art in ("poster.jpg", "fanart.jpg",
                            "background.jpg"):
                    expected.add(os.path.join(lib_dir, art))
            else:
                for art in ("poster.jpg", "folder.jpg",
                            "backdrop.jpg"):
                    expected.add(os.path.join(lib_dir, art))
        else:
            for stem in stems:
                expected.add(stem + ".nfo")
                expected.add(stem + "-poster.jpg")
                if not ugreen:
                    # UGREEN reads a same-name image as a cover
                    # candidate; the landscape jacket lives only
                    # under the folder-level background aliases.
                    expected.add(stem + ".jpg")
                if emby:
                    expected.add(stem + "-fanart.jpg")
            if emby:
                expected.add(os.path.join(lib_dir, "movie.nfo"))
                for art in ("poster.jpg", "folder.jpg",
                            "backdrop.jpg"):
                    expected.add(os.path.join(lib_dir, art))
            if ugreen:
                for art in ("poster.jpg", "fanart.jpg",
                            "background.jpg"):
                    expected.add(os.path.join(lib_dir, art))
        return {os.path.normpath(path) for path in expected}

    def _adult_plugin_attributable(self, lib_dir, path,
                                   known_stems):
        """Whether a sidecar-shaped file inside a work's folder
        is provably the plugin's own production for THIS work:
        a folder-level plugin name at the folder root, or a
        sidecar of the folder's own base stem, of one of the
        work's episode/CD part stems, of a part-shaped
        derivative of the base (the legacy -CD naming), or of a
        stem the ledger records for this work. Anything else is
        foreign — reported, never removed."""
        filename = os.path.basename(path)
        if filename in _DELIVERED_FOLDER_FILES:
            return os.path.normpath(os.path.dirname(path)) \
                == os.path.normpath(lib_dir)
        stem = self._adult_sidecar_stem(filename)
        if stem is None:
            return False
        if stem in known_stems:
            return True
        base = os.path.basename(os.path.normpath(lib_dir))
        if stem == base:
            return True
        parsed = parse_episode_stem(stem) \
            or parse_cd_stem(stem)
        if parsed and parsed[0] == base:
            return True
        if stem.startswith(base) and len(stem) > len(base) \
                and stem[len(base)] in " -_([.":
            kind, number = classify_part_name(stem)
            if number is not None or kind == "special":
                return True
        return False

    def _adult_reconcile_delivered(self, name, lib_dir,
                                   stems=None, patrol=False):
        """Converge one work's library folder to its delivered
        set (RT39): files the plugin delivered for this work
        that the current delivery no longer ships are removed
        in the same operation; foreign files are never removed
        (the patrol reports them in the audit instead). The
        surviving set is recorded on the done record, so the
        next landing — and the patrol backstop — compare
        against the ledger, not against a guess. A removal that
        fails is audited as a set mismatch, never silently
        counted as success. Returns a summary dict, or None
        when the reconcile cannot run."""
        if not self._side_effects_allowed():
            return None
        if not lib_dir or not os.path.isdir(lib_dir):
            return None
        try:
            validate_path(lib_dir, self._adult_library_root,
                          include_root=False)
        except (SafetyError, OSError):
            return None
        entry = (self._state.get("adult_done") or {}).get(name)
        try:
            present = []
            for root, _dirs, filenames in os.walk(lib_dir):
                for filename in filenames:
                    present.append(os.path.join(root, filename))
        except OSError:
            return None
        present_stems = set()
        for path in present:
            filename = os.path.basename(path)
            present_stems.add(os.path.splitext(filename)[0])
            sidecar = self._adult_sidecar_stem(filename)
            if sidecar:
                present_stems.add(sidecar)
        derived = self._adult_folder_stems(
            name, lib_dir, stems, present_stems)
        expected = self._adult_expected_delivered(
            name, lib_dir, derived)
        if isinstance(entry, dict) and not \
                self._adult_profile_migration_needed(entry):
            # The ledger's recorded delivered set is the
            # reference the invariant is stated against: a
            # file it names is never a removal candidate, even
            # when this landing cannot re-derive its stem (the
            # completion backfill that recorded it ran under a
            # different stem view). After a profile switch the
            # recorded set names the OLD profile's files, so it
            # must not protect them from this reconcile.
            for path in entry.get("delivered") or []:
                if is_within(path, lib_dir):
                    expected.add(os.path.normpath(path))
        known_stems = {os.path.basename(stem) for stem in derived}
        for pair in (self._state.get("adult_links", {})
                     or {}).values():
            if isinstance(pair, dict) \
                    and pair.get("title") == name \
                    and pair.get("lib"):
                known_stems.add(os.path.splitext(
                    os.path.basename(pair["lib"]))[0])
        if isinstance(entry, dict):
            for path in entry.get("delivered") or []:
                if is_within(path, lib_dir):
                    stem = self._adult_sidecar_stem(
                        os.path.basename(path))
                    if stem:
                        known_stems.add(stem)
        removed, unknown, failed = [], [], []
        for path in present:
            if os.path.normpath(path) in expected:
                continue
            if os.path.islink(path):
                continue
            filename = os.path.basename(path)
            if filename not in _DELIVERED_FOLDER_FILES \
                    and self._adult_sidecar_stem(filename) is None:
                continue
            if self._adult_plugin_attributable(
                    lib_dir, path, known_stems):
                try:
                    validate_path(
                        path, self._adult_library_root,
                        include_root=False)
                    if not stat.S_ISREG(os.lstat(path).st_mode):
                        continue
                    os.unlink(path)
                    removed.append(path)
                except (OSError, SafetyError):
                    failed.append(path)
            else:
                unknown.append(path)
        folder = os.path.basename(os.path.normpath(lib_dir))
        if removed:
            self._audit(
                "adult_superseded_removed", name,
                f"{folder}：清理被当前交付取代的旧文件 "
                f"{len(removed)} 个（"
                + "、".join(sorted(
                    os.path.basename(p) for p in removed)) + "）")
        if failed:
            self._audit(
                "adult_set_mismatch", name,
                f"{folder}：交付集对账未通过，"
                f"{len(failed)} 个旧文件未能移除（"
                + "、".join(sorted(
                    os.path.basename(p) for p in failed)) + "）")
        if isinstance(entry, dict):
            entry["delivered"] = sorted(
                path for path in expected
                if os.path.lexists(path))
            # The folder now matches the current profile's
            # delivered set; stamp the record so a later profile
            # switch is detected as a migration. Every landing
            # route ends in this reconcile, so one stamp point
            # covers coded, western and creator conclusions.
            entry["media_profile"] = getattr(
                self, "_media_profile", "feiniu")
            if patrol:
                seen = set(entry.get("unknown_seen") or [])
                fresh = [p for p in unknown if p not in seen]
                if fresh:
                    self._audit(
                        "adult_unknown_files", name,
                        f"{folder}：发现非账本文件 "
                        f"{len(fresh)} 个（不属于本插件交付，"
                        f"未做处理："
                        + "、".join(sorted(
                            os.path.basename(p) for p in fresh))
                        + "）")
                entry["unknown_seen"] = sorted(
                    os.path.normpath(p) for p in unknown)
        return {"removed": removed, "unknown": unknown,
                "mismatch": bool(failed)}

    def _adult_profile_migration_needed(self, entry):
        """Whether a concluded work's folder was delivered under a
        different media-server profile than the current setting
        and must be re-aliased.

        The done record stamps ``media_profile`` at landing. A
        record without the stamp predates stamping: under feiniu
        or emby it is taken as already matching the setting
        (those profiles existed when it landed; stamping it
        silently is enough, no full-library rewrite on upgrade).
        Under ugreen a stamp-less record can only be pre-switch
        stock — ugreen did not exist when it landed — so it
        always migrates."""
        from .mediaprofile import PROFILE_UGREEN
        current = getattr(self, "_media_profile", "feiniu")
        recorded = entry.get("media_profile") if isinstance(
            entry, dict) else None
        if recorded:
            return recorded != current
        return current == PROFILE_UGREEN

    def _adult_migrate_entry_profile(self, name, entry, lib_dir):
        """Re-deliver one concluded work under the current
        profile from its recorded scrape conclusion — no source
        is re-queried. Images are re-aliased across profile
        names (hard links), NFOs rewritten from the ledger meta
        with pool-only actor thumbs, then the delivered-set
        reconcile removes the old profile's files so a switch
        leaves no residue. The recorded delivered set is dropped
        first: it names the OLD profile's files and would
        otherwise protect them from the reconcile. Returns True
        when the migration ran."""
        stems = self._adult_folder_stems(name, lib_dir)
        if not stems:
            return False
        cover_stems = self._adult_cover_stems(lib_dir, stems)
        for cover_stem in cover_stems:
            self._adult_alias_profile_images(lib_dir, cover_stem)
        meta = entry.get("meta") or {}
        thumbs = {}
        for actor in meta.get("actors") or []:
            pooled = self._adult_pool_avatar(actor)
            if pooled:
                thumbs[actor] = pooled
        self._adult_write_metadata(
            lib_dir, stems, meta, entry.get("code"), thumbs)
        entry.pop("delivered", None)
        self._adult_reconcile_delivered(
            name, lib_dir, stems, patrol=True)
        entry["media_profile"] = getattr(
            self, "_media_profile", "feiniu")
        self._audit(
            "adult_profile_migrated", name,
            f"媒体服务器档位切换为 {entry['media_profile']}，"
            "已按账本结论重写本地文件")
        return True

    def _adult_migrate_entry_classify(self, name, entry, lib_dir):
        """Move one concluded work's folder to the parent the
        current classify setting prescribes (feng 2026-12-18):
        the category folder when classify-by-category is on, the
        library root when it is off. Only the parent layer moves
        — the folder name never changes here — and the category
        is recomputed from the entry name, the ledger code and
        the recorded conclusion source, so a category-table or
        prefix-supplement change re-sorts stock the same way a
        setting switch does.

        The rename, the ledger repoint and the state save run
        under the state lock: deletion detection and pending
        execution are state-serialized, so neither can observe
        the half-moved state (folder gone from the old path,
        ledger still quoting it) and mistake the move for a
        library-side deletion. A target that already exists
        abandons the move whole — nothing is overwritten, the
        entry stays where it is, and the blocked target is
        stamped on the record so the audit says it once, not
        every patrol. Returns (lib_dir, changed): the folder to
        continue the patrol with, and whether anything moved or
        was stamped."""
        lib_root = self._adult_library_root
        if not lib_root or not lib_dir:
            return lib_dir, False
        folder = os.path.basename(os.path.normpath(lib_dir))
        if getattr(self, "_classify_mode", "off") == "category":
            # The category derives from the entry name and the
            # ledger code alone; the recorded conclusion source
            # only breaks the creator tie. A record without
            # meta (欲镜 SKIT stock, 2026-12-18) therefore
            # still sorts — code-less and claimed by no row, it
            # lands in 未知 — instead of staying flat forever.
            meta = entry.get("meta")
            source = meta.get("source") \
                if isinstance(meta, dict) else None
            if entry.get("creator_pack"):
                source = "creator-pack"
            try:
                category = self._adult_classify_folder(
                    name, entry.get("code"), source) \
                    if isinstance(name, str) and name else None
            except Exception as exc:
                category = None
                reason = f"品类判定失败（{type(exc).__name__}）"
            else:
                reason = "条目名为空，无法判定品类"
            if not category:
                # Keep the entry where it is and say why once:
                # the blocked stamp (the current folder — there
                # is no target to quote) suppresses a repeat
                # audit every patrol, and clears itself through
                # the normal paths once a category derives.
                if entry.get("classify_blocked_target") \
                        == lib_dir:
                    return lib_dir, False
                entry["classify_blocked_target"] = lib_dir
                self._audit(
                    "adult_classify_blocked", name,
                    f"{reason}，保留原位置：{folder}")
                return lib_dir, True
            parent = os.path.join(lib_root, category)
        else:
            parent = lib_root
        target_dir = os.path.join(parent, folder)
        if os.path.normpath(target_dir) \
                == os.path.normpath(lib_dir):
            if entry.pop("classify_blocked_target", None) \
                    is not None:
                return lib_dir, True
            return lib_dir, False
        blocked = None
        try:
            validate_path(lib_dir, lib_root, include_root=False)
            validate_path(target_dir, lib_root,
                          include_root=False)
        except (SafetyError, OSError):
            blocked = "目标位置无法安全校验"
        if blocked is None and os.path.islink(lib_dir):
            blocked = "条目文件夹是符号链接"
        if blocked is None and os.path.lexists(parent) \
                and (os.path.islink(parent)
                     or not os.path.isdir(parent)):
            blocked = "品类文件夹位置已被文件占用"
        if blocked is None and os.path.normpath(parent) \
                == os.path.normpath(lib_dir):
            # The entry folder itself carries the category name
            # it would move into: the target would sit inside
            # the folder being moved.
            blocked = "条目文件夹与品类文件夹同名"
        if blocked is None and os.path.lexists(target_dir):
            blocked = "目标文件夹已存在"
        if blocked is not None:
            if entry.get("classify_blocked_target") == target_dir:
                return lib_dir, False
            entry["classify_blocked_target"] = target_dir
            self._audit(
                "adult_classify_blocked", name,
                f"{blocked}，保留原位置：{folder}")
            return lib_dir, True
        old_parent = os.path.dirname(os.path.normpath(lib_dir))
        with _state_guard(self):
            # Re-check inside the lock: the folder set the
            # decision was made on must still be the folder set
            # being moved.
            if os.path.lexists(target_dir) \
                    or not os.path.isdir(lib_dir) \
                    or os.path.islink(lib_dir):
                if entry.get("classify_blocked_target") \
                        == target_dir:
                    return lib_dir, False
                entry["classify_blocked_target"] = target_dir
                self._audit(
                    "adult_classify_blocked", name,
                    f"目标文件夹已存在，保留原位置：{folder}")
                return lib_dir, True
            try:
                # Same creation rule as every library folder:
                # makedirs with the process umask, so the
                # category folder is exactly as readable as the
                # entry folders inside it.
                os.makedirs(parent, exist_ok=True)
                validate_path(target_dir, lib_root,
                              include_root=False)
                os.rename(lib_dir, target_dir)
            except (OSError, SafetyError) as exc:
                if entry.get("classify_blocked_target") \
                        == target_dir:
                    return lib_dir, False
                entry["classify_blocked_target"] = target_dir
                self._audit(
                    "adult_classify_blocked", name,
                    f"搬移失败（{type(exc).__name__}），"
                    f"保留原位置：{folder}")
                return lib_dir, True

            def _repoint(path):
                if path == lib_dir or path.startswith(
                        lib_dir + os.sep):
                    return target_dir + path[len(lib_dir):]
                return path

            self._adult_repoint_ledger_paths(_repoint)
            entry.pop("classify_blocked_target", None)
            self._audit(
                "adult_classify_migrated", name,
                f"入库分类：{folder} 已搬到"
                f"{os.path.basename(parent) if parent != lib_root else '成人库根目录'}")
            self._save_state()
        self._adult_prune_empty_category_dir(old_parent)
        return target_dir, True

    def _adult_verify_delivered_sets(self):
        """Patrol backstop for the delivered-set invariant
        (RT39): every concluded work's folder is re-checked
        against its ledger delivered set on the organize cycle,
        so drift left by any path — including one that somehow
        skipped the landing reconcile — is repaired and audited
        by the process itself. Works whose folder cannot be
        located are left to the deletion bootstrap; foreign
        files are reported, never removed."""
        if not self._side_effects_allowed():
            return 0
        repaired = 0
        done = self._state.get("adult_done") or {}
        for name, entry in list(done.items()):
            if not isinstance(entry, dict):
                continue
            if entry.get("organize_incomplete"):
                continue
            # A record without a scrape conclusion (no meta, or
            # meta without source/code) still takes part in the
            # classify migration below: its category derives
            # from the entry name and the ledger code, so stock
            # like 欲镜 SKIT sorts into 未知 instead of staying
            # flat at the library root. Only the profile
            # migration and the delivered-set reconcile — which
            # rewrite files from the recorded conclusion —
            # require meta.
            has_meta = isinstance(entry.get("meta"), dict) \
                and bool(entry.get("meta"))
            try:
                lib_dir = self._adult_locate_lib_dir(
                    name, entry.get("code"))
                if not lib_dir:
                    continue
                # Classify first: the folder's parent layer
                # converges to the current setting before the
                # profile migration and the delivered-set
                # reconcile work inside it, so neither ever
                # writes into a folder that is about to move.
                lib_dir, classify_changed = \
                    self._adult_migrate_entry_classify(
                        name, entry, lib_dir)
                if classify_changed:
                    repaired += 1
                if not has_meta:
                    continue
                if self._adult_profile_migration_needed(entry):
                    # Profile switch: re-deliver from the ledger
                    # conclusion; the migration ends in the same
                    # reconcile, so no second pass is needed.
                    if self._adult_migrate_entry_profile(
                            name, entry, lib_dir):
                        repaired += 1
                    continue
                if not entry.get("media_profile"):
                    # Pre-stamping record already matching the
                    # setting: stamp it so a later switch is
                    # detected, without touching its files.
                    entry["media_profile"] = getattr(
                        self, "_media_profile", "feiniu")
                    repaired += 1
                result = self._adult_reconcile_delivered(
                    name, lib_dir, patrol=True)
            except Exception as exc:
                logger.warning(
                    f"浣熊 成人交付集巡检失败 {name}: "
                    f"{type(exc).__name__}")
                continue
            if result and result.get("removed"):
                repaired += 1
        if repaired:
            logger.info(f"浣熊 成人交付集巡检修复 {repaired} 部")
        return repaired

    def _adult_retire_obsolete(self, item):
        """Close a pending adult sync-delete whose target is gone.

        Both sides of the pair have vanished (the library copy was
        removed by hand, or an earlier cleanup took it), so the
        deletion this item was queued for has already happened by
        other means. Retire the item — pending entry, ledger pair,
        stale approvals — and audit the closure once, instead of
        failing the identity gate and retrying it every cycle.
        """
        twin = item.get("twin")
        logger.info(f"浣熊 关闭成人待删项（目标文件已不存在）: {twin}")
        self._state["adult_pending"] = [
            p for p in self._state.get("adult_pending", [])
            if p.get("key") != item.get("key")]
        self._state["adult_links"] = {
            key: pair for key, pair in self._state.get("adult_links", {}).items()
            if pair.get("dl") != twin and pair.get("lib") != twin}
        self._purge_stale_approvals("adult", item.get("key"))
        self._audit("adult_delete_obsolete", twin,
                    "目标文件已不存在，删除目标已达成，待删项关闭")
        self._adult_cleanup_dirs(twin)
        return self._save_state()

    def _adult_execute_delete(self, item, approved=False):
        if not self._side_effects_allowed():
            return False
        ok, reason = self._adult_gates_pass(item)
        self._last_delete_fail_reason = "" if ok else reason
        if not ok:
            if reason == "成人目标已不存在":
                return self._adult_retire_obsolete(item)
            logger.info(f"浣熊 取消成人联动删除（{reason}）: {item.get('twin')}")
            self._audit("adult_delete_cancelled", item.get("twin"), reason)
            return False
        action_id = item.setdefault("id", uuid.uuid4().hex)
        if not self._begin_action(action_id, item):
            return False
        twin = item.get("twin")
        root = self._adult_download_root if twin == item.get("dl") else self._adult_library_root
        try:
            validate_path(twin, root, include_root=False)
        except SafetyError as exc:
            self._finish_action(action_id)
            self._audit("adult_delete_cancelled", twin, str(exc))
            return False
        source = item.get("lib") if twin == item.get("dl") else item.get("dl")
        try:
            size = safe_remove_file(
                twin, item.get("key"), [root], source_path=source)
        except SafetyError as e:
            logger.warning(f"浣熊 成人安全闸阻止删除 {twin}: {e}")
            self._audit("adult_delete_cancelled", twin, str(e))
            self._finish_action(action_id)
            return False
        self._state.setdefault("inflight_actions", {}).pop(action_id, None)
        self._audit("adult_delete", twin, f"{item.get('evidence', '')}（{size} 字节）")
        self._adult_cleanup_dirs(twin)
        self._adult_sweep_orphan_sidecars(item.get("lib"), item.get("dl"))
        self._state["adult_links"] = {key: pair for key, pair in self._state.get("adult_links", {}).items()
                                     if pair.get("dl") != twin and pair.get("lib") != twin}
        self._state["adult_pending"] = [p for p in self._state.get("adult_pending", [])
                                        if p.get("key") != item.get("key")]
        self._purge_stale_approvals("adult", item.get("key"))
        entry_tail = self._adult_records_cleanup(item.get("dl"))
        if not entry_tail:
            entry_path = os.path.dirname(item.get("dl") or "")
            queued = self._state.get("adult_tail_cleanup_pending", {})
            if entry_path not in queued:
                return False
            self._save_state()
            return True
        return self._save_state()

    def _adult_records_cleanup(self, dl_file):
        """Persist adult entry cleanup before querying downloader-specific records."""
        try:
            root = os.path.abspath(os.path.expanduser(self._adult_download_root))
            rel = os.path.relpath(os.path.abspath(dl_file), root)
            entry = rel.split(os.sep)[0]
            entry_path = os.path.join(root, entry)
            validate_path(entry_path, root, include_root=False)
            if os.path.isdir(entry_path):
                for directory, dirs, files in os.walk(entry_path, followlinks=False):
                    dirs[:] = [name for name in dirs
                               if not os.path.islink(os.path.join(directory, name))]
                    if files:
                        return True
            elif os.path.lexists(entry_path):
                return True
        except (OSError, SafetyError, ValueError) as exc:
            logger.error(f"浣熊 成人记录清理路径无法确认，保留尾清任务: {type(exc).__name__}")
            if 'entry_path' in locals():
                self._state.setdefault("adult_tail_cleanup_pending", {})[entry_path] = {
                    "entry": entry, "entry_path": entry_path, "queued": time.time(),
                    "attempts": 0, "retry_at": 0}
            return False
        pending = self._state.setdefault("adult_tail_cleanup_pending", {})
        pending[entry_path] = {"entry": entry, "entry_path": entry_path,
                               "queued": time.time(), "attempts": 0}
        if not self._save_state():
            return False
        try:
            _qn, qb_inst, _tn, tr_inst = self._downloaders()
        except Exception as exc:
            logger.error(f"浣熊 获取成人下载器失败，成人尾清任务保留：{type(exc).__name__}")
            return False
        if qb_inst is None and tr_inst is None:
            return False
        if not self._save_state():
            return False
        hashes = self._adult_entry_hashes(entry_path)
        if hashes is None:
            return False
        all_done = True
        for thash in hashes:
            tail = self._state.setdefault("tail_cleanup_pending", {})
            tail[thash] = {"title": entry, "queued": time.time(), "source": "adult",
                           "entry_path": entry_path}
            if not self._remove_torrent_records(thash, entry):
                all_done = False
        if all_done:
            pending.pop(entry_path, None)
            self._save_state()
            return True
        pending[entry_path]["attempts"] += 1
        pending[entry_path]["retry_at"] = time.time() + min(
            300 * (2 ** min(pending[entry_path]["attempts"], 8)), 86400)
        self._save_state()
        return all_done

    def _adult_entry_hashes(self, entry_path):
        """Return hashes, or None when downloader identity/path discovery failed."""
        hashes = []
        try:
            _qn, qb_inst, _tn, tr_inst = self._downloaders()
            if qb_inst is None and tr_inst is None:
                return None
            for inst in (qb_inst, tr_inst):
                if inst is None:
                    continue
                read_ok, torrents = self._query_torrents(inst)
                if not read_ok:
                    logger.warning("浣熊 成人记录清理查询失败，保留尾清待办")
                    return None
                for t in torrents:
                    paths = set()
                    for field in ("content_path", "save_path", "path", "download_dir"):
                        value = self._tget(t, field)
                        if value:
                            paths.add(os.path.normcase(os.path.realpath(os.path.abspath(str(value)))))
                    name = self._tget(t, "name")
                    directory = self._tget(t, "download_dir")
                    if directory and name:
                        paths.add(os.path.normcase(os.path.realpath(os.path.abspath(
                            os.path.join(str(directory), str(name))))))
                    base = os.path.normcase(os.path.realpath(os.path.abspath(entry_path)))
                    if any(path == base or is_within(path, base) for path in paths):
                        thash = self._thash(t)
                        if thash and thash not in hashes:
                            hashes.append(thash)
        except Exception as e:
            logger.error(f"浣熊 成人种子查找异常: {e}", exc_info=True)
            return None
        return hashes

    @_serialized_state
    def _adult_execute_pendings(self):
        self._run_due_pendings(
            "adult_pending",
            lambda item: dict(item, kind="adult"),
            self._adult_execute_delete)

    def _adult_lib_stems(self, lib_dir):
        """Absolute stems (path without extension) of the entry's videos."""
        stems = []
        for root, _dirs, filenames in os.walk(lib_dir):
            for filename in sorted(filenames):
                if os.path.splitext(filename)[1].lower() in self._ADULT_VIDEO_EXTS:
                    stems.append(os.path.splitext(os.path.join(root, filename))[0])
        return sorted(stems)


    def _adult_locate_lib_dir(self, name, code, identity=None):
        """The library folder the entry actually occupies, or
        None when it cannot be determined: the entry folder its
        pairings quote (exactly one — a split entry is not
        located), else a name-shaped folder on disk. Both
        layouts locate: flat at the library root, and one
        category folder down (classify-by-category), including
        the mixed layout a setting switch leaves mid-migration.
        Shared by the rename reconcile, the classify migration
        and the scrape applies, which must agree on where an
        entry sits."""
        from .metadata import MetadataError
        lib_root = self._adult_library_root
        if not lib_root:
            return None
        links = self._state.get("adult_links", {})
        candidates = set()
        for pair in links.values():
            if not isinstance(pair, dict) \
                    or pair.get("title") != name:
                continue
            lib = pair.get("lib") or ""
            rel = os.path.relpath(lib, lib_root) if lib else ""
            if not rel or rel == "." \
                    or rel.startswith(".." + os.sep):
                continue
            parts = rel.split(os.sep)
            if parts[0] in ADULT_CATEGORY_FOLDERS \
                    and len(parts) >= 2:
                # Category layout: the entry folder is the
                # second component, never the category folder
                # itself. A flat entry folder that happens to
                # carry a category name is the one ambiguity:
                # when the two-component reading does not exist
                # on disk but the flat folder does, the flat
                # reading is the entry.
                nested = os.path.join(lib_root, parts[0], parts[1])
                flat = os.path.join(lib_root, parts[0])
                if os.path.isdir(nested) \
                        or not os.path.isdir(flat):
                    candidates.add(nested)
                else:
                    candidates.add(flat)
            else:
                candidates.add(os.path.join(lib_root, parts[0]))
        current_dir = None
        if len(candidates) == 1:
            current_dir = next(iter(candidates))
        elif not candidates:
            # No pairings quote this entry (a hand-built ledger,
            # or pairings not rebuilt yet): the name-shaped
            # folders are the only other places its files can
            # sit — flat and under every category folder, under
            # both the identity name and the entry name. Exactly
            # one on disk locates; several is a split entry and
            # locates nothing.
            folder_names = {
                adult_folder_name(name, code, identity),
                adult_folder_name(name, None),
            }
            found = set()
            for folder in folder_names:
                places = [os.path.join(lib_root, folder)]
                places += [
                    os.path.join(lib_root, category, folder)
                    for category in ADULT_CATEGORY_FOLDER_NAMES]
                for place in places:
                    if os.path.isdir(place) \
                            and not os.path.islink(place):
                        found.add(place)
            if len(found) == 1:
                current_dir = next(iter(found))
        if current_dir is None or os.path.islink(current_dir) \
                or not os.path.isdir(current_dir):
            return None
        try:
            validate_path(current_dir, lib_root, include_root=False)
        except (SafetyError, MetadataError, OSError):
            return None
        return current_dir

    def _adult_current_lib_dir(self, name, code, expected_dir):
        """Where a scrape apply writes an entry's resources:
        the folder it actually occupies, else ``expected_dir``
        (a fresh landing's planned folder). The rename to the
        latest identity runs only after the resources land
        there (RT16), so the apply and the rename must resolve
        the same current folder — this is that one resolution."""
        return self._adult_locate_lib_dir(name, code) or expected_dir

    def _adult_rename_to_identity(self, name, code, expected_dir,
                                  identity=None, source=None):
        """Reconcile an organized entry's library folder and
        video stems with the identity its latest scrape
        conclusion established (feng 2026-12-04: 重新刮削以后
        应该以最新名称为准）.

        A fresh conclusion of the same kind names the folder
        ``adult_folder_name(name, code, identity)`` and — for
        coded titles — the video stems after the code (``code``
        for a single video; episode form ``code S01E01`` … for
        a multi-part work, RT36). A western conclusion's identity is
        its scraped title (``identity``, RT22): it plays the
        code's role for the folder and the stems alike. With
        the plugin's stem-bound sidecars
        (``<stem>.nfo``, ``<stem>-poster.jpg``, ``<stem>.jpg``,
        ``<stem>-fanart.jpg``) and stem-following subtitles
        (the organizer's matching rule) moving with each video.
        This runs that same naming over an entry organized
        under an older identity: a residue adoption, a fallback
        upgraded to a formal record, a creator conclusion
        landing on a bare entry. Same-identity re-scrapes
        compute an empty plan and change nothing.

        Library side only: a rename is a move within the same
        library directory, so inodes (and with them the
        inode-keyed pairings) survive untouched, and the
        download side is never renamed. The pairings' library
        paths — and any pending-delete / approval items that
        quote them — are repointed in the same operation and
        the state is saved at once, so a persisted ledger never
        points at a vanished path. ANY collision (the target
        folder, or any single target file, already present)
        aborts the whole rename: nothing is overwritten, the
        old name stays, an audit line says why, and the caller
        writes into the folder the entry already occupies.
        Returns the library directory the caller should use.
        """
        from .metadata import MetadataError
        lib_root = self._adult_library_root
        if not lib_root:
            return expected_dir
        # The target parent follows the classify setting, so a
        # re-scrape also converges the folder's parent layer
        # (into its category folder, or back to the root when
        # classify is off), not only its name.
        target_dir = self._adult_expected_lib_dir(
            name, code, identity, source)
        try:
            validate_path(target_dir, lib_root, include_root=False)
        except (SafetyError, MetadataError, OSError) as exc:
            raise SafetyError("成人元数据目录无法安全校验") from exc
        links = self._state.get("adult_links", {})
        pairs = {key: pair for key, pair in links.items()
                 if isinstance(pair, dict)
                 and pair.get("title") == name}
        current_dir = self._adult_locate_lib_dir(
            name, code, identity)
        if current_dir is None:
            return expected_dir
        videos = []
        for root, _dirs, filenames in os.walk(current_dir):
            for filename in filenames:
                if os.path.splitext(filename)[1].lower() \
                        in self._ADULT_VIDEO_EXTS:
                    videos.append(os.path.join(root, filename))
        videos.sort(key=lambda p: os.path.relpath(p, current_dir))
        plan = []
        base = code or identity
        if base:
            new_stems = {}
            if len(videos) == 1:
                new_stems[videos[0]] = str(base)
            else:
                # 多分片作品在结论落盘时一律剧集形（RT36）：
                # 集号分类优先看配对登记的下载侧原名——卖家
                # 的 _sp 特典标记在那里，库侧 -CD 序号早已把
                # 它压平；配对缺失时回退库侧 stem 本身。
                dl_by_lib = {}
                for pair in pairs.values():
                    if pair.get("lib") and pair.get("dl"):
                        dl_by_lib[os.path.normpath(pair["lib"])] = \
                            os.path.splitext(
                                os.path.basename(pair["dl"]))[0]
                part_names = [dl_by_lib.get(
                    os.path.normpath(video),
                    os.path.splitext(os.path.basename(video))[0])
                    for video in videos]
                for video, (season, episode) in zip(
                        videos, episode_assignments(part_names)):
                    new_stems[video] = episode_stem_name(
                        base, season, episode)
            renamed = {}
            for video in videos:
                old_stem_path = os.path.splitext(video)[0]
                new_stem_path = os.path.join(
                    os.path.dirname(video), new_stems[video])
                if old_stem_path == new_stem_path:
                    continue
                renamed[video] = new_stem_path \
                    + os.path.splitext(video)[1]
                plan.append((video, renamed[video]))
                for suffix in (".nfo", "-poster.jpg", ".jpg",
                               "-fanart.jpg"):
                    sidecar = old_stem_path + suffix
                    if os.path.lexists(sidecar) \
                            and not os.path.islink(sidecar):
                        plan.append((sidecar, new_stem_path + suffix))
            if renamed:
                # Subtitles follow their video's stem — the
                # organizer's matching rule, longest stem first.
                match_order = sorted(
                    renamed.items(),
                    key=lambda kv: -len(os.path.splitext(kv[0])[0]))
                for root, _dirs, filenames in os.walk(current_dir):
                    for filename in filenames:
                        ext = os.path.splitext(filename)[1]
                        if ext.lower() not in self._ADULT_SUBTITLE_EXTS:
                            continue
                        stem = os.path.splitext(filename)[0]
                        for old_video, new_video in match_order:
                            old_stem = os.path.splitext(
                                os.path.basename(old_video))[0]
                            if stem == old_stem or (
                                    stem.startswith(old_stem)
                                    and stem[len(old_stem):
                                             len(old_stem) + 1]
                                    in (".", "_", "-", " ")):
                                new_name = os.path.splitext(
                                    os.path.basename(new_video))[0] \
                                    + stem[len(old_stem):] + ext
                                plan.append((
                                    os.path.join(root, filename),
                                    os.path.join(root, new_name)))
                                break
        folder_moves = os.path.abspath(current_dir) \
            != os.path.abspath(target_dir)
        if not plan and not folder_moves:
            return current_dir
        blocked = None
        target_parent = os.path.dirname(target_dir)
        if folder_moves and os.path.lexists(target_parent) \
                and (os.path.islink(target_parent)
                     or not os.path.isdir(target_parent)):
            blocked = "品类文件夹位置已被文件占用"
        if blocked is None and folder_moves and (
                os.path.normpath(target_parent)
                == os.path.normpath(current_dir)):
            blocked = "条目文件夹与品类文件夹同名"
        if blocked is None and folder_moves \
                and os.path.lexists(target_dir):
            blocked = f"目标目录 {os.path.basename(target_dir)} 已存在"
        if blocked is None:
            planned_targets = set()
            for old, new in plan:
                if new == old:
                    continue
                if os.path.lexists(new) or new in planned_targets:
                    blocked = f"目标文件 {os.path.basename(new)} 已存在"
                    break
                planned_targets.add(new)
        if blocked is not None:
            self._audit("adult_rename_blocked", name,
                        blocked + "，保留原名，结论照常落盘原目录")
            return current_dir
        # 落盘顺序（RT16）：同一 stem 的附属文件（同名 NFO、
        # 海报、背景图、字幕）先改名，视频最后——视频在新 stem
        # 下出现的那一刻，飞牛初读要用的同名文件必须已经就
        # 位；文件夹改名仍是最后一步的整体 rename，文件夹内
        # 其余文件随之一次到位。计划的目标名已在上面整单验
        # 过撞名，组内排序不改变安全性。
        plan.sort(key=lambda pair: os.path.splitext(pair[0])[1].lower()
                  in self._ADULT_VIDEO_EXTS)
        done_plan = []
        moved = False
        rename_error = None
        # The moves, the ledger repoint and the save run under
        # the state lock, the same critical section the classify
        # migration uses: deletion detection is state-serialized
        # and can never observe the folder gone from its old
        # path while the ledger still quotes it.
        with _state_guard(self):
            try:
                for old, new in plan:
                    os.rename(old, new)
                    done_plan.append((old, new))
                if folder_moves:
                    # Cross-category move: the target parent
                    # (a category folder, or the root) is created
                    # with the same makedirs rule as every library
                    # folder before the folder rename lands.
                    os.makedirs(target_parent, exist_ok=True)
                    validate_path(target_dir, lib_root,
                                  include_root=False)
                    os.rename(current_dir, target_dir)
                    moved = True
            except (OSError, SafetyError) as exc:
                rename_error = exc
            effective_dir = target_dir if moved else current_dir
            mapping = dict(done_plan)

            def _repoint(path):
                if not path:
                    return path
                if path in mapping:
                    # The mapped name was computed inside the OLD
                    # folder; the folder rewrite below still has
                    # to move its directory component.
                    path = mapping[path]
                if moved and (path == current_dir
                              or path.startswith(
                                  current_dir + os.sep)):
                    path = target_dir + path[len(current_dir):]
                return path

            # Pairings, pending items and the recorded delivered
            # set (RT39) all quote library paths: repoint them
            # with the same mapping, so the set reconciliation
            # keeps attributing the work's own files after an
            # identity rename instead of reading its history as
            # foreign files.
            self._adult_repoint_ledger_paths(_repoint)
            if done_plan or moved:
                self._save_state()
        if moved:
            self._adult_prune_empty_category_dir(
                os.path.dirname(os.path.normpath(current_dir)))
        if rename_error is not None:
            logger.error(
                f"浣熊 成人改名中途失败 {name}: {rename_error}")
            self._audit(
                "adult_rename_failed", name,
                f"改名中途失败（{type(rename_error).__name__}），"
                f"已完成的改名已同步账本，条目现位于 "
                f"{os.path.basename(effective_dir)}")
        elif done_plan or moved:
            self._audit(
                "adult_renamed", name,
                f"以最新名称为准：{os.path.basename(current_dir)} → "
                f"{os.path.basename(effective_dir)}"
                f"（文件改名 {len(done_plan)} 个）")
        return effective_dir
