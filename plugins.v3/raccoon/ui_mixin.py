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
        → 删片联动 → 成人整理 → 删除策略；参数紧跟所属功能，
        动作紧跟所属功能；长说明沉到底部备注栏（v0.9.78 起一主题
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
            # 删除策略：只剩自动删除一个开关（v0.9.101 起待删批准
            # 搬到简介页顶部的待删清单卡片，设置页不再填码）。
            title("删除策略"),
            row(col([sw("auto_delete", "自动删除")], md=3),
                col([], md=9)),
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
                  "轮巡顺序：主账号第一，备用账号按行往下。"),
            alert("warning", "账号密码隐私（特别提醒）",
                  "账号和密码明文保存在 MP 的插件配置里，"
                  "能打开 MP 设置页或数据库的人都能看到，"
                  "请不要用与其他服务相同的密码，建议用专门的小号。"),
            alert("warning", "删除策略",
                  "自动删除开启时，到期的联动删除直接执行；关闭时先进待删清单，"
                  "等你批准：打开插件简介页，顶部的待删清单卡片会逐条列出"
                  "片名和大小，洗版换代条目按 MP 洗版优先级判定删哪一版"
                  "（输家行标「将删除」），看清后点「一键删除」整批执行、"
                  "或点「取消」整批不删。"
                  "清单在打开页面后有增减的，旧页面上的批准不会生效，"
                  "刷新页面重新查看即可。取消后，同类动作 30 天内不再重复进清单。"
                  "试运行打开时，所有任务只报告不动手。"),
        ]}

        defaults = {
            "enabled": False, "dry_run": True, "auto_delete": False, "notify": True,
            "sync_delete_enabled": True, "sweep_enabled": True,
            "delete_delay_minutes": 60,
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
        一句话报状态（有没有事要他管），一行三个大数字（家底），
        一条最近动态河（各功能最新动静合并），最后三行讲它管什么。
        数字全页只出现一次；配置值不上本页。"""
        st = self._state or {}
        album_map = getattr(self, "_music_album_map", {}) or {}
        base_map = getattr(self, "_music_base_map", {}) or {}

        n_pending = len(st.get("pending_approval", []))
        n_waiting = (len(st.get("pending_deletes", []))
                     + len(st.get("music_pending", []))
                     + len(st.get("adult_pending", [])))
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
            hero_note = ("删除等动作已全部暂停保护数据；"
                         "先不要在别处改动插件数据，重启 MoviePilot 后"
                         "若仍出现，请把这条提示告诉维护者")
        elif getattr(self, "_path_root_errors", False):
            hero_tone, hero_title = "bad", "目录配置未通过安全检查"
            hero_note = ("有目录路径校验没通过，相关功能已暂停；"
                         "去「设定 - 目录」核对所选目录是否还存在、"
                         "路径是否正确，再回设置页重新选一次")
        elif n_pending:
            hero_tone, hero_title = "warn", f"有 {n_pending} 项等你批准"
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
            ("删", "在飞牛里删片删歌，下载目录的原件和种子记录同步清掉，空间真腾出来"),
            ("清", "文件已经没了的死种记录，先校验确认再清掉，不误删还在做种的"),
            ("成", "成人内容按番号整理入库，海报、简介、演员一次刮齐"),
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
                                 "text": f"{it['size'] / 1e9:.2f} GB"})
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
                              f"{view['total_size'] / 1e9:.2f} GB · "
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

