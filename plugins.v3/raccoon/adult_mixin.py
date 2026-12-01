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
from .adult import adult_code_of
from .common import (_pass_serialized, _serialized_state, _state_guard,
                     logger)
from .javdb import JavDBProtocolError, JavDBRateLimitError
from .safety import (SafetyError, cleanup_empty_dirs, is_within, parse_identity_key,
                     safe_remove_file, validate_path, verify_written_file)


class AdultMixin:
    @staticmethod
    def _adult_code_of(text):
        return adult_code_of(text)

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
            if dl_root and os.path.isdir(dl_root):
                for dp, _dn, fn in os.walk(dl_root):
                    for f in fn:
                        p = os.path.join(dp, f)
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
            for key in list(links.keys()):
                lk = links[key]
                if not os.path.exists(lk.get("lib", "")) and not os.path.exists(lk.get("dl", "")):
                    links.pop(key, None)
                    changed = True
            if changed:
                self._save_state()
            self._adult_ready = True
            logger.info(f"浣熊 成人模块就绪：配对 {len(links)} 份，"
                        f"已整理 {len(self._state.get('adult_done', {}))} 部")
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

    def _adult_process_entry(self, name, prefetched=None):
        """整理一个条目，返回 (状态, 清单指纹, 番号, 文件数, 刮削预取,
        延迟落盘计划)。计划随返回值显式传递（主-14），不再借实例
        属性在方法之间接力。prefetched 是整理扫描段同一轮一次遍历
        的结果 (清单指纹, 文件列表)（发现 5）：给了就直接复用、
        本方法内不再走源目录；没给（独立调用）才自己扫一遍。"""
        if not self._side_effects_allowed():
            return "blocked", "试运行或安全状态下不执行整理", None, 0, None, []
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
        code = self._adult_code_of(name)
        if not code:
            codes = []
            for path in files:
                if os.path.splitext(path)[1].lower() in self._ADULT_VIDEO_EXTS:
                    candidate = self._adult_code_of(os.path.basename(path))
                    if candidate and candidate not in codes:
                        codes.append(candidate)
            if len(codes) == 1:
                code = codes[0]
            # 文件里有多个番号（如合集）时按条目原名归档，与旧版行为一致，不拒绝整理
        dest_dir = os.path.join(lib_root, code or name)
        try:
            validate_path(dest_dir, lib_root, include_root=False)
        except SafetyError as exc:
            return "failed", f"成人目标目录不安全：{exc}", code, 0, None, []
        # 库侧文件名按主流刮削方案归一：带番号条目的视频改纯番号名
        # （单文件用番号本身，多文件按原名排序编号 -CD1、-CD2），字幕
        # 附属文件跟随对应视频改名；下载侧是做种文件，名字不动
        # （硬链接两边名字本来就独立，台账按 inode 记账不受影响）。
        # 无番号条目没有可依的番号，保持原名。
        def _rel_of(source):
            return os.path.relpath(source, src_entry) if is_dir else os.path.basename(source)

        dest_rels = {}
        if code:
            videos = [p for p in sorted(files)
                      if os.path.splitext(p)[1].lower() in self._ADULT_VIDEO_EXTS]
            new_stems = {}
            if len(videos) == 1:
                new_stems[videos[0]] = code
            else:
                for index, video in enumerate(videos, 1):
                    new_stems[video] = f"{code}-CD{index}"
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
                            new_name = code + tail + ext
                    if new_name is None:
                        new_name = os.path.basename(source)
                dest_rels[source] = os.path.join(folder, new_name) if folder else new_name
            taken = set()
            for source in sorted(files):
                if dest_rels[source] in taken:
                    dest_rels[source] = _rel_of(source)
                taken.add(dest_rels[source])
        else:
            dest_rels = {source: _rel_of(source) for source in files}
        # 飞牛「优先本地图片」只认视频同目录下的 <视频文件名>-poster.jpg
        # （海报）与 <视频文件名>.jpg（背景图），且只在条目初次构建那一
        # 刻读一次：图片必须赶在视频硬链接落地之前就位，事后补放不会
        # 被追认。JavDB 封面是横向包装图（背面+书脊+正面），海报位是
        # 纵向的，所以 -poster.jpg 只裁右边的正面封面，.jpg 放整张横图
        # 作背景并兼作存档（不再另存 folder.jpg）。
        # 入库闸门（feng 2026-11-29 定，从流程上杜绝未处理刮削的资源
        # 进硬链接目录）：带番号条目先把刮削结论定下来才允许硬链接
        # ——刮到正式信息、或确认未收录（走兜底），都算处理完毕，
        # 结论随整理结果交给整理扫描在同一轮里落盘；刮削出错（网络、
        # 登录态失效等）属于未决，本轮不入库、记失败退避后重试。
        # 刮削未配置（没填账号密码）时不设闸。
        resolved = None
        if code and self._adult_scrape_configured():
            # 入库闸门与刮削扫描同一套标题级纪律（审查 P1-1）：
            # 全局限流冷却、该账号 5 秒标题槽、连续失败熔断此前
            # 只活在刮削 pass 里，整理路径（尤其手动「立即整理
            # 一次」limit=999）直调刮削全部绕过，请求节奏只剩
            # 3 秒请求闸——正是账号被风控的形状。三道门在这里
            # 补齐，口径与 _adult_scrape_pass 逐项对齐；过不了门
            # 的条目按未决处理，本轮不入库、下轮再来。
            if time.time() < float(
                    self._state.get("adult_scrape_global_retry_at", 0) or 0):
                return ("deferred", "JavDB 限流冷却中，暂不入库",
                        code, 0, None, [])
            served_by = self._adult_peek_user()
            if served_by is None:
                return ("deferred", "JavDB 账号都在冷却中，暂不入库",
                        code, 0, None, [])
            self._adult_current_user = served_by
            self._adult_wait_title_slot(served_by)
            try:
                found = self._adult_scrape(code)
            except JavDBRateLimitError as exc:
                retry_after = max(float(exc.retry_after or 300), 60)
                with _state_guard(self):
                    self._state["adult_scrape_global_retry_at"] = \
                        time.time() + retry_after
                self._notify(
                    "浣熊 · JavDB 限流",
                    f"JavDB 请求受限，将在约 {int(retry_after)} 秒后重试。")
                self._adult_rotate_account()
                return ("deferred", "JavDB 限流，暂不入库",
                        code, 0, None, [])
            except Exception as exc:
                self._adult_note_scrape_failure(served_by)
                self._adult_rotate_account()
                return ("deferred",
                        f"刮削暂不可用（{type(exc).__name__}），暂不入库",
                        code, 0, None, [])
            self._adult_note_scrape_success(served_by)
            resolved = ("meta", found) if found else ("miss", None)
            # 本条的搜索已用完当前账号：轮巡到下一个账号，下一条
            # 入库从新账号开始（v0.9.86 多账号轮巡）。
            self._adult_rotate_account()
        # 保留产物名（审查 P0-2 第二道防线）：刮削结论已定时，随后的
        # 落盘步会写 <番号>.nfo；封面预置成功时还会写 <番号>.jpg
        # （背景图）与 <番号>-poster.jpg（海报）。种子自带的同名附属
        # 文件链到这些位置必然撞名——在链接循环里跳过它并记日志，
        # 绝不让一个附属文件把整条整理拖进回滚。
        reserved_dests = set()
        if code and resolved is not None:
            reserved_dests.add(os.path.join(dest_dir, code + ".nfo"))
        if code and resolved and resolved[0] == "meta" \
                and resolved[1].get("cover"):
            try:
                stems = []
                for source in sorted(files):
                    if os.path.splitext(source)[1].lower() not in self._ADULT_VIDEO_EXTS:
                        continue
                    stems.append(os.path.splitext(os.path.join(dest_dir, dest_rels[source]))[0])
                # 只把封面 URL 交给管线（审计 发现11）：JavDB 封面
                # 在管线内惰性下载——DMM pl 或 AVE 命中时字节根本
                # 用不上，原先在管线外先全量下载、再整张丢弃。管
                # 线真需要它时（DMM ps 命中作背景图、全落空作裁切
                # 源）下载失败抛 JavDBProtocolError，落到下面的
                # except 里不打封面已备标记，与原先管线外预下载失
                # 败被吞掉的净效果一致：落盘步照常重试完整管线。
                poster_source = self._adult_place_cover_images(
                    stems, resolved[1]["cover"], code=code)
                # 预置成功：给刮削结论打上封面已备标记，同一轮
                # 的落盘步据此跳过第二次封面拉取与海报管线
                # （审查 P1-1）；预置失败走不到这里，落盘步
                # 照常走完整管线。
                resolved[1]["_cover_done"] = True
                if poster_source:
                    resolved[1]["poster_source"] = poster_source
                reserved_dests.add(os.path.join(dest_dir, code + ".jpg"))
                reserved_dests.add(
                    os.path.join(dest_dir, code + "-poster.jpg"))
            except (OSError, SafetyError, JavDBProtocolError) as exc:
                logger.warning(f"浣熊 成人封面预置失败（不阻塞整理） {name}: {exc}")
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
                # 视频最后落盘（feng 2026-11-30 定位）：刮削结论已定的
                # 条目，NFO 要等整理扫描随后的落盘步才写进库目录；
                # 视频若先于 NFO 出现，飞牛的目录监测会抢先按裸文件
                # 建条目且永不重读 NFO。所以视频先只验不链，计划交
                # 给整理扫描在 NFO 落盘之后执行（_adult_link_deferred）。
                defer = (
                    resolved is not None
                    and os.path.splitext(source)[1].lower()
                    in self._ADULT_VIDEO_EXTS
                )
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
        """Execute the video links an organize pass held back.

        Runs after the scrape artifacts (NFO, covers) are written into
        the library folder, so the moment a video becomes visible to
        the media server's folder watcher, everything it reads at
        item-creation time is already in place. Each link re-verifies
        the source identity captured during planning; a mismatch
        aborts so the pass can record a failure and retry later.
        The plan arrives as an argument (主-14): it is produced by
        _adult_process_entry's return value, never via instance state.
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
            todo = []
            scanned = {}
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
                    entry["retry_at"] = time.time() + min(300 * (2 ** (entry["count"] - 1)), 86400)
                    continue
                manifest = scan[0]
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
                    continue
                todo.append(n)
                scanned[n] = scan
            results = []
            changed = False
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
                    status, manifest, code, nfiles, resolved, deferred = \
                        self._adult_process_entry(name, scanned.get(name))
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
                    done[name] = {"code": code, "files": nfiles,
                                  "manifest": manifest, "ts": int(time.time()),
                                  "organize_incomplete": True}
                    failed.pop(name, None)
                    # 视频最后落盘：先让刮削落盘步把 NFO/封面写进库
                    # 目录，再执行被暂挂的视频硬链接；落盘步按计划中
                    # 的目标名写 NFO（视频此刻还没出现，飞牛监测不会
                    # 抢跑）。视频落盘失败则整条按失败记账、下轮重试。
                    planned_stems = [
                        os.path.splitext(d["destination"])[0]
                        for d in deferred] or None
                    if code and resolved is not None:
                        # 闸门已在整理前定下刮削结论，这里同一轮里
                        # 落盘（正式信息或兜底），条目不裸奔过夜；
                        # 落盘本身再出错才留给刮削扫描兜底。
                        try:
                            self._adult_apply_scrape(
                                name, prefetched=resolved,
                                stems_override=planned_stems)
                        except Exception as exc:
                            logger.warning(
                                f"浣熊 成人入库刮削落盘失败 {name}: "
                                f"{type(exc).__name__}")
                    link_error = None
                    if deferred:
                        try:
                            self._adult_link_deferred(deferred)
                        except Exception as exc:
                            link_error = exc
                    if link_error is not None:
                        done.pop(name, None)
                        e = failed.setdefault(name, {"count": 0})
                        e["count"] = min(int(e.get("count", 0)) + 1, 12)
                        e["reason"] = f"视频落盘失败：{link_error}"[:120]
                        e["retry_at"] = time.time() + min(
                            300 * (2 ** (e["count"] - 1)), 86400)
                        logger.warning(
                            f"浣熊 成人视频落盘失败 {name}: {link_error}")
                        changed = True
                        continue
                    # Video links have landed (or none were planned):
                    # the entry is genuinely complete now.
                    if name in done:
                        done[name].pop("organize_incomplete", None)
                    recent = self._state.setdefault("adult_recent", [])
                    recent.append({"ts": int(time.time()), "name": name,
                                   "code": code, "files": nfiles})
                    del recent[:-12]
                    results.append(f"{code or name}（{nfiles} 份文件）")
                    self._audit("adult_organized", name,
                                f"番号 {code or '无（按文件夹名）'}，硬链接 {nfiles} 份文件进成人库")
                    changed = True
                else:
                    e = failed.setdefault(name, {"count": 0})
                    e["count"] = min(int(e.get("count", 0)) + 1, 12)
                    e["reason"] = manifest
                    e["retry_at"] = time.time() + min(300 * (2 ** (e["count"] - 1)), 86400)
                    logger.warning(f"浣熊 成人整理失败 {name}: {manifest}")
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
        try:
            for _ in range(60):
                if self._adult_ready:
                    break
                time.sleep(5)
            self._adult_organize_pass(limit=999)
        finally:
            if self._adult_run_once:
                self._adult_run_once = False
                try:
                    cfg = self.get_config() or {}
                    cfg["adult_run_once"] = False
                    self.update_config(cfg)
                except Exception as e:
                    logger.error(f"浣熊 复位 adult_run_once 失败: {e}")

    @_serialized_state
    def _adult_detect(self):
        if self._adult_det_busy or not self._adult_ready:
            return
        if not self._validated_pair("成人", self._adult_download_root, self._adult_library_root):
            return
        self._adult_det_busy = True
        try:
            links = self._state.setdefault("adult_links", {})
            pend = self._state.setdefault("adult_pending", [])
            pend_keys = {p.get("key") for p in pend}
            appr_keys = {i.get("key") for i in self._state.get("pending_approval", [])
                         if i.get("kind") == "adult"}
            rejected = self._state.get("adult_rejected", {})
            now = time.time()
            due = now + self._delete_delay_minutes * 60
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
                if pair.get("delete_rejected"):
                    continue
                if key in pend_keys or key in appr_keys:
                    continue
                if key in rejected and now - float(rejected.get(key, 0)) < 30 * 86400:
                    continue
                if not lib_ok:
                    target = pair["dl"]
                    evidence = ("成人库里这份已经删了，成人下载目录里"
                                "对应的原件跟着删，腾出空间")
                    scene = self.SCENE_ADULT_LIBRARY_DELETED
                else:
                    target = pair["lib"]
                    evidence = ("成人下载目录里这份已经不在了，"
                                "成人库里的整理份跟着删")
                    scene = self.SCENE_ADULT_DOWNLOAD_DELETED
                pend.append({"id": uuid.uuid4().hex, "kind": "adult", "key": key,
                             "twin": target, "lib": pair["lib"], "dl": pair["dl"],
                             "detected": now, "due": due, "evidence": evidence,
                             "reason": evidence, "scene": scene})
                pend_keys.add(key)
                changed = True
                logger.info(f"浣熊 成人联动待删: {target}")
            if changed:
                self._save_state()
        except Exception as e:
            logger.error(f"浣熊 成人删除侦测异常: {e}", exc_info=True)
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
        if not self._delete_target_allowed(twin):
            return False, "目标位于受保护的音乐基础库"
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
                return False, "成人目标不是唯一普通文件"
        except FileNotFoundError:
            return False, "成人目标已不存在"
        except (OSError, TypeError, ValueError, SafetyError):
            return False, "成人目标身份无法核验"
        return True, ""

    def _adult_cleanup_dirs(self, file_path):
        cleanup_empty_dirs(file_path, [self._adult_library_root, self._adult_download_root])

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
            size = safe_remove_file(twin, item.get("key"), [root], source_path=source,
                                    protected_roots=self._protected_roots())
        except SafetyError as e:
            logger.warning(f"浣熊 成人安全闸阻止删除 {twin}: {e}")
            self._audit("adult_delete_cancelled", twin, str(e))
            self._finish_action(action_id)
            return False
        self._state.setdefault("inflight_actions", {}).pop(action_id, None)
        self._audit("adult_delete", twin, f"{item.get('evidence', '')}（{size} 字节）")
        self._adult_cleanup_dirs(twin)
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

