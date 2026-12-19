# -*- coding: utf-8 -*-
"""Intro page + settings form rendering (split from __init__.py,
v0.9.69 — pure code motion).

Everything the user sees: the get_page feed (status line, big
numbers, activity river) and the get_form settings sheet, plus the
small node builders and disk-truth counters they use. No state
mutation lives here beyond reading it.
"""
import os
import re
import time
from typing import List, Optional


class UIMixin:
    # ============================================================
    # 界面（v0.9.0 按「站点刷流」工作台的设计语言重构）
    # ============================================================
    # ---------- v0.9.6 界面：整体采用「站点自动签到」的设计语言 ----------
    # 详情页 = 顶部统计条（大数字 + 一行细分，颜色随状态）+ 分区分节
    # （图标+标题+计数胶囊的裸分区头 + 紧凑表格），整页样式由 style 节点
    # 注入的语义类 CSS 承担，不再用 VCard 堆叠与内联样式。
    # 配置页 = MP 经典平铺表单：开关栅格平铺、字段两列、长说明沉到底部
    # 的 VAlert 条（info 讲规则、warning 讲风险）。

    _PAGE_CSS = """
                .raccoon-page {
                    display: flex;
                    flex-direction: column;
                    gap: 12px;
                }
                /* ---- 一眼清净版式（v0.9.51，feng 选定 A 案） ---- */
                .raccoon-hero {
                    display: flex;
                    align-items: center;
                    gap: 10px;
                    padding: 6px 2px 2px;
                }
                .raccoon-hero__dot {
                    flex: none;
                    width: 11px;
                    height: 11px;
                    border-radius: 50%;
                }
                .raccoon-hero__dot--ok { background: #34C759; box-shadow: 0 0 0 5px rgba(52,199,89,.16); }
                .raccoon-hero__dot--warn { background: #FF9F0A; box-shadow: 0 0 0 5px rgba(255,159,10,.16); }
                .raccoon-hero__dot--bad { background: #FF453A; box-shadow: 0 0 0 5px rgba(255,69,58,.16); }
                .raccoon-hero__title {
                    font-size: 1.55rem;
                    font-weight: 700;
                    line-height: 1.2;
                    letter-spacing: .5px;
                }
                .raccoon-hero__sub {
                    margin-top: 5px;
                    font-size: .8rem;
                    color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
                }
                .raccoon-patrol {
                    border: 1px solid rgba(91,91,214,.24);
                    border-radius: 10px;
                    padding: 12px 14px;
                }
                .raccoon-patrol__title { font-size: .98rem; font-weight: 700; }
                .raccoon-patrol__item {
                    padding: 6px 0;
                    border-bottom: 1px solid rgba(var(--v-theme-on-surface), .06);
                    font-size: .82rem;
                }
                .raccoon-patrol__item:last-child { border-bottom: none; }
                .raccoon-patrol__meta {
                    margin-top: 2px;
                    color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
                    font-size: .74rem;
                }
                .raccoon-patrol__actions {
                    display: flex;
                    flex-wrap: wrap;
                    gap: 4px;
                    margin-top: 6px;
                }
                /* ---- 待删清单卡片（v0.9.101）：有待批准项时才出现 ---- */
                .raccoon-approval {
                    border: 1px solid rgba(255,159,10,.5);
                    border-radius: 10px;
                    padding: 12px 14px;
                }
                .raccoon-approval__head {
                    font-size: .98rem;
                    font-weight: 700;
                }
                .raccoon-approval__sub {
                    margin-top: 3px;
                    font-size: .78rem;
                    color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
                }
                .raccoon-approval__item {
                    padding: 7px 0;
                    border-bottom: 1px solid rgba(var(--v-theme-on-surface), .06);
                }
                .raccoon-approval__itemhead {
                    display: flex;
                    align-items: center;
                    gap: 8px;
                }
                .raccoon-approval__name {
                    flex: 1 1 auto;
                    min-width: 0;
                    font-size: .86rem;
                    font-weight: 600;
                    white-space: nowrap;
                    overflow: hidden;
                    text-overflow: ellipsis;
                }
                .raccoon-approval__tag {
                    flex: none;
                    padding: 1px 8px;
                    border-radius: 999px;
                    background: rgba(255,159,10,.15);
                    font-size: .68rem;
                    font-weight: 600;
                    line-height: 1.5;
                    white-space: nowrap;
                }
                /* 洗版双行对比（v0.9.105）：新版/旧版两行共用
                   同一套列——行首标、制作组、源、分辨率、编码、
                   特性标记、体积、判定标记，同类标签上下落在同一列；
                   缺的类留空列不错位。格内允许换行，整体不横向
                   溢出（窄屏靠 minmax(0,…) 收列）。字幕不单独
                   成列（v0.9.106），特效字幕归特性列。 */
                .raccoon-approval__genrow {
                    display: grid;
                    grid-template-columns: 2em minmax(0, 1.1fr)
                        minmax(0, 1fr) minmax(0, .9fr) minmax(0, 1.25fr)
                        minmax(0, 1.5fr) minmax(0, .95fr)
                        auto;
                    gap: 4px;
                    align-items: start;
                    margin-top: 3px;
                }
                .raccoon-approval__genlabel {
                    font-size: .72rem;
                    font-weight: 700;
                    line-height: 1.7;
                }
                .raccoon-approval__gencell {
                    display: flex;
                    flex-wrap: wrap;
                    gap: 3px;
                    min-width: 0;
                }
                .raccoon-approval__gencolhead {
                    font-size: .62rem;
                    line-height: 1.7;
                    color: rgba(var(--v-theme-on-surface), .45);
                    white-space: nowrap;
                    overflow: hidden;
                }
                .raccoon-approval__chip {
                    padding: 0 6px;
                    border-radius: 999px;
                    background: rgba(var(--v-theme-on-surface), .08);
                    font-size: .68rem;
                    line-height: 1.6;
                    white-space: normal;
                    overflow-wrap: break-word;
                }
                .raccoon-approval__gensize {
                    font-size: .72rem;
                    line-height: 1.7;
                    color: rgba(var(--v-theme-on-surface), .52);
                    white-space: nowrap;
                }
                .raccoon-approval__size {
                    flex: none;
                    font-size: .72rem;
                    color: rgba(var(--v-theme-on-surface), .52);
                    white-space: nowrap;
                }
                /* 洗版判定标记（v0.9.107）：输家行「将删除」
                   红字、赢家行「保留」灰字，只展示判定结果，
                   不给逐条操作。 */
                .raccoon-approval__genmark {
                    font-size: .72rem;
                    font-weight: 700;
                    line-height: 1.7;
                    white-space: nowrap;
                }
                .raccoon-approval__genmark--del {
                    color: rgb(var(--v-theme-error));
                }
                .raccoon-approval__genmark--keep {
                    color: rgba(var(--v-theme-on-surface), .52);
                }
                .raccoon-approval__actions {
                    display: flex;
                    gap: 8px;
                    margin-top: 12px;
                }
                .raccoon-nums {
                    display: flex;
                    gap: 6px;
                    margin-top: 10px;
                    padding: 16px 2px 14px;
                    border-top: 1px solid rgba(var(--v-theme-on-surface), .09);
                    border-bottom: 1px solid rgba(var(--v-theme-on-surface), .09);
                }
                .raccoon-num { flex: 1; min-width: 0; }
                .raccoon-num__value {
                    font-size: 1.5rem;
                    font-weight: 700;
                    line-height: 1.1;
                    font-variant-numeric: tabular-nums;
                    white-space: nowrap;
                }
                .raccoon-num__value small {
                    font-size: .8rem;
                    font-weight: 600;
                    color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
                    margin-left: 2px;
                }
                .raccoon-num__label {
                    margin-top: 4px;
                    font-size: .72rem;
                    color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
                    white-space: nowrap;
                    overflow: hidden;
                    text-overflow: ellipsis;
                }
                .raccoon-feed-title {
                    margin-top: 18px;
                    font-size: .72rem;
                    font-weight: 600;
                    letter-spacing: 2px;
                    color: rgba(var(--v-theme-on-surface), .42);
                }
                .raccoon-feed__row {
                    display: flex;
                    align-items: baseline;
                    gap: 10px;
                    padding: 10px 0;
                    border-bottom: 1px solid rgba(var(--v-theme-on-surface), .06);
                }
                .raccoon-feed__row:last-child { border-bottom: none; }
                .raccoon-feed__dot {
                    flex: none;
                    width: 7px;
                    height: 7px;
                    border-radius: 50%;
                    position: relative;
                    top: -1px;
                }
                .raccoon-feed__dot--indigo { background: #5B5BD6; }
                .raccoon-feed__dot--green { background: #34C759; }
                .raccoon-feed__dot--pink { background: #FF6482; }
                .raccoon-feed__dot--amber { background: #FF9F0A; }
                .raccoon-feed__dot--red { background: #FF453A; }
                .raccoon-feed__dot--brown { background: #A2845E; }
                .raccoon-feed__dot--gray { background: #98989F; }
                .raccoon-feed__main {
                    flex: 1;
                    min-width: 0;
                    font-size: .86rem;
                    white-space: nowrap;
                    overflow: hidden;
                    text-overflow: ellipsis;
                }
                .raccoon-feed__act { font-weight: 600; }
                .raccoon-feed__detail {
                    color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
                }
                .raccoon-feed__time {
                    flex: none;
                    font-size: .74rem;
                    color: rgba(var(--v-theme-on-surface), .42);
                    font-variant-numeric: tabular-nums;
                }
                .raccoon-about__line {
                    display: flex;
                    gap: 10px;
                    padding: 6px 0;
                    font-size: .8rem;
                    line-height: 1.55;
                    color: rgba(var(--v-theme-on-surface), var(--v-high-emphasis-opacity));
                }
                .raccoon-about__tile {
                    flex: none;
                    width: 22px;
                    height: 22px;
                    border-radius: 7px;
                    background: rgba(91,91,214,.12);
                    color: #5B5BD6;
                    font-size: .72rem;
                    font-weight: 700;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                    margin-top: 1px;
                }
                """


    # ---- 巡逻文案：用户可见处一律中文，不直出英文状态码/开发术语 ----
    _PATROL_LABELS = {
        "full_missing": "文件全缺失",
        "partial_missing": "文件部分缺失",
        "unregistered": "站点显示种子不存在",
        "down": "站点连接异常",
        "tracker_down": "站点连接异常",
        "error": "站点返回错误",
        "account_issue": "账号信息有误（不处理）",
        "unknown": "信息暂不可确认（保留）",
        "dead_site": "站点域名无法解析",
        "crossseeding": "同目录有其他任务正常",
        "duplicate": "内容路径与种子名相同",
        "paused": "暂停任务受到保护",
        "paused_protected": "暂停任务受到保护",
        "orphan_file": "孤儿文件",
        "empty_directory": "空目录",
        "partial_file": "下载中的半成品文件",
        "sidecar_file": "字幕、海报等旁挂文件",
        "protected": "受到保护",
        "sweeper_in_progress": "正在清理中（保留）",
    }
    _PATROL_ACTION_LABELS = {
        "torrent_only": "只删任务",
        "preserve_shared": "保留文件、只删任务",
        "recycle_files": "回收桶后删任务",
        "permanent_delete": "永久删除",
        "delete_empty_dir": "删除空目录",
    }
    _PATROL_STATUS_LABELS = {
        "ready": "扫描完成",
        "fuse_tripped": "候选数量超过每轮上限，本轮已停止执行",
        "blocked_identity": "文件身份信息不完整，本轮已停止执行",
        "blocked_ownership": "文件归属发生变化，本轮已停止执行",
        "unknown_roots": "扫描目录无效或不可读，本轮已停止执行",
        "not_scanned": "尚未扫描",
    }
    # 巡逻条目渲染上限：超出部分只报总数，不把整页撑爆。
    _PATROL_RENDER_LIMIT = 50

    @classmethod
    def _patrol_label(cls, code):
        return cls._PATROL_LABELS.get(code, "其他分类")

    @classmethod
    def _patrol_status_text(cls, status):
        return cls._PATROL_STATUS_LABELS.get(
            status, "状态暂不可确认，本轮已停止执行")

    @staticmethod
    def _gb_text(value):
        try:
            number = float(value or 0)
        except (TypeError, ValueError):
            number = 0.0
        return f"{number / 1e9:.1f} GB"

    @classmethod
    def _patrol_user_text(cls, text):
        """把数据层传来的原因/警告翻成用户能懂的话。

        数据层个别原因仍带英文或开发术语（wanted、passkey、DNS、
        英文保护原因、分类代码）；显示前统一翻译，未知英文代码
        不原样上屏。
        """
        text = str(text or "")
        exact = (
            ("paused torrent is protected",
             "暂停中的任务受到保护，不会清理"),
            ("account/passkey issue is permanently protected",
             "账号或站点密钥（passkey）有问题，此类任务不会清理"),
            ("unknown/down/error/account/paused/sweeper categories "
             "are protected",
             "信息未确认或受到保护的任务不会清理"),
            ("global protected tag: ", "命中保护标记："),
            ("global protected tag:", "命中保护标记："),
            ("wanted 文件", "种子需要的文件"),
            ("wanted", "种子需要的文件"),
        )
        for old, new in exact:
            text = text.replace(old, new)
        # 分类/状态代码逐词翻译，避免英文代码直出。
        codes = dict(cls._PATROL_LABELS)
        codes.update(cls._PATROL_STATUS_LABELS)
        codes.update(cls._PATROL_ACTION_LABELS)
        for code in sorted(codes, key=len, reverse=True):
            text = re.sub(r"\b" + re.escape(code) + r"\b",
                          codes[code], text)
        # passkey / DNS / keep 给中文说明，已带说明的不重复加。
        text = text.replace("站点密钥（passkey）", "\x00A\x00")
        text = re.sub(r"\bpasskey\b", "站点密钥（passkey）", text)
        text = text.replace("\x00A\x00", "站点密钥（passkey）")
        text = text.replace("域名解析（DNS）", "\x00B\x00")
        text = re.sub(r"\bDNS\b", "域名解析（DNS）", text)
        text = text.replace("\x00B\x00", "域名解析（DNS）")
        text = re.sub(r"\bkeep\b", "keep（保留标记）", text)
        return text

    @classmethod
    def _patrol_reason_text(cls, item, selected_action):
        """计划项原因：孤儿原因与已选/默认动作保持一致。"""
        if item.get("category") == "empty_directory":
            return ("扫描范围内确认无任何文件（含隐藏文件）的空目录；"
                    "确认后删除空目录，只能人工确认，永不自动")
        if item.get("category") == "orphan_file":
            action_text = {
                "recycle_files": "确认后先放入回收桶",
                "permanent_delete": "已选永久删除，确认后不可恢复",
                "torrent_only": "确认后只删任务记录、保留文件",
                "preserve_shared": "文件受到保护，确认后只删任务记录",
            }.get(selected_action, "确认后按已选动作处理")
            return ("扫描范围内未发现对应任务，文件身份检查通过；"
                    + action_text)
        return cls._patrol_user_text(item.get("reason") or "")

    def _directory_options(self):
        """Options for the directory selects: the automatic
        choice plus every complete MP directory entry, labeled
        with its name only (feng 2026-11-30: name is enough —
        the paths live in MP's directory settings, not here)."""
        items = [{"title": "自动（推荐）", "value": ""}]
        try:
            entries = self._mp_directory_entries()
        except Exception:
            entries = []
        for entry in entries:
            items.append({
                "title": entry.get("name") or entry.get("key") or "",
                "value": entry["key"],
            })
        return items

    def get_form(self):
        """配置页（v0.9.52 按「一眼清净」A 案思路收拾；v0.9.53 按
        feng 指示去掉顶部当前姿态，v0.9.55 再去掉总开关组——
        设置页不加东西、不与简介页内容重复）：分组依次为基本设置
        → 目录 → 删片联动 → 成人联动删除 → 删除策略；参数紧跟所属功能，
        动作紧跟所属功能；长说明沉到底部备注栏（v0.9.78 起一主题
        一条、带小标题），控件旁不挂说明。成人联动删除组与删除策略组
        各收进单个 VRow（App 渲染器把每个 VRow 各画一个面板）。"""

        def col(content, md=None):
            props = {"cols": 12}
            if md:
                props["md"] = md
            return {"component": "VCol", "props": props, "content": content}

        def row(*cols):
            return {"component": "VRow", "content": list(cols)}

        def sw(model, label, disabled=None):
            props = {"model": model, "label": label}
            if disabled:
                props["disabled"] = disabled
            return {"component": "VSwitch", "props": props}

        def tf(model, label, type_=None, placeholder=None):
            props = {"model": model, "label": label}
            if type_:
                props["type"] = type_
            if placeholder:
                props["placeholder"] = placeholder
            return {"component": "VTextField", "props": props}

        def select(model, label, items):
            return {"component": "VSelect",
                    "props": {"model": model, "label": label,
                              "items": items}}

        def textarea(model, label, placeholder):
            return {"component": "VTextarea",
                    "props": {"model": model, "label": label,
                              "rows": 5, "autoGrow": True,
                              "placeholder": placeholder}}

        def alert(type_, title_, text):
            return row(col([{"component": "VAlert",
                             "props": {"type": type_, "variant": "tonal",
                                       "class": "text-pre-line",
                                       "title": title_, "text": text}}], md=12))

        def title(text):
            return row(col([{"component": "div",
                             "props": {"class": "text-subtitle-1 font-weight-bold"},
                             "text": text}], md=12))

        dir_items = self._directory_options()
        adult_dir_items = ([{"title": "未选择", "value": ""}]
                           + dir_items[1:])
        patrol_action_items = [
            {"title": "只删任务", "value": "torrent_only"},
            {"title": "回收桶后删任务", "value": "recycle_files"},
        ]

        form = {"component": "VForm", "content": [
            # 基本：总开关、通知、试运行。
            title("基本设置"),
            row(col([sw("enabled", "启用插件")], md=3),
                col([sw("notify", "消息通知")], md=3),
                col([sw("dry_run", "试运行（只报告）")], md=3)),
            # 目录：插件管理 MP「设定 - 目录」里的全部条目作通用配对，
            # 这里只指定哪一个条目是成人目录（成人联动删除的入口），
            # 不手填路径。
            title("目录"),
            row(col([{"component": "VSelect",
                      "props": {"model": "adult_directory", "label": "成人目录",
                                "items": adult_dir_items}}], md=4)),
            # 删片联动与清死种：三个联动开关与联动等待同行。
            title("删片联动"),
            row(col([sw("sync_delete_enabled", "删片联动")], md=3),
                col([sw("sweep_enabled", "清死种记录")], md=3),
                col([sw("music_enabled", "音乐删歌联动")], md=3),
                col([tf("delete_delay_minutes", "删片联动等待（分钟）")], md=3)),
            # 成人联动删除：只剩一个开关（App 渲染器把每个 VRow 各画
            # 一个面板，整组只能一行）。刮削已全部清除，本插件只做
            # 删片联动、不刮削不整理。
            title("成人联动删除"),
            row(col([sw("adult_enabled", "成人联动删除")], md=3)),
            # 删除策略：自动删除与联动回收桶两个开关（v0.9.101 起
            # 待删批准搬到简介页顶部的待删清单卡片，设置页不再填码）。
            # 联动回收桶默认关：关时联动删除直接删文件、立即释放
            # 空间，与既有行为一致；开时文件先移回收桶。
            title("删除策略"),
            row(col([sw("auto_delete", "自动删除")], md=3),
                col([sw("linkage_recycle_enabled",
                        "联动删除走回收桶")], md=4)),
            # 巡逻清理：开关按类别独立；部分缺失只报告、重复任务保留
            # 人工处理，两个开关显示为禁用，避免误以为可自动清理。
            title("巡逻清理"),
            row(col([sw("patrol_auto_full_missing", "自动处理文件全缺失")], md=4),
                col([sw("patrol_auto_unregistered", "自动处理站点未注册")], md=4),
                col([sw("patrol_auto_dead_site", "自动处理站点域名失效")], md=4)),
            row(col([sw("patrol_auto_partial_missing",
                        "文件部分缺失（仅报告）", disabled=True)], md=4),
                col([sw("patrol_auto_duplicate",
                        "重复任务（需人工处理）", disabled=True)], md=4)),
            title("默认处理方式"),
            row(col([select("patrol_action_full_missing",
                            "文件全缺失默认动作", patrol_action_items)], md=4),
                col([select("patrol_action_partial_missing",
                            "文件部分缺失默认动作", patrol_action_items)], md=4),
                col([select("patrol_action_unregistered",
                            "站点未注册默认动作", patrol_action_items)], md=4)),
            row(col([select("patrol_action_dead_site",
                            "站点域名失效默认动作", patrol_action_items)], md=4),
                col([select("patrol_action_duplicate",
                            "重复任务默认动作", patrol_action_items)], md=4)),
            title("等待和回收桶"),
            row(col([tf("patrol_wait_unregistered_days",
                        "站点未注册等待（天）", type_="number")], md=4),
                col([tf("patrol_wait_full_missing_days",
                        "文件全缺失等待（天）", type_="number")], md=4),
                col([tf("patrol_recycle_retention_days",
                        "回收桶保留（天）", type_="number")], md=4)),
            row(col([sw("patrol_orphan_scan_enabled",
                        "扫描孤儿文件")], md=4),
                col([tf("patrol_orphan_grace_minutes",
                        "孤儿文件保护期（分钟）", type_="number")], md=4),
                col([tf("patrol_orphan_max_candidates",
                        "孤儿文件每轮上限", type_="number")], md=4)),
            row(col([textarea("patrol_orphan_extra_roots",
                              "额外扫描目录（每行一条）",
                              "每行填一个目录的完整路径；不填则只扫描 "
                              "MP 目录设置中的下载目录。")], md=6),
                col([textarea("patrol_orphan_scan_excludes",
                              "孤儿扫描排除清单（每行一条）",
                              "每行一条：文件名、*.tmp 这类通配写法，"
                              "或目录名；命中的文件不算孤儿。")], md=6)),
            title("站点规则和保护标记"),
            row(col([textarea("patrol_site_rules", "站点规则",
                              "每行一条正则表达式，匹配 tracker 域名"
                              "（例如 tracker.example.com）；行尾加 =天数"
                              "可单独设置等待期；不带 =天数的行表示排除该站点。")], md=12)),
            row(col([tf("patrol_extra_protected_tags", "额外保护标记",
                        placeholder="用逗号分隔")], md=12)),
            # 备注栏沉底（v0.9.78 按 feng 指示结构化：一主题一条、
            # 带小标题，不再把几段话并成一堵墙）：info 讲规则，
            # warning 讲风险与隐私。

            alert("info", "联动等待",
                  "①在媒体库或下载目录删掉一个已配对的文件，另一处对应的文件"
                  "要等满等待时间才删。\n"
                  "②等待期内把文件恢复，待办自动撤销。\n"
                  "③文件身份或状态核对不清时不会自动删。"),
            alert("info", "联动的前提",
                  "①全部 MP 目录条目的联动删除都依赖 MP 本身的整理配置。\n"
                  "②MP 先按目录设置把下载目录的文件整理进媒体库、形成配对，"
                  "浣熊才有可联动的文件。\n"
                  "③MP 没配整理，联动不会生效，简介页状态行会提醒。"),
            alert("warning", "成人目录不要开 MP 刮削",
                  "①MP『设定 - 目录』里的『成人』条目，刮削开关必须保持关闭，"
                  "整理方式保持手动整理。\n"
                  "②本插件只做删片联动、不刮削不整理：成人库里删片，"
                  "下载目录的原件和种子记录同步清掉。\n"
                  "③MP 自带刮削不认番号，开了会生成错误条目、"
                  "把没处理好的条目塞进媒体库。"),
            alert("warning", "删除策略",
                  "①自动删除开启时，到期的联动删除直接执行；关闭时先进待删清单，"
                  "等你批准。\n"
                  "②打开插件简介页，顶部的待删清单卡片逐条列出片名和大小，"
                  "洗版换代条目按 MP 洗版优先级判定删哪一版（输家行标「将删除」），"
                  "看清后点「一键删除」整批执行，或点「取消」整批不删。\n"
                  "③清单在打开页面后有增减的，旧页面上的批准不会生效，"
                  "刷新页面重新查看即可；取消后同类动作 30 天内不再重复进清单。\n"
                  "④试运行开启时不会改动种子或文件，也不会执行待删事项；"
                  "巡逻分类、等待时间和报告保存在插件账本中，重启后继续计时。\n"
                  "⑤「联动删除走回收桶」默认关闭，关闭时联动删除直接删文件、"
                  "立即释放空间；开启后文件先移入所在目录的回收桶，"
                  "按「回收桶保留（天）」到期清理，空间到期才释放。"),
            alert("info", "巡逻处理方式",
                  "①每类自动处理开关默认关闭；文件部分缺失只报告、"
                  "重复任务需人工判断，当前不能自动处理。\n"
                  "②默认动作只能选「只删任务」或「回收桶后删任务」；"
                  "永久删除不能设为默认，只能在人工确认时逐项选择。\n"
                  "③发现共用文件时会保护文件，执行前会再次核对；"
                  "已选动作会在待删计划中逐项显示。"),
            alert("info", "站点规则",
                  "①每行一条规则，用正则表达式匹配 tracker 域名，"
                  "不按站点名称匹配；匹配不区分大小写，"
                  "空行和以 # 开头的行忽略。\n"
                  "②不带 =天数的规则表示排除该站点；"
                  "行尾加 =天数可为该站点单独设置等待期。\n"
                  "③规则无效时相关计划会停止处理，不会跳过规则，"
                  "并提示出错行号。"),
            alert("info", "保护标记",
                  "①额外保护标记用逗号分隔，只能增加保护项，"
                  "不能移除固定的「保种、辅种、勿删、keep（保留标记）」。\n"
                  "②账号或站点密钥（passkey）有问题、暂停中的任务"
                  "也始终受到保护，不会清理。"),
            alert("info", "孤儿文件扫描",
                  "①孤儿文件扫描默认关闭；打开总开关后，"
                  "才扫描 MP 目录设置中的下载目录和你明确添加的扫描目录，"
                  "单个种子的保存路径不会扩大扫描范围。\n"
                  "②新文件默认保护 60 分钟；下载中的半成品文件、"
                  "字幕和海报等旁挂文件不算孤儿，排除清单命中的文件也不算。\n"
                  "③身份信息不完整或候选数量超过上限时整轮停止执行；"
                  "孤儿文件进入待删计划后按计划中显示的已选动作处理，"
                  "硬链接文件会保留。"),
        ]}

        defaults = {
            "enabled": False, "dry_run": True, "auto_delete": False, "notify": True,
            "linkage_recycle_enabled": False,
            "sync_delete_enabled": True, "sweep_enabled": True,
            "delete_delay_minutes": 60,
            "music_enabled": False,
            "adult_directory": "",
            "adult_enabled": False,
            "patrol_auto_full_missing": False,
            "patrol_auto_partial_missing": False,
            "patrol_auto_unregistered": False,
            "patrol_auto_dead_site": False,
            "patrol_auto_duplicate": False,
            "patrol_action_full_missing": "torrent_only",
            "patrol_action_partial_missing": "torrent_only",
            "patrol_action_unregistered": "torrent_only",
            "patrol_action_dead_site": "torrent_only",
            "patrol_action_duplicate": "torrent_only",
            "patrol_wait_unregistered_days": 2,
            "patrol_wait_full_missing_days": 1,
            "patrol_recycle_retention_days": 7,
            "patrol_orphan_grace_minutes": 60,
            "patrol_orphan_max_candidates": 1000,
            "patrol_orphan_scan_enabled": False,
            "patrol_orphan_extra_roots": "",
            "patrol_orphan_scan_excludes": "",
            "patrol_site_rules": "",
            "patrol_extra_protected_tags": "",
        }
        # 平台契约：conf 必须是节点列表——配置弹窗按列表逐项渲染，
        # 返回单个 VForm 字典会被当成键值表遍历，弹窗正文一片空白。
        return [form], defaults

    @staticmethod
    def _pair_on_disk(pair, a, b):
        """A registered pair counts only while both of its files are
        actually on disk （本地实际为准）: the ledger alone would keep
        counting pairs whose files were deleted long ago."""
        if not isinstance(pair, dict):
            return False
        pa, pb = pair.get(a), pair.get(b)
        if not pa or not pb:
            return False
        try:
            return os.path.exists(pa) and os.path.exists(pb)
        except (OSError, ValueError):
            return False

    def _dir_has_video(self, path):
        for _base, _dirs, files in os.walk(path):
            for name in files:
                if os.path.splitext(name)[1].lower() in self._ADULT_VIDEO_EXTS:
                    return True
        return False

    def _adult_library_count(self):
        """Adult headline number = what the library actually holds:
        top-level entries containing at least one video file.
        Disk truth, not ledger history: a ledger is cumulative
        and never gets pruned, so it cannot be the headline."""
        root = getattr(self, "_adult_library_root", "") or ""
        if not root or not os.path.isdir(root):
            return 0
        try:
            names = os.listdir(root)
        except OSError:
            return 0
        count = 0
        for name in names:
            if name.startswith("."):
                continue
            path = os.path.join(root, name)
            if os.path.isdir(path) and self._dir_has_video(path):
                count += 1
        return count

    @staticmethod
    def _feed_when(ts, now_ts):
        lt = time.localtime(ts)
        hm = time.strftime("%H:%M", lt)
        if lt[:3] == time.localtime(now_ts)[:3]:
            return f"今天 {hm}"
        if lt[:3] == time.localtime(now_ts - 86400)[:3]:
            return f"昨天 {hm}"
        return time.strftime("%m-%d %H:%M", lt)

    def _feed_items(self, st, now_ts):
        """最近动态（A 案）：各功能的最新动静合成一条时间河。
        返回 (圆点色, 动作词, 详情, 时间文案) 列表，时间河在前、
        等待类在后，最多 7 行。"""
        timed, waiting = [], []
        for e in reversed(st.get("audit", [])):
            label = {"adult_delete": "成人删片", "music_delete": "删歌联动",
                     "approval_executed": "删片联动"}.get(e.get("action"))
            if label:
                timed.append((e.get("ts", 0), "gray", label,
                              e.get("target") or ""))
                break
        verified = len(st.get("verified_ok", {}))
        if verified:
            for e in reversed(st.get("audit", [])):
                if e.get("action") in ("records_kept", "sweep_verified_ok"):
                    timed.append((e.get("ts", 0), "green", "清死种",
                                  f"校验完好豁免 {verified} 条"))
                    break
        timed.sort(key=lambda x: x[0], reverse=True)
        rows = [(c, a, d, self._feed_when(ts, now_ts))
                for ts, c, a, d in timed[:5]]
        n_waiting = len(st.get("operation_pending", []))
        if n_waiting:
            waiting.append(("amber", "待删除",
                            f"{n_waiting} 项已排队，时间到自动执行", "等待中"))
        tail = st.get("tail_cleanup_pending", [])
        if tail:
            waiting.append(("brown", "尾巴清理",
                            f"{len(tail)} 条记录等待核验", "进行中"))
        return (rows + waiting)[:7]

    def get_page(self) -> Optional[List[dict]]:
        """介绍页（v0.9.51 换装「一眼清净」A 案，feng 选定）：第一行
        一句话报状态（有没有事要他管），一行三个大数字（家底），
        一条最近动态河（各功能最新动静合并），最后三行讲它管什么。
        数字全页只出现一次；配置值不上本页。"""
        st = self._state or {}
        album_map = getattr(self, "_music_album_map", {}) or {}
        base_map = getattr(self, "_music_base_map", {}) or {}
        # 巡逻计划视图提前取一次：状态行与下面的待删计划、人工
        # 复核入口共用同一份，避免状态行报「一切正常」而页面
        # 下方却挂着待人工复核标记。
        plan_view = self._patrol_plan_view() if hasattr(
            self, "_patrol_plan_view") else {}
        patrol_recovery_required = bool(
            isinstance(plan_view, dict)
            and plan_view.get("recovery_required"))

        n_pending = len(st.get("pending_approval", []))
        n_waiting = len(st.get("operation_pending", []))
        # 统计口径（feng 2026-11-29 定）：配对、音乐、成人一律以
        # 本地实际为准——账本里登记过不算数，磁盘上两边文件都
        # 还在的配对、库里实存的条目才算。
        now_ts = time.time()
        # 磁盘实况计数缓存 60 秒（审查 建-6）：全量点算要对上万
        # 个配对逐个查磁盘，每次打开页面都重算一遍是无谓 I/O；
        # 数字口径不变（仍以磁盘实况为准），只是允许一分钟内
        # 读缓存。
        _counts = getattr(self, "_page_counts_cache", None)
        if _counts and now_ts - _counts[0] < 60:
            _, n_links_live, n_albums_live, n_adult_lib = _counts
        else:
            n_links_live = sum(1 for p in st.get("links", {}).values()
                               if self._pair_on_disk(p, "dl", "lib"))
            n_albums_live = sum(1 for p in album_map.values()
                                if self._pair_on_disk(p, "src", "view"))
            n_adult_lib = self._adult_library_count()
            self._page_counts_cache = (
                now_ts, n_links_live, n_albums_live, n_adult_lib)

        # ---- 第一行：状态一句话 ----
        missing_kinds = self._linkage_missing_kinds(n_links_live,
                                                    n_albums_live)
        hero_note = ""
        # 最高优先级（审查 P1-6）：只读冻结与目录校验失败是最严重
        # 的故障，旧状态行完全不查这两项，插件冻死时首页照样可能
        # 显示绿点「一切正常」，用户无从察觉。
        if getattr(self, "_state_conflict", False):
            hero_tone, hero_title = "bad", "状态存档冲突，插件已只读冻结"
            hero_note = ("删除等动作已全部暂停保护数据；"
                         "先不要在别处改动插件数据，重启 MoviePilot 后"
                         "若仍出现，请把这条提示告诉维护者")
        elif getattr(self, "_path_root_errors", False):
            hero_tone, hero_title = "bad", "目录配置未通过安全检查"
            hero_note = ("有目录路径校验没通过，相关功能已暂停；"
                         "去「设定 - 目录」核对所选目录是否还存在、"
                         "路径是否正确，再回设置页重新选一次")
        elif patrol_recovery_required:
            hero_tone, hero_title = "warn", "巡逻执行待人工复核"
            hero_note = ("上次巡逻执行没有完整收尾；看下面的人工复核"
                         "说明，核对无误后点「人工复核恢复」")
        elif n_pending:
            hero_tone, hero_title = "warn", f"有 {n_pending} 项等你批准"
        elif missing_kinds:
            hero_tone = "warn"
            hero_title = f"{'、'.join(missing_kinds)}联动缺 MP 整理配置"
            hero_note = ("联动删除靠 MP 先按「目录」设置把下载目录的"
                         "文件整理进媒体库、形成配对，浣熊才有联动对象；"
                         "先去 MP 配好对应的整理目录，联动才会生效")
        else:
            hero_tone, hero_title = "ok", "一切正常"
        sub_parts = []
        if n_waiting:
            sub_parts.append(f"等联动删除 {n_waiting} 项")
        if hero_note:
            hero_sub = hero_note
        elif hero_tone == "ok":
            hero_sub = "没有需要你处理的事"
        elif sub_parts:
            hero_sub = " · ".join(sub_parts)
        else:
            hero_sub = "详情看下面动态"
        hero = {"component": "div", "props": {"class": "raccoon-hero"},
                "content": [
                    {"component": "span",
                     "props": {"class": f"raccoon-hero__dot raccoon-hero__dot--{hero_tone}"}},
                    {"component": "div", "content": [
                        {"component": "div",
                         "props": {"class": "raccoon-hero__title"}, "text": hero_title},
                        {"component": "div",
                         "props": {"class": "raccoon-hero__sub"}, "text": hero_sub},
                    ]},
                ]}

        # ---- 第二行：三个大数字（全页只出现一次）----
        def _num(value, label, suffix=""):
            if suffix:
                value_node = {"component": "div",
                              "props": {"class": "raccoon-num__value"},
                              "content": [{"component": "span", "text": value},
                                          {"component": "small", "text": suffix}]}
            else:
                value_node = {"component": "div",
                              "props": {"class": "raccoon-num__value"},
                              "text": value}
            return {"component": "div", "props": {"class": "raccoon-num"},
                    "content": [value_node,
                                {"component": "div",
                                 "props": {"class": "raccoon-num__label"},
                                 "text": label}]}

        nums = {"component": "div", "props": {"class": "raccoon-nums"},
                "content": [
                    _num(f"{n_links_live:,}", "媒体库配对"),
                    _num(f"{n_albums_live:,}", "音乐专辑") if self._music_enabled
                    else _num("—", "音乐 · 未开启"),
                    _num(f"{n_adult_lib:,}", "成人影片", "部") if self._adult_enabled
                    else _num("—", "成人 · 未开启"),
                ]}

        # ---- 第三块：最近动态 ----
        feed_nodes = []
        for color, act, detail, when in self._feed_items(st, now_ts):
            feed_nodes.append(
                {"component": "div", "props": {"class": "raccoon-feed__row"},
                 "content": [
                     {"component": "span",
                      "props": {"class": f"raccoon-feed__dot raccoon-feed__dot--{color}"}},
                     {"component": "div", "props": {"class": "raccoon-feed__main"},
                      "content": [
                          {"component": "span",
                           "props": {"class": "raccoon-feed__act"}, "text": act},
                          {"component": "span",
                           "props": {"class": "raccoon-feed__detail"},
                           "text": f" {detail}" if detail else ""},
                      ]},
                     {"component": "div", "props": {"class": "raccoon-feed__time"},
                      "text": when},
                 ]})
        if not feed_nodes:
            feed_nodes = [{"component": "div",
                           "props": {"class": "raccoon-feed__row"},
                           "content": [
                               {"component": "span",
                                "props": {"class": "raccoon-feed__dot raccoon-feed__dot--gray"}},
                               {"component": "div",
                                "props": {"class": "raccoon-feed__main"},
                                "text": "最近没有动态"},
                           ]}]

        # ---- 第四块：它管什么（三行）----
        about_lines = [
            ("删", "在媒体库里删片删歌，下载目录的原件和种子记录同步清掉，空间真腾出来"),
            ("清", "文件已经没了的死种记录，先校验确认再清掉，不误删还在做种的"),
            ("成", "成人库里删片，下载目录的原件和种子记录同步清掉"),
        ]
        about_nodes = [
            {"component": "div", "props": {"class": "raccoon-about__line"},
             "content": [
                 {"component": "span", "props": {"class": "raccoon-about__tile"},
                  "text": tile},
                 {"component": "div", "text": text},
             ]} for tile, text in about_lines]

        # ---- 待删清单卡片（v0.9.101 起） ----
        # 声明式页面没有可开关的弹窗（全量已装插件里 VDialog 只在
        # 表单里靠 model 翻转用过，get_page 无此机制），故清单与
        # 批准/取消按钮直接长在卡片里：页面打开时算好清单指纹、
        # 随按钮带回，接口复核一致才执行（见 linkage 的
        # _approval_view / api_approve_deletes）。
        # v0.9.107（feng 拍板）：回退到整批「一键删除」+「取消」
        # 两个按钮，不再要求逐条确认——v0.9.103 的「本次不删」
        # 暂缓区、v0.9.105 的逐条「删除新版/删除旧版」按钮全部
        # 下线。洗版换代条目保留新版/旧版双行标签网格作信息
        # 展示，并按洗版判定（v0.9.108 起与 MP 规则组同源打
        # 分，见 releaseinfo.compare_by_rule_group）给输家行
        # 打「将删除」、赢家行打「保留」标记；一键删除时洗版
        # 条目按判定删输家，其余条目照旧删。
        approval_block = None
        if n_pending:
            view = self._approval_view()
            digest = view["confirmation"]

            def _api_btn(text, path, params, variant, color=None):
                props = {"variant": variant}
                if color:
                    props["color"] = color
                return {"component": "VBtn", "props": props, "text": text,
                        "events": {"click": {
                            "api": f"plugin/{self.__class__.__name__}{path}",
                            "method": "post",
                            "params": params}}}

            def _approval_btn(text, path, variant, color=None):
                return _api_btn(text, path, {"confirmation": digest},
                                variant, color)

            def _item_node(it):
                # 身份只靠名称行（类型 · 片名 + 场景标签）认：
                # 完整原始路径不许印上卡片（v0.9.106，feng 定
                # 「类似信息肯定是有问题的，直接删掉」）。体积
                # 洗版条目在网格体积列里；非洗版条目并进名称
                # 行尾一枚简洁计数，不再单开路径行。条目级不给
                # 任何按钮（v0.9.107）：整批只有卡片底部两个
                # 按钮。
                head = [
                    {"component": "div",
                     "props": {"class": "raccoon-approval__name"},
                     "text": f"{it['kind_label']} · {it['name']}"},
                    {"component": "span",
                     "props": {"class": "raccoon-approval__tag"},
                     "text": it["scene"]},
                ]
                gen = it.get("gen")
                if not gen and it["size"]:
                    head.append({"component": "span",
                                 "props": {"class":
                                           "raccoon-approval__size"},
                                 "text": self._gb_text(it['size'])})
                content = [
                    {"component": "div",
                     "props": {"class": "raccoon-approval__itemhead"},
                     "content": head},
                ]
                if gen:
                    # 洗版换代双行标签对比（v0.9.105，v0.9.107
                    # 改判定标记）：新版一行、旧版一行，共用同一
                    # 套列（列头行标明类型），发布名解析出的标签
                    # 按类型落列成 chip——有什么显示什么，缺的类
                    # 留空列、上下不错位，一眼能对着比。体积在
                    # 倒数第二列；最后一列是判定标记（v0.9.107）：
                    # 按 MP 洗版优先级逐维比较的判定结果——赢家
                    # 行标「保留」、输家行标「将删除」，只展示、
                    # 不给操作（删哪一版由判定说了算，一键删除
                    # 时照判定执行）。疑似降级不再单独挂徽片：
                    # 判定标记就是结论，两套标记不许打架。
                    def _gen_cell(chips):
                        return {"component": "div",
                                "props": {"class":
                                          "raccoon-approval__gencell"},
                                "content": [
                                    {"component": "span",
                                     "props": {"class":
                                               "raccoon-approval__chip"},
                                     "text": chip}
                                    for chip in chips if chip]}

                    def _gen_cols_cells(cols):
                        cols = cols or {}
                        return [
                            _gen_cell([cols.get("group")]),
                            _gen_cell([cols.get("source")]),
                            _gen_cell([cols.get("resolution")]),
                            _gen_cell([cols.get("codec"),
                                       cols.get("bitrate")]),
                            _gen_cell(cols.get("features")),
                        ]

                    def _gen_mark(winner_side):
                        if winner_side:
                            return {"component": "span",
                                    "props": {"class":
                                              "raccoon-approval__genmark "
                                              "raccoon-approval__genmark--keep"},
                                    "text": "保留"}
                        return {"component": "span",
                                "props": {"class":
                                          "raccoon-approval__genmark "
                                          "raccoon-approval__genmark--del"},
                                "text": "将删除"}

                    def _gen_row(label, cols, size, winner_side):
                        row = [{"component": "span",
                                "props": {"class":
                                          "raccoon-approval__genlabel"},
                                "text": label}]
                        row += _gen_cols_cells(cols)
                        row.append(
                            {"component": "span",
                             "props": {"class":
                                       "raccoon-approval__gensize"},
                             "text": (f"{size / 1e9:.1f} GB"
                                      if size else "")})
                        row.append(
                            {"component": "div",
                             "props": {"class":
                                       "raccoon-approval__gencell"},
                             "content": [_gen_mark(winner_side)]})
                        return {"component": "div",
                                "props": {"class":
                                          "raccoon-approval__genrow"},
                                "content": row}

                    head_row = [{"component": "span",
                                 "props": {"class":
                                           "raccoon-approval__genlabel"},
                                 "text": ""}]
                    for head in ("制作组", "源", "分辨率", "编码",
                                 "特性"):
                        head_row.append(
                            {"component": "div",
                             "props": {"class":
                                       "raccoon-approval__gencolhead"},
                             "text": head})
                    head_row.append(
                        {"component": "span",
                         "props": {"class":
                                   "raccoon-approval__gencolhead"},
                         "text": "体积"})
                    head_row.append(
                        {"component": "div",
                         "props": {"class":
                                   "raccoon-approval__gencell"},
                         "content": []})
                    content.append(
                        {"component": "div",
                         "props": {"class": "raccoon-approval__genrow"},
                         "content": head_row})
                    verdict = gen.get("verdict") or {}
                    new_wins = verdict.get("winner") != "old"
                    content.append(_gen_row(
                        "新版", gen.get("new_cols"),
                        gen.get("new_size"), new_wins))
                    content.append(_gen_row(
                        "旧版", gen.get("old_cols"),
                        gen.get("old_size"), not new_wins))
                return {"component": "div",
                        "props": {"class": "raccoon-approval__item"},
                        "content": content}

            card_content = []
            if view["count"]:
                card_content += [
                    {"component": "div",
                     "props": {"class": "raccoon-approval__head"},
                     "text": f"待删清单 · {view['count']} 项等你批准"},
                    {"component": "div",
                     "props": {"class": "raccoon-approval__sub"},
                     "text": (f"文件 {view['files']} 个共 "
                              f"{self._gb_text(view['total_size'])} · "
                              f"种子记录 {view['records']} 条 · "
                              "洗版换代条目已按 MP 洗版优先级逐维"
                              "判定：标「将删除」的一版会被删、标"
                              "「保留」的一版留下；点「一键删除」"
                              "整批执行，删了不能恢复；点「取消」"
                              "整批不删")},
                ]
                for it in view["items"]:
                    card_content.append(_item_node(it))
                card_content.append(
                    {"component": "div",
                     "props": {"class": "raccoon-approval__actions"},
                     "content": [
                         _approval_btn("一键删除", "/relay_approve_deletes",
                                       "flat", "error"),
                         _approval_btn("取消", "/relay_reject_deletes",
                                       "tonal"),
                     ]})
            approval_block = {
                "component": "div", "props": {"class": "raccoon-approval"},
                "content": card_content}

        blocks = [hero]
        if approval_block is not None:
            blocks.append(approval_block)
        labels = self._PATROL_LABELS
        patrol_report = self._patrol_public_report() if hasattr(
            self, "_patrol_public_report") else {}
        if isinstance(patrol_report, dict) and patrol_report.get("generated_at"):
            counts = patrol_report.get("counts", {})
            waiting_count = patrol_report.get("waiting", 0)
            count_text = "、".join(f"{self._patrol_label(key)} {value} 项"
                                   for key, value in counts.items()
                                   if key != "waiting") or "没有分类异常"
            if waiting_count:
                count_text += f"；等待中 {waiting_count} 项"
            patrol_content = [
                {"component": "div",
                 "props": {"class": "raccoon-patrol__title"},
                 "text": ("巡逻分类 · 试运行" if patrol_report.get("mode") == "试运行"
                          else "巡逻分类")},
                {"component": "div", "props": {"class": "raccoon-patrol__meta"},
                 "text": count_text},
            ]
            items = patrol_report.get("items", [])
            if items:
                for item in items[:self._PATROL_RENDER_LIMIT]:
                    categories = [self._patrol_label(value)
                                  for value in item.get("categories", [])]
                    detail = "、".join(categories) or "未发现异常"
                    due_values = [value for value in
                                  item.get("waiting_until", {}).values()
                                  if isinstance(value, (int, float))]
                    if due_values:
                        due = min(due_values)
                        detail += f" · 等待至 {time.strftime('%m-%d %H:%M', time.localtime(due))}"
                    patrol_content.append({
                        "component": "div",
                        "props": {"class": "raccoon-patrol__item"},
                        "content": [
                            {"component": "div",
                             "text": f"{item.get('name') or '未知种子'} · {detail}"},
                            {"component": "div",
                             "props": {"class": "raccoon-patrol__meta"},
                             "text": (f"需要的文件 {item.get('wanted_files', 0)} 个，"
                                      f"存在 {item.get('present_files', 0)} 个，"
                                      f"缺失 {item.get('missing_files', 0)} 个，"
                                      f"大小不符 {item.get('size_mismatch_files', 0)} 个")},
                        ]})
                if len(items) > self._PATROL_RENDER_LIMIT:
                    patrol_content.append({
                        "component": "div",
                        "props": {"class": "raccoon-patrol__meta"},
                        "text": (f"共 {len(items)} 项，仅显示前 "
                                 f"{self._PATROL_RENDER_LIMIT} 项")})
            else:
                patrol_content.append({"component": "div",
                                       "props": {"class": "raccoon-patrol__item"},
                                       "text": "本轮没有发现需要关注的种子"})
            blocks.append({"component": "div",
                           "props": {"class": "raccoon-patrol"},
                           "content": patrol_content})
        # 人工复核入口：只有存在未完成执行标记时才出现。按钮
        # events 只在详情页接（配置表单渲染器不接 events，表单
        # 保持纯字段）；点击走 api_patrol_recover_inflight 的
        # confirm=True 人工确认通道，无标记时整块不渲染。
        if patrol_recovery_required:
            blocks.append({"component": "div",
                           "props": {"class": "raccoon-patrol"},
                           "content": [
                {"component": "div",
                 "props": {"class": "raccoon-patrol__title"},
                 "text": "巡逻执行待人工复核"},
                {"component": "div",
                 "props": {"class": "raccoon-patrol__meta"},
                 "text": ("上次巡逻执行没有完整收尾，相关文件和任务的"
                          "状态需要你确认。清除标记前，巡逻执行和回收桶"
                          "到期清理会暂停；请先核对下载器任务与回收桶"
                          "文件，确认已经处理无误后，再点下面按钮清除"
                          "恢复标记。")},
                {"component": "div",
                 "props": {"class": "raccoon-patrol__actions"},
                 "content": [
                     {"component": "VBtn",
                      "props": {"color": "warning", "variant": "flat"},
                      "text": "人工复核恢复",
                      "events": {"click": {"api":
                          f"plugin/{self.__class__.__name__}/relay_patrol_recover_inflight",
                          "method": "post",
                          "params": {"confirm": True}}}}]},
            ]})
        if isinstance(plan_view, dict) and (plan_view.get("items")
                                             or plan_view.get("config_errors")
                                             or (plan_view.get("orphan_summary", {}).get("empty_dir_count", 0))):
            plan_content = [
                {"component": "div", "props": {"class": "raccoon-patrol__title"},
                 "text": ("巡逻计划预览 · 试运行" if plan_view.get("dry_run")
                          else f"待删计划 · {len(plan_view.get('items', []))} 项")},
            ]
            if not plan_view.get("config_valid", True):
                for error in plan_view.get("config_errors", []):
                    line = error.get("line", 0)
                    plan_content.append({"component": "div",
                                         "props": {"class": "raccoon-patrol__item"},
                                         "text": (f"站点规则第 {line} 行有误："
                                                  f"{self._patrol_user_text(error.get('message') or '规则无效')}；"
                                                  "本计划已停止处理")})
            plan_warnings = plan_view.get("warnings", []) or []
            for warning in plan_warnings[:self._PATROL_RENDER_LIMIT]:
                plan_content.append({"component": "div",
                                     "props": {"class": "raccoon-patrol__item"},
                                     "text": (f"{warning.get('name', '巡逻项目')} · "
                                              f"{self._patrol_user_text(warning.get('message') or '本项受到保护，未进入待删计划')}")})
            if len(plan_warnings) > self._PATROL_RENDER_LIMIT:
                plan_content.append({
                    "component": "div",
                    "props": {"class": "raccoon-patrol__meta"},
                    "text": (f"保护提示共 {len(plan_warnings)} 条，"
                             f"仅显示前 {self._PATROL_RENDER_LIMIT} 条")})
            if plan_view.get("config_valid", True):
                impact = plan_view.get("impact", {})
                plan_content.append({
                    "component": "div",
                    "props": {"class": "raccoon-patrol__meta"},
                    "text": (f"种子 {impact.get('torrent_count', 0)} 项 · "
                             f"文件 {impact.get('file_count', 0)} 个 · "
                             f"预计 {self._gb_text(impact.get('expected_bytes', 0))}")})
                orphan_summary = plan_view.get("orphan_summary", {})
                if orphan_summary:
                    plan_content.append({"component": "div",
                                         "props": {"class": "raccoon-patrol__meta"},
                                         "text": (f"孤儿文件 {orphan_summary.get('candidate_count', 0)} 项 · "
                                                  f"空目录 {orphan_summary.get('empty_dir_count', 0)} 个 · "
                                                  f"扫描状态：{self._patrol_status_text(orphan_summary.get('status'))}")})
                    if orphan_summary.get("report_only_count"):
                        plan_content.append({
                            "component": "div",
                            "props": {"class": "raccoon-patrol__meta"},
                            "text": ("下载中的半成品与字幕、海报等旁挂文件 "
                                     f"{orphan_summary.get('report_only_count')} 项，"
                                     "仅列出，不进入待删计划")})
                    # Empty directories are plan items below (manual-only
                    # delete_empty_dir); the summary only reports the count
                    # so each candidate is shown exactly once.
                action_labels = self._PATROL_ACTION_LABELS
                plan_items = plan_view.get("items", []) or []

                def _selected_action(item):
                    # 数据侧提供 selected_action；缺失时回退到当前
                    # 动作、再回退到系统默认动作显示。
                    for key in ("selected_action", "action",
                                "system_default_action"):
                        value = item.get(key)
                        if value in action_labels:
                            return value
                    return "torrent_only"

                has_permanent = any(
                    _selected_action(item) == "permanent_delete"
                    for item in plan_items)
                last_category = None
                for item in plan_items[:self._PATROL_RENDER_LIMIT]:
                    category = self._patrol_label(item.get("category"))
                    if category != last_category:
                        plan_content.append({"component": "div",
                                             "props": {"class": "raccoon-patrol__meta"},
                                             "text": f"分类：{category}"})
                        last_category = category
                    selected = _selected_action(item)
                    default_action = item.get("system_default_action")
                    if default_action not in action_labels:
                        default_action = selected
                    selected_text = action_labels[selected]
                    if selected == "permanent_delete":
                        selected_text += "（不可恢复）"
                    text = (f"{item.get('name') or '未知种子'} · {category} · "
                            f"{self._patrol_reason_text(item, selected)} · "
                            f"已选：{selected_text} · "
                            f"默认：{action_labels[default_action]} · "
                            f"{self._gb_text(item.get('expected_bytes', 0))}")
                    owner_names = item.get("owners") or []
                    if owner_names:
                        text += " · 共用任务：" + "、".join(owner_names)
                    if item.get("warning"):
                        text += " · " + self._patrol_user_text(
                            item.get("warning"))
                    item_content = [{"component": "div", "text": text}]
                    if not plan_view.get("dry_run"):
                        action_buttons = []
                        for action in item.get("available_actions", []):
                            action_name = action_labels.get(action)
                            if not action_name:
                                continue
                            if action == "permanent_delete":
                                action_name += "（不可恢复）"
                            is_selected = action == selected
                            props = {"variant": "flat" if is_selected
                                     else "text"}
                            if action == "permanent_delete":
                                # 永久删除始终警告色；已选时实心强调。
                                props["color"] = "error"
                                if not is_selected:
                                    props["variant"] = "outlined"
                            elif is_selected:
                                props["color"] = "primary"
                            action_buttons.append({
                                "component": "VBtn", "props": props,
                                "text": action_name,
                                "events": {"click": {"api":
                                    f"plugin/{self.__class__.__name__}/relay_patrol_select_action",
                                    "method": "post", "params": {
                                        "item_id": item.get("id"), "action": action,
                                        "confirmation": plan_view.get("confirmation")}}}})
                        item_content.append({"component": "div",
                                             "props": {"class": "raccoon-patrol__actions"},
                                             "content": action_buttons})
                    plan_content.append({"component": "div",
                                         "props": {"class": "raccoon-patrol__item"},
                                         "content": item_content})
                if len(plan_items) > self._PATROL_RENDER_LIMIT:
                    plan_content.append({
                        "component": "div",
                        "props": {"class": "raccoon-patrol__meta"},
                        "text": (f"待删计划共 {len(plan_items)} 项，仅显示前 "
                                 f"{self._PATROL_RENDER_LIMIT} 项；"
                                 "其余项目按各自默认动作处理，"
                                 "确认前请留意总数")})
                if not plan_view.get("dry_run") and plan_items:
                    # 二次确认：含永久删除时确认按钮文案与颜色
                    # 明确区分，避免误点整批执行。
                    confirm_text = ("确认执行计划（含永久删除，不可恢复）"
                                    if has_permanent else "确认执行计划")
                    plan_content.append({"component": "div",
                                         "props": {"class": "raccoon-patrol__actions"},
                                         "content": [
                        {"component": "VBtn",
                         "props": {"color": "error", "variant": "flat"},
                         "text": confirm_text,
                         "events": {"click": {"api":
                             f"plugin/{self.__class__.__name__}/relay_patrol_approve",
                             "method": "post", "params": {
                                 "confirmation": plan_view.get("confirmation")}}}},
                        {"component": "VBtn", "props": {"variant": "tonal"},
                         "text": "取消计划",
                         "events": {"click": {"api":
                             f"plugin/{self.__class__.__name__}/relay_patrol_reject",
                             "method": "post", "params": {
                                 "confirmation": plan_view.get("confirmation")}}}},
                    ]})
            blocks.append({"component": "div",
                           "props": {"class": "raccoon-patrol"},
                           "content": plan_content})
        history = plan_view.get("history", []) if isinstance(plan_view, dict) else []
        if history:
            action_labels = self._PATROL_ACTION_LABELS
            history_content = [{"component": "div",
                                "props": {"class": "raccoon-patrol__title"},
                                "text": "巡逻处理历史"}]
            for entry in reversed(history[-20:]):
                when = entry.get("completed_at")
                time_text = (time.strftime("%m-%d %H:%M", time.localtime(when))
                             if isinstance(when, (int, float)) else "时间未知")
                history_content.append({"component": "div",
                                        "props": {"class": "raccoon-patrol__item"},
                                        "text": (f"{entry.get('name') or '未知种子'} · "
                                                 f"{action_labels.get(entry.get('action'), '处理完成')} · "
                                                 f"{self._gb_text(entry.get('bytes', 0))} · {time_text}")})
            blocks.append({"component": "div",
                           "props": {"class": "raccoon-patrol"},
                           "content": history_content})
        blocks += [nums,
                  {"component": "div", "props": {"class": "raccoon-feed-title"},
                   "text": "最近动态"},
                  {"component": "div", "content": feed_nodes},
                  {"component": "div", "props": {"class": "raccoon-feed-title"},
                   "text": "它管什么"},
                  {"component": "div", "content": about_nodes}]
        return [{"component": "style", "text": self._PAGE_CSS},
                {"component": "div", "props": {"class": "raccoon-page"},
                 "content": blocks}]

