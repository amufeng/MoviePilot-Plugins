# -*- coding: utf-8 -*-
"""Intro page + settings form rendering (split from __init__.py,
v0.9.69 — pure code motion).

Everything the user sees: the get_page feed (status line, big
numbers, activity river) and the get_form settings sheet, plus the
small node builders and disk-truth counters they use. No state
mutation lives here beyond reading it.
"""
import os
import time
from typing import Any, Dict, List, Optional

from .common import logger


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
                .raccoon-summary {
                    display: grid;
                    grid-template-columns: repeat(4, minmax(0, 1fr));
                    gap: 8px;
                }
                .raccoon-stat {
                    min-width: 0;
                    padding: 10px 12px;
                }
                .raccoon-stat__head {
                    display: flex;
                    align-items: center;
                    gap: 6px;
                    min-width: 0;
                    color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
                    font-size: .75rem;
                    font-weight: 600;
                    line-height: 1.25;
                    overflow: hidden;
                    text-overflow: ellipsis;
                    white-space: nowrap;
                }
                .raccoon-stat__head .v-icon {
                    color: rgb(var(--app-card-accent-rgb));
                }
                .raccoon-stat__value {
                    margin-top: 8px;
                    font-size: 1.25rem;
                    font-weight: 700;
                    line-height: 1;
                    letter-spacing: 0;
                }
                .raccoon-stat__meta {
                    margin-top: 4px;
                    color: rgba(var(--v-theme-on-surface), .56);
                    font-size: .72rem;
                    line-height: 1.25;
                    white-space: nowrap;
                    overflow: hidden;
                    text-overflow: ellipsis;
                }
                .raccoon-section {
                    min-width: 0;
                }
                .raccoon-section-head {
                    display: flex;
                    align-items: center;
                    gap: 8px;
                    min-height: 30px;
                    margin-bottom: 6px;
                }
                .raccoon-section-title {
                    font-size: .95rem;
                    font-weight: 700;
                    letter-spacing: 0;
                }
                .raccoon-table-wrap {
                    /* 只管横向滚动，不自带边框/圆角：分区在渲染器里
                    已有一层面板面，再描一层框就成了框中框。 */
                    overflow-x: auto;
                }
                .raccoon-table {
                    min-width: 560px;
                }
                .raccoon-table table {
                    table-layout: fixed;
                }
                .raccoon-table th:first-child {
                    width: 92px;
                }
                html[data-theme="transparent"] .raccoon-table,
                html[data-theme="transparent"] .raccoon-table .v-table__wrapper,
                html[data-theme="transparent"] .raccoon-table table,
                html[data-theme="transparent"] .raccoon-table tbody tr,
                .v-theme--transparent .raccoon-table,
                .v-theme--transparent .raccoon-table .v-table__wrapper,
                .v-theme--transparent .raccoon-table table,
                .v-theme--transparent .raccoon-table tbody tr {
                    background-color: transparent !important;
                }
                .raccoon-table th {
                    height: 34px !important;
                    padding: 0 8px !important;
                    color: rgba(var(--v-theme-on-surface), .62);
                    font-size: .75rem;
                    font-weight: 600 !important;
                    white-space: nowrap;
                }
                .raccoon-table td {
                    height: 38px !important;
                    padding: 0 8px !important;
                    vertical-align: middle;
                }
                .raccoon-table tbody tr:last-child td {
                    border-bottom: 0 !important;
                }
                .raccoon-time {
                    width: 92px;
                    color: rgba(var(--v-theme-on-surface), .56);
                    font-size: .72rem;
                    white-space: nowrap;
                }
                .raccoon-status-cell {
                    width: 118px;
                }
                .raccoon-cell-main {
                    overflow: hidden;
                    text-overflow: ellipsis;
                    white-space: nowrap;
                    font-weight: 600;
                    line-height: 1.2;
                }
                .raccoon-cell-meta {
                    margin-top: 2px;
                    color: rgba(var(--v-theme-on-surface), .52);
                    font-size: .68rem;
                    line-height: 1.1;
                    overflow: hidden;
                    text-overflow: ellipsis;
                    white-space: nowrap;
                }
                .raccoon-feature {
                    display: flex;
                    align-items: flex-start;
                    gap: 10px;
                    padding: 7px 2px;
                }
                .raccoon-feature__title {
                    font-size: .85rem;
                    font-weight: 600;
                    line-height: 1.3;
                }
                .raccoon-feature__text {
                    margin-top: 2px;
                    color: rgba(var(--v-theme-on-surface), .56);
                    font-size: .75rem;
                    line-height: 1.45;
                }
                @media (max-width: 720px) {
                    .raccoon-page {
                        gap: 10px;
                    }
                    .raccoon-summary {
                        grid-template-columns: repeat(2, minmax(0, 1fr));
                    }
                    .raccoon-stat {
                        padding: 8px 10px;
                    }
                    .raccoon-stat__value {
                        font-size: 1.08rem;
                    }
                    .raccoon-table {
                        min-width: 480px;
                    }
                    .raccoon-table th,
                    .raccoon-table td {
                        padding-left: 6px !important;
                        padding-right: 6px !important;
                    }
                    .raccoon-time {
                        width: 76px;
                    }
                    .raccoon-table th:first-child {
                        width: 76px;
                    }
                    .raccoon-status-cell {
                        width: 100px;
                    }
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

    # 审计动作 → （页面用语， 等级， 图标）；等级决定胶囊颜色：
    # success 绿 / warning 黄 / error 红 / info 蓝 / secondary 灰。
    _AUDIT_META = {
        "transfer_done": ("转种完成", "success", "mdi-check"),
        "transfer_started": ("开始转种", "info", "mdi-play"),
        "transfer_blocked": ("转种没成", "error", "mdi-alert-octagon-outline"),
        "delete_queued": ("等联动删除", "warning", "mdi-clock-outline"),
        "sync_delete_cancelled": ("联动已撤销", "info", "mdi-undo-variant"),
        "sync_delete_obsolete": ("待删项已关闭", "secondary", "mdi-close-circle-outline"),
        "subscription_paused": ("已停订阅", "warning", "mdi-pause-circle-outline"),
        "approval_executed": ("待删已执行", "success", "mdi-check"),
        "approval_rejected": ("待删已放弃", "secondary", "mdi-close"),
        "approval_invalidated": ("批准已失效", "warning", "mdi-alert-outline"),
        "approved_delete_error": ("删除出错", "error", "mdi-alert-octagon-outline"),
        "approved_delete_skipped": ("删除已跳过", "secondary", "mdi-skip-next-outline"),
        "record_removed": ("记录已清", "success", "mdi-check"),
        "records_removed": ("记录已清", "success", "mdi-check"),
        "records_kept": ("记录保留", "info", "mdi-shield-check-outline"),
        "record_remove_unverified": ("未核实保留", "warning", "mdi-alert-outline"),
        "sweep_verified_ok": ("校验完好", "success", "mdi-check"),
        "music_delete": ("删歌已联动", "success", "mdi-check"),
        "music_delete_cancelled": ("联动已撤销", "info", "mdi-undo-variant"),
        "music_delete_obsolete": ("待删项已关闭", "secondary", "mdi-close-circle-outline"),
        "adult_organized": ("已整理", "success", "mdi-check"),
        "adult_scraped": ("已刮削", "info", "mdi-information-outline"),
        "adult_delete": ("删片已联动", "success", "mdi-check"),
        "adult_delete_cancelled": ("联动已撤销", "info", "mdi-undo-variant"),
        "adult_delete_obsolete": ("待删项已关闭", "secondary", "mdi-close-circle-outline"),
    }
    _LEVEL_COLOR = {"success": "success", "warning": "warning", "error": "error",
                    "info": "info", "secondary": "secondary"}

    def _ui_pill(self, level, text, icon=None):
        props = {"size": "x-small", "variant": "tonal",
                 "color": self._LEVEL_COLOR.get(level, "info")}
        if icon:
            props["prepend-icon"] = icon
        return {"component": "VChip", "props": props, "text": text}

    def _ui_stat(self, label, value, meta, color, icon):
        """统计块：小标题（图标+名称）/ 大数字（主题色）/ 一行细分。"""
        return {"component": "div",
                "props": {"class": "raccoon-stat app-card-shell app-card-colorful",
                          "style": f"--app-card-accent-rgb: var(--v-theme-{color});"},
                "content": [
                    {"component": "div", "props": {"class": "raccoon-stat__head"},
                     "content": [
                         {"component": "VIcon",
                          "props": {"size": "x-small", "color": color},
                          "text": icon},
                         {"component": "span", "text": label}]},
                    {"component": "div",
                     "props": {"class": f"raccoon-stat__value text-{color}"},
                     "text": value},
                    {"component": "div", "props": {"class": "raccoon-stat__meta"},
                     "text": meta},
                ]}

    def _ui_section(self, title, icon, chip_text, body):
        head = [
            {"component": "VIcon",
             "props": {"size": "small", "color": "primary"}, "text": icon},
            {"component": "span", "props": {"class": "raccoon-section-title"},
             "text": title},
            {"component": "VSpacer"},
        ]
        if chip_text:
            head.append({"component": "VChip",
                         "props": {"size": "x-small", "variant": "tonal",
                                   "color": "primary"},
                         "text": chip_text})
        return {"component": "div", "props": {"class": "raccoon-section"},
                "content": [
                    {"component": "div",
                     "props": {"class": "raccoon-section-head"}, "content": head},
                    body,
                ]}

    def _ui_table(self, headers, rows):
        """紧凑表格：外层描边圆角框 + VTable(compact)，原生 thead/tbody。"""
        ths = [{"component": "th", "props": {"class": cls}, "text": text}
               for text, cls in headers]
        return {"component": "div", "props": {"class": "raccoon-table-wrap"},
                "content": [
                    {"component": "VTable",
                     "props": {"hover": True, "density": "compact",
                               "class": "raccoon-table"},
                     "content": [
                         {"component": "thead", "content": [
                             {"component": "tr", "content": ths}]},
                         {"component": "tbody", "content": rows},
                     ]}]}

    def _ui_row(self, when, pill, main, meta=None):
        cells = [
            {"component": "td", "props": {"class": "raccoon-time"}, "text": when},
            {"component": "td", "props": {"class": "raccoon-status-cell"},
             "content": [pill]},
            {"component": "td", "content": [
                {"component": "div", "props": {"class": "raccoon-cell-main"},
                 "text": main},
            ] + ([{"component": "div", "props": {"class": "raccoon-cell-meta"},
                   "text": meta}] if meta else [])},
        ]
        return {"component": "tr", "content": cells}

    def _ui_empty_row(self, text):
        return {"component": "tr", "content": [
            {"component": "td", "props": {"class": "raccoon-time"}, "text": ""},
            {"component": "td", "props": {"class": "raccoon-status-cell"},
             "content": [self._ui_pill("secondary", "暂无", "mdi-minus")]},
            {"component": "td", "content": [
                {"component": "div", "props": {"class": "raccoon-cell-meta"},
                 "text": text}]},
        ]}

    def _audit_rows(self, st, actions, limit=5):
        """某组任务最近的审计流水 → 表格行（新在前）。"""
        picked = [e for e in reversed(st.get("audit", []) or [])
                  if e.get("action") in actions][:limit]
        rows = []
        for e in picked:
            label, level, icon = self._AUDIT_META.get(
                e.get("action"), (e.get("action", ""), "info", "mdi-information-outline"))
            when = time.strftime("%m-%d %H:%M", time.localtime(e.get("ts", 0)))
            rows.append(self._ui_row(when, self._ui_pill(level, label, icon),
                                     e.get("target", ""), e.get("evidence", "")))
        return rows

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
        设置页不加东西、不与简介页内容重复）：分组回到基本设置
        → 转种 → 删片联动 → 成人 → 删除策略；参数紧跟所属功能，
        动作与确认码相邻；长说明沉到底部备注栏（v0.9.78 起一主题
        一条、带小标题），控件旁不挂说明。成人组与删除策略组各收进单个
        VRow（App 渲染器把每个 VRow 各画一个面板）。"""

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

        def btn(text, path, params=None):
            event = {"api": f"plugin/{self.__class__.__name__}{path}",
                     "method": "post"}
            if params is not None:
                event["params"] = params
            return {"component": "VBtn",
                    "props": {"variant": "tonal", "block": True},
                    "text": text,
                    "events": {"click": event}}

        def alert(type_, title_, text):
            return row(col([{"component": "VAlert",
                             "props": {"type": type_, "variant": "tonal",
                                       "title": title_, "text": text}}], md=12))

        def title(text):
            return row(col([{"component": "div",
                             "props": {"class": "text-subtitle-1 font-weight-bold"},
                             "text": text}], md=12))

        dir_items = self._directory_options()
        adult_dir_items = ([{"title": "未选择", "value": ""}]
                           + dir_items[1:])

        # 轮巡备用账号行（v0.9.86）：已保存配置里有几行就渲染
        # 几行；一行都没有时先给一行空白行（App 端没有按钮也
        # 能填）。每行右边一个删除按钮，组尾一个「＋ 添加
        # 账号」按钮——按钮直接改保存的配置，重新打开设置页
        # 就能看到新行。
        try:
            _saved_config = self.get_config() or {}
        except Exception:
            _saved_config = {}
        # 账号行只认 _adult_account_rows 这一份读取规则
        # （审查 建-3）：页面显示的行就是参与轮巡的行。
        _acc_rows = self._adult_account_rows(_saved_config)
        _adult_cols = [
            col([sw("adult_enabled", "成人整理")], md=3),
            col([sw("adult_run_once", "立即整理一次")], md=3),
            col([], md=6),
            col([tf("adult_javdb_user", "JavDB 账号")], md=6),
            col([tf("adult_javdb_password", "JavDB 密码",
                    type_="password")], md=6),
        ]
        for _i, (_u, _p) in enumerate(_acc_rows or [("", "")]):
            _adult_cols.append(col(
                [tf(f"adult_acc_user_{_i}", f"备用账号 {_i + 1}")], md=5))
            _adult_cols.append(col(
                [tf(f"adult_acc_pass_{_i}", "备用密码",
                    type_="password")], md=5))
            if _i < len(_acc_rows):
                _adult_cols.append(col(
                    [btn("删除", "/account_remove", {"index": _i})], md=2))
        _adult_cols.append(col([btn("＋ 添加账号", "/account_add")], md=6))

        form = {"component": "VForm", "content": [
            # 基本：总开关、通知、试运行。
            title("基本设置"),
            row(col([sw("enabled", "启用插件")], md=3),
                col([sw("notify", "消息通知")], md=3),
                col([sw("dry_run", "试运行（只报告）")], md=3)),
            # 目录：视频/音乐/成人三个目录从 MP「设定 - 目录」的
            # 条目里下拉选择，一排三个（v0.9.80 起，v0.9.83 feng
            # 指示三目录同排），不手填路径。
            title("目录"),
            row(col([{"component": "VSelect",
                      "props": {"model": "video_directory", "label": "视频目录",
                                "items": dir_items}}], md=4),
                col([{"component": "VSelect",
                      "props": {"model": "music_directory", "label": "音乐目录",
                                "items": dir_items}}], md=4),
                col([{"component": "VSelect",
                      "props": {"model": "adult_directory", "label": "成人目录",
                                "items": adult_dir_items}}], md=4)),
            # 转种：开关、转种时机与 qB 种子备份目录同行（目录
            # 可配是审查 P1-3：其他部署 qB 的 BT_backup 不在容器
            # 根目录时，转种要能指到实际路径）。
            title("转种"),
            row(col([sw("transfer_enabled", "自动转种")], md=3),
                col([sw("transfer_run_once", "立即转种一次")], md=3),
                col([{"component": "VSelect",
                      "props": {"model": "transfer_mode", "label": "转种时机",
                                "items": [
                                    {"title": "立即转移（随时）", "value": "now"},
                                    {"title": "每天一次", "value": "daily"},
                                    {"title": "每周一", "value": "weekly"},
                                ]}}], md=3),
                col([tf("bt_backup_path", "qB 种子备份目录")], md=3)),
            # 删片联动与清死种：三个联动开关与联动等待同行。
            title("删片联动"),
            row(col([sw("sync_delete_enabled", "删片联动")], md=3),
                col([sw("sweep_enabled", "清死种记录")], md=3),
                col([sw("music_enabled", "音乐删歌联动")], md=3),
                col([tf("delete_delay_minutes", "删片联动等待（分钟）")], md=3)),
            # 成人整理：全部成人控件收进同一个 VRow（App 渲染器把每个
            # VRow 各画一个面板，整组只能一行、扁平 VCol 自然换行）。
            title("成人整理"),
            row(*_adult_cols),
            # 删除策略：自动删除在前，执行/放弃各自与确认码同行，
            # 整组一个 VRow。
            title("删除策略"),
            row(col([sw("auto_delete", "自动删除")], md=3),
                col([], md=9),
                col([sw("approve_deletes_once", "执行待删清单",
                        disabled="{{ auto_delete }}")], md=4),
                col([tf("approve_confirmation", "待删清单确认码")], md=8),
                col([sw("reject_deletes_once", "放弃待删清单",
                        disabled="{{ auto_delete }}")], md=4),
                col([tf("reject_confirmation", "驳回确认码")], md=8)),
            # 备注栏沉底（v0.9.78 按 feng 指示结构化：一主题一条、
            # 带小标题，不再把几段话并成一堵墙）：info 讲规则，
            # warning 讲风险与隐私。

            alert("info", "联动等待",
                  "在媒体库或下载目录删掉一个已配对的文件，另一处对应的文件"
                  "要等满等待时间才删；等待期内把文件恢复，待办自动撤销；"
                  "文件身份或状态核对不清时不会自动删。"),
            alert("info", "联动的前提",
                  "视频与音乐的联动删除依赖 MP 本身的整理配置：MP 先按目录设置"
                  "把下载目录的文件整理进媒体库、形成配对，浣熊才有可联动的文件；"
                  "MP 没配整理，联动不会生效，简介页状态行会提醒。"),
            alert("info", "刮削方式与多账号轮巡",
                  "插件拿账号密码直连 JavDB 官方接口（走 MP 的网络代理），"
                  "中文标题、中文简介由插件自己去 javtxt 取，"
                  "不用部署任何服务。可以填多个账号轮巡："
                  "一部片子的查询固定用一个账号，下一部换下一个；"
                  "请求间隔、每部间隔、连续失败冷却都按账号单独算，"
                  "账号越多整体越快，单个账号的节奏不会变快。"
                  "某个账号连续失败只冷却它自己，其余账号继续；"
                  "JavDB 明确限流时全体暂停。同一账号在别处登录"
                  "会把插件这边顶下线。"),
            alert("warning", "成人目录不要开 MP 刮削",
                  "MP『设定 - 目录』里的『成人』条目，刮削开关必须保持关闭，"
                  "整理方式保持手动整理：成人片的刮削由浣熊自己做"
                  "（按番号查 JavDB 等来源、写好本地数据再入库），"
                  "MP 自带刮削不认番号，开了会抢先乱刮、"
                  "把没处理好的条目塞进媒体库。"),
            alert("info", "字段填法",
                  "主账号填 JavDB 账号和密码；备用账号一行一个，"
                  "点『＋ 添加账号』往下加行（重新打开设置页后填写），"
                  "每行右边有删除按钮。备用账号可以留空不用。"
                  "轮巡顺序：主账号第一，备用账号按行往下。"
                  "「qB 种子备份目录」是 qBittorrent 存放种子文件的"
                  "BT_backup 目录，转种时去那里取种子文件，"
                  "默认 /BT_backup；qB 的实际目录与默认不一致时，"
                  "改成实际路径。"),
            alert("warning", "账号密码隐私（特别提醒）",
                  "账号和密码明文保存在 MP 的插件配置里，"
                  "能打开 MP 设置页或数据库的人都能看到，"
                  "请不要用与其他服务相同的密码，建议用专门的小号。"),
            alert("warning", "删除策略与确认码",
                  "自动删除开启时，到期的联动删除直接执行；关闭时先进待删清单，"
                  "等你批准。确认码是当前待删清单的指纹，随「待删清单」通知一起发给你："
                  "把码原样填进对应栏，再打开执行或放弃开关保存即可，"
                  "执行和放弃用同一个码；清单只要有增减，旧码立刻失效、什么都不会执行，"
                  "新通知会带新码。放弃后，同类动作 30 天内不再重复进清单。"
                  "试运行打开时，所有任务只报告不动手。"),
        ]}

        defaults = {
            "enabled": False, "dry_run": True, "auto_delete": False, "notify": True,
            "transfer_enabled": True, "sync_delete_enabled": True, "sweep_enabled": True,
            "delete_delay_minutes": 60,
            "approve_deletes_once": False, "approve_confirmation": "",
            "reject_deletes_once": False, "reject_confirmation": "",
            "transfer_mode": "now", "transfer_run_once": False,
            "bt_backup_path": "/BT_backup",
            "video_directory": "", "music_directory": "",
            "music_enabled": False,
            "adult_directory": "",
            "adult_enabled": False, "adult_run_once": False,
            "adult_javdb_user": "", "adult_javdb_password": "",
        }
        for _i, (_u, _p) in enumerate(_acc_rows):
            defaults[f"adult_acc_user_{_i}"] = _u
            defaults[f"adult_acc_pass_{_i}"] = _p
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

    @staticmethod
    def _dir_has_files(path):
        if not path:
            return False
        # 两个调用点（动态河与首页计数）问的都是同一件事：这个失败
        # 条目在下载目录里是否还有东西。条目本身是单个文件时同样
        # 算「有」——只认目录会让单文件条目的整理失败永远不被
        # 计数、无声消失（审查 P1-6）。
        if os.path.isfile(path):
            return True
        if not os.path.isdir(path):
            return False
        for _base, _dirs, files in os.walk(path):
            if files:
                return True
        return False

    def _dir_has_video(self, path):
        for _base, _dirs, files in os.walk(path):
            for name in files:
                if os.path.splitext(name)[1].lower() in self._ADULT_VIDEO_EXTS:
                    return True
        return False

    def _adult_library_count(self):
        """Adult headline number = what the library actually holds:
        top-level entries containing at least one video file. The
        adult_done ledger is cumulative history in mixed-era keys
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
        done = [v for v in st.get("done_transfers", {}).values()
                if isinstance(v, dict) and v.get("ts")]
        if done:
            latest_day = time.localtime(max(v["ts"] for v in done))[:3]
            batch = sorted((v for v in done
                            if time.localtime(v["ts"])[:3] == latest_day),
                           key=lambda v: v["ts"])
            head = batch[-1]
            detail = (head.get("title") or "（未命名）") if len(batch) == 1 \
                else f"{head.get('title') or '（未命名）'} 等 {len(batch)} 个"
            timed.append((head["ts"], "indigo", "转种完成", detail))
        recent = sorted((r for r in (st.get("adult_recent") or []) if r.get("ts")),
                        key=lambda r: r["ts"], reverse=True)
        if recent:
            r0 = recent[0]
            timed.append((r0["ts"], "pink", "成人整理",
                          r0.get("code") or r0.get("name", "")))
            if len(recent) > 1:
                r1 = recent[1]
                timed.append((r1["ts"], "pink", "成人整理",
                              f"{r1.get('code') or r1.get('name', '')} 等 {len(recent) - 1} 部"))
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
        n_waiting = (len(st.get("pending_deletes", []))
                     + len(st.get("music_pending", []))
                     + len(st.get("adult_pending", [])))
        if n_waiting:
            waiting.append(("amber", "待删除",
                            f"{n_waiting} 项已排队，时间到自动执行", "等待中"))
        for v in list(st.get("transfer_blocked", {}).values())[:1]:
            waiting.append(("red", "转种受阻",
                            f"{v.get('title') or ''} 文件只有 {v.get('present')}/{v.get('total')} 个完整",
                            "已停下"))
        dl_root = getattr(self, "_adult_download_root", "") or ""
        for name in st.get("adult_failed", {}):
            if self._dir_has_files(os.path.join(dl_root, name)):
                reason = st["adult_failed"][name]
                if isinstance(reason, dict):
                    reason = reason.get("reason", "")
                waiting.append(("red", "没整理成", f"{name} · {reason}", "待重试"))
                break
        tail = st.get("tail_cleanup_pending", [])
        if tail:
            waiting.append(("brown", "尾巴清理",
                            f"{len(tail)} 条记录等待核验", "进行中"))
        return (rows + waiting)[:7]

    def get_page(self) -> Optional[List[dict]]:
        """介绍页（v0.9.51 换装「一眼清净」A 案，feng 选定）：第一行
        一句话报状态（有没有事要他管），一行四个大数字（家底），
        一条最近动态河（各功能最新动静合并），最后三行讲它管什么。
        数字全页只出现一次；配置值不上本页。"""
        st = self._state or {}
        album_map = getattr(self, "_music_album_map", {}) or {}
        base_map = getattr(self, "_music_base_map", {}) or {}

        n_ops = len(st.get("transfer_ops", {}))
        n_blocked = len(st.get("transfer_blocked", {}))
        n_pending = len(st.get("pending_approval", []))
        n_waiting = (len(st.get("pending_deletes", []))
                     + len(st.get("music_pending", []))
                     + len(st.get("adult_pending", [])))
        # 统计口径（feng 2026-11-29 定）：转种只算最近 7 天；配对、
        # 音乐、成人一律以本地实际为准——账本里登记过不算数，
        # 磁盘上两边文件都还在的配对、库里实存的条目才算。
        now_ts = time.time()
        n_done = sum(
            1 for v in st.get("done_transfers", {}).values()
            if isinstance(v, dict)
            and now_ts - float(v.get("ts") or 0) < 7 * 86400)
        # 磁盘实况计数缓存 60 秒（审查 建-6）：全量点算要对上万
        # 个配对逐个查磁盘，每次打开页面都重算一遍是无谓 I/O；
        # 数字口径不变（仍以磁盘实况为准），只是允许一分钟内
        # 读缓存。
        _counts = getattr(self, "_page_counts_cache", None)
        if _counts and now_ts - _counts[0] < 60:
            _, n_links_live, n_albums_live, n_adult_lib, n_failed = _counts
        else:
            n_links_live = sum(1 for p in st.get("links", {}).values()
                               if self._pair_on_disk(p, "dl", "lib"))
            n_albums_live = sum(1 for p in album_map.values()
                                if self._pair_on_disk(p, "src", "view"))
            n_adult_lib = self._adult_library_count()
            n_failed = sum(
                1 for name in st.get("adult_failed", {})
                if self._dir_has_files(os.path.join(
                    getattr(self, "_adult_download_root", "") or "", name)))
            self._page_counts_cache = (
                now_ts, n_links_live, n_albums_live, n_adult_lib, n_failed)

        # ---- 第一行：状态一句话 ----
        scrape_missing = (self._adult_enabled
                          and not self._adult_scrape_configured())
        missing_kinds = self._linkage_missing_kinds(n_links_live,
                                                    n_albums_live)
        hero_note = ""
        # 最高优先级（审查 P1-6）：只读冻结与目录校验失败是最严重
        # 的故障，旧状态行完全不查这两项，插件冻死时首页照样可能
        # 显示绿点「一切正常」，用户无从察觉。
        if getattr(self, "_state_conflict", False):
            hero_tone, hero_title = "bad", "状态存档冲突，插件已只读冻结"
            hero_note = ("删除、转种等动作已全部暂停保护数据；"
                         "先不要在别处改动插件数据，重启 MoviePilot 后"
                         "若仍出现，请把这条提示告诉维护者")
        elif getattr(self, "_path_root_errors", False):
            hero_tone, hero_title = "bad", "目录配置未通过安全检查"
            hero_note = ("有目录路径校验没通过，相关功能已暂停；"
                         "去「设定 - 目录」核对所选目录是否还存在、"
                         "路径是否正确，再回设置页重新选一次")
        elif n_pending:
            hero_tone, hero_title = "warn", f"有 {n_pending} 项等你批准"
        elif n_blocked:
            hero_tone, hero_title = "bad", f"有 {n_blocked} 个转种受阻"
        elif n_failed:
            hero_tone, hero_title = "warn", f"有 {n_failed} 部没整理成"
        elif missing_kinds:
            hero_tone = "warn"
            hero_title = f"{'、'.join(missing_kinds)}联动缺 MP 整理配置"
            hero_note = ("联动删除靠 MP 先按「目录」设置把下载目录的"
                         "文件整理进媒体库、形成配对，浣熊才有联动对象；"
                         "先去 MP 配好对应的整理目录，联动才会生效")
        elif scrape_missing:
            hero_tone, hero_title = "warn", "成人刮削还没配置"
        else:
            hero_tone, hero_title = "ok", "一切正常"
        sub_parts = []
        if n_waiting:
            sub_parts.append(f"等联动删除 {n_waiting} 项")
        if n_ops:
            sub_parts.append(f"转种进行中 {n_ops} 个")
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

        # ---- 第二行：四个大数字（全页只出现一次）----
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
                    _num(f"{n_done:,}", "转种 · 近 7 天") if self._transfer_enabled
                    else _num("—", "转种 · 未开启"),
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
            ("转", "qB 下完自动转 TR 做种，逐个文件核对，缺一个都不转"),
            ("删", "在飞牛里删片删歌，下载目录的原件和种子记录同步清掉，空间真腾出来"),
            ("成", "成人内容按番号整理入库，海报、简介、演员一次刮齐"),
        ]
        about_nodes = [
            {"component": "div", "props": {"class": "raccoon-about__line"},
             "content": [
                 {"component": "span", "props": {"class": "raccoon-about__tile"},
                  "text": tile},
                 {"component": "div", "text": text},
             ]} for tile, text in about_lines]

        blocks = [hero, nums,
                  {"component": "div", "props": {"class": "raccoon-feed-title"},
                   "text": "最近动态"},
                  {"component": "div", "content": feed_nodes},
                  {"component": "div", "props": {"class": "raccoon-feed-title"},
                   "text": "它管什么"},
                  {"component": "div", "content": about_nodes}]
        return [{"component": "style", "text": self._PAGE_CSS},
                {"component": "div", "props": {"class": "raccoon-page"},
                 "content": blocks}]

