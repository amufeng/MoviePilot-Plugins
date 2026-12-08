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

from .javdb import JAVDB_HOSTS

# JavDB 账号须知（feng 2026-12-05 批准原文，四条）：设置页里只
# 出现在底部备注（feng 2026-12-06 定：账号区不再重复挂一份），
# README 里的同名小节是同一份文本的另一处落点——两处共用这一个
# 常量，不许各写一遍、日后也不许改一处漏一处。
JAVDB_ACCOUNT_NOTE = (
    "① 日系线命脉在 JavDB 登录：请用专门的小号，不要用宝贵的主号；"
    "能配两个账号轮巡更好。"
    "② JavDB 会对异常查询节奏限流或临时封号"
    "（2026 年 11 月 29 日曾真实封停约一天）；"
    "插件已按真人节奏限速，但不能保证绝不触发 JavDB 的风控。"
    "③ JavDB 密码以明文保存在 MoviePilot 插件配置里，"
    "请勿与任何重要服务共用同一密码。"
    "④ 账号不可用期间，日系片会暂停入库并自动退避重试——"
    "不会乱刮、不会丢片；国产线与欧美线不受影响。")


class UIMixin:
    _PAGE_CSS = """
                .raccoon-page {
                    display: flex;
                    flex-direction: column;
                    gap: 12px;
                }
                @media (max-width: 720px) {
                    .raccoon-page {
                        gap: 10px;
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
                .raccoon-approval__size {
                    flex: none;
                    font-size: .72rem;
                    color: rgba(var(--v-theme-on-surface), .52);
                    white-space: nowrap;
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
        """Options for the adult directory select: every complete MP
        directory entry, labeled with its name only (feng 2026-11-30:
        name is enough — the paths live in MP's directory settings,
        not here)."""
        items = [{"title": "未选择", "value": ""}]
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
        """配置页：分组依次为基本设置 → 成人整理 → 删除策略；参数
        紧跟所属功能，动作紧跟所属功能；长说明沉到底部备注栏（一
        主题一条、带小标题），控件旁不挂说明。成人组收进单个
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

        def alert(type_, title_, text):
            return row(col([{"component": "VAlert",
                             "props": {"type": type_, "variant": "tonal",
                                       "title": title_, "text": text}}], md=12))

        def title(text):
            return row(col([{"component": "div",
                             "props": {"class": "text-subtitle-1 font-weight-bold"},
                             "text": text}], md=12))

        dir_items = self._directory_options()

        # 账号区（RT44 纯字段 + RT45 单备用）：纯表单字段，
        # 没有按钮。原来的「＋ 添加账号」/「删除」按钮走
        # events 调插件接口改配置，但 MP 的配置弹窗渲染器
        # （FormRender）根本不接 events——表单里的按钮没有
        # 任何点击处理，点了毫无反应（feng 2026-12-06 实
        # 报）。配置弹窗里唯一有效的机制就是字段绑定 + 弹窗
        # 自带的保存。备用账号只留一组（feng 2026-12-06
        # 定）：主账号 → 备用账号 → ThePornDB 令牌，账号区到
        # 此收齐；改备用账号直接改这一组保存，停用就把这一
        # 组清空再保存。令牌紧跟备用账号之后（同一轮定）：
        # 原来夹在主账号与备用账号之间，容易被看成主账号的
        # 附属字段。
        try:
            _saved_config = self.get_config() or {}
        except Exception:
            _saved_config = {}
        # 账号行只认 _adult_account_rows 这一份读取规则
        # （审查 建-3）：页面显示的备用账号就是参与轮巡的。
        _acc_rows = self._adult_account_rows(_saved_config)
        _adult_cols = [
            col([sw("adult_enabled", "成人整理")], md=3),
            col([sw("adult_run_once", "立即整理一次")], md=3),
            col([], md=6),
            col([tf("adult_javdb_user", "JavDB 账号")], md=6),
            col([tf("adult_javdb_password", "JavDB 密码",
                    type_="password")], md=6),
            col([tf("adult_acc_user_0", "备用账号")], md=6),
            col([tf("adult_acc_pass_0", "备用密码",
                    type_="password")], md=6),
            col([tf("adult_tpdb_token", "ThePornDB 令牌（备用源，可选）",
                    type_="password")], md=6),
            col([tf("adult_domestic_prefixes", "国产前缀补充（逗号分隔，可选）",
                    placeholder="内置 MD、MDX、MDS、MK；新国产厂牌的前缀写这里")], md=6),
            col([tf("adult_amateur_prefixes", "素人前缀补充（逗号分隔，可选）",
                    placeholder="内置 SIRO、GANA、ARA、MIUM、LUXU；新素人厂牌的前缀写这里")], md=6),
        ]

        form = {"component": "VForm", "content": [
            # 基本：总开关、通知。
            title("基本设置"),
            row(col([sw("enabled", "启用插件")], md=3),
                col([sw("notify", "消息通知")], md=3)),
            # 目录：成人目录从 MP「设定 - 目录」的条目里下拉选择，
            # 不手填路径（v0.9.82 起）。
            title("目录"),
            row(col([{"component": "VSelect",
                      "props": {"model": "adult_directory", "label": "成人目录",
                                "items": dir_items}}], md=4)),
            # 媒体服务器：飞牛 / Emby 二选一（feng 2026-12-05，
            # RT29 起「两者共用」档下线）。Emby 按与插件相同的
            # 路径读成人库（RT51 起无单独路径设置）。
            title("媒体服务器"),
            row(col([{"component": "VSelect",
                      "props": {"model": "media_profile",
                                "label": "读取成人库的前端",
                                "items": [{"title": "飞牛影视", "value": "feiniu"},
                                          {"title": "Emby", "value": "emby"}]}}],
                 md=4)),
            # 成人整理：全部成人控件收进同一个 VRow（App 渲染器把每个
            # VRow 各画一个面板，整组只能一行、扁平 VCol 自然换行）。
            title("成人整理"),
            row(*_adult_cols),
            # 删除策略：只剩自动删除一个开关（v0.9.101 起待删批准
            # 搬到简介页顶部的待删清单卡片，设置页不再填码）。
            title("删除策略"),
            row(col([tf("delete_delay_minutes", "联动删除等待（分钟）")], md=3),
                col([sw("auto_delete", "自动删除")], md=3)),
            # 备注栏沉底（v0.9.78 按 feng 指示结构化：一主题一条、
            # 带小标题，不再把几段话并成一堵墙）：info 讲规则，
            # warning 讲风险与隐私。顺序按主题排（RT45 逐项核对
            # 后定）：先决条件与填法 → 账号风险 → 刮削怎么跑 →
            # 前端怎么读 → 删除怎么联动、怎么批准。

            alert("warning", "成人目录不要开 MP 刮削",
                  "MP『设定 - 目录』里的『成人』条目，刮削开关必须保持关闭，"
                  "整理方式保持手动整理，重命名保持关闭：成人片的刮削由浣熊自己做"
                  "（按番号查 JavDB 等来源、写好本地数据再入库），"
                  "MP 自带刮削不认番号，开了会抢先乱刮、"
                  "把没处理好的条目塞进媒体库；"
                  "重命名开了会和浣熊写进成人库的命名打架。"),
            alert("info", "字段填法",
                  "主账号填 JavDB 账号和密码；备用账号只留一组，"
                  "可以留空不用——换账号直接改备用账号那一组保存，"
                  "停用备用账号就把那一组清空再保存。"
                  "轮巡顺序：主账号第一，备用账号第二。"
                  "ThePornDB 令牌在 theporndb.net 免费申请：填了之后，"
                  "JavDB 没收录的片子会多查一次这个备用源，欧美片也走它；"
                  "留空则备用源关闭。"
                  "国产/素人前缀补充只影响分类：番号提取不看前缀表，"
                  "新厂牌的前缀不在内置表里时，把前缀填进对应一栏"
                  "（逗号分隔），下一轮就按国产或素人查；"
                  "不用填正则，也不用等插件更新。"
                  "没有番号的创作者平台片子（比如 MyFans 单品）不用填表："
                  "文件名是『创作者名+日期+标题』的形状时，"
                  "插件自己去镜像站核对，账号以镜像页写的为准。"),
            alert("warning", "JavDB 账号须知", JAVDB_ACCOUNT_NOTE),
            alert("info", "刮削方式与账号轮巡",
                  f"插件拿账号密码直连 JavDB 官方接口（API 主机按顺序探测："
                  f"{'、'.join(host.split('://', 1)[-1] for host in JAVDB_HOSTS)}；"
                  "走 MP 的网络代理），"
                  "中文标题、中文简介由插件自己去 javtxt 取，"
                  "不用部署任何服务。主账号之外可以再配一个备用账号，"
                  "两个账号轮巡：一部片子的查询固定用一个账号，"
                  "下一部换另一个；请求间隔、每部间隔、连续失败冷却"
                  "都按账号单独算，配了备用账号整体更快，"
                  "单个账号的节奏不会变快。"
                  "某个账号连续失败只冷却它自己，另一个继续；"
                  "JavDB 明确限流时全体暂停。同一账号在别处登录"
                  "会把插件这边顶下线。"),
            alert("info", "飞牛与 Emby",
                  "前端只能二选一：同一棵成人库只按所选前端的命名写，"
                  "不混写两套。飞牛：<视频名>.nfo、<视频名>-poster.jpg 海报、"
                  "<视频名>.jpg 背景。Emby：在此之上另写 movie.nfo，"
                  "海报另以 poster.jpg、folder.jpg 出现，"
                  "背景改用 <视频名>-fanart.jpg 与 backdrop.jpg。"
                  "多分段作品在两个前端都写成剧集形"
                  "（tvshow.nfo 加逐集 NFO）；Emby 侧请把电影库与剧集库"
                  "分开建、路径不要共用。演员头像写的是插件看到的"
                  "成人库绝对路径，Emby 要把成人库挂在同一个路径，"
                  "头像才读得到。"
                  "Emby 侧启用本地 NFO 与本地图片、实时监控或定期扫描。"),
            alert("info", "联动删除",
                  "在成人库或下载目录删掉一个已配对的文件，另一处对应的文件"
                  "要等满等待时间才处理；等待期内把文件恢复，待办自动撤销；"
                  "到期后，自动删除开着就直接删，关着就进待删清单等你批准；"
                  "文件身份或状态核对不清时不会自动删。"),
            alert("warning", "删除策略",
                  "自动删除开启时，到期的联动删除直接执行；关闭时先进待删清单，"
                  "等你批准：打开插件简介页，顶部的待删清单卡片会逐条列出"
                  "片名和大小，看清后点「一键删除」整批执行、"
                  "或点「取消」整批不删。"
                  "清单在打开页面后有增减的，旧页面上的批准不会生效，"
                  "刷新页面重新查看即可。取消后，同类动作 30 天内不再重复进清单。"),
        ]}

        defaults = {
            "enabled": False, "auto_delete": False, "notify": True,
            "delete_delay_minutes": 60,
            "adult_directory": "",
            "media_profile": "feiniu",
            "adult_enabled": False, "adult_run_once": False,
            "adult_javdb_user": "", "adult_javdb_password": "",
            "adult_tpdb_token": "",
            "adult_domestic_prefixes": "", "adult_amateur_prefixes": "",
        }
        _bu, _bp = _acc_rows[0] if _acc_rows else ("", "")
        defaults["adult_acc_user_0"] = _bu
        defaults["adult_acc_pass_0"] = _bp
        # 平台契约：conf 必须是节点列表——配置弹窗按列表逐项渲染，
        # 返回单个 VForm 字典会被当成键值表遍历，弹窗正文一片空白。
        return [form], defaults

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
            label = {"adult_delete": "成人删片",
                     "approval_executed": "待删执行"}.get(e.get("action"))
            if label:
                timed.append((e.get("ts", 0), "gray", label,
                              e.get("target") or ""))
                break
        timed.sort(key=lambda x: x[0], reverse=True)
        rows = [(c, a, d, self._feed_when(ts, now_ts))
                for ts, c, a, d in timed[:5]]
        n_waiting = len(st.get("adult_pending", []))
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
        """介绍页（「一眼清净」A 案）：第一行一句话报状态（有没有
        事要他管），待删清单卡片（有待批准项时才出现），一行大数字
        （家底），一条最近动态河，最后讲它管什么。数字全页只出现
        一次；配置值不上本页。"""
        st = self._state or {}

        n_pending = len(st.get("pending_approval", []))
        n_waiting = len(st.get("adult_pending", []))
        # 统计口径（feng 2026-11-29 定）：成人一律以本地实际为准
        # ——账本里登记过不算数，库里实存的条目才算。
        now_ts = time.time()
        # 磁盘实况计数缓存 60 秒（审查 建-6）：全量点算要对整个成人
        # 库逐个查磁盘，每次打开页面都重算一遍是无谓 I/O；数字口径
        # 不变（仍以磁盘实况为准），只是允许一分钟内读缓存。
        _counts = getattr(self, "_page_counts_cache", None)
        if _counts and now_ts - _counts[0] < 60:
            _, n_adult_lib, n_failed = _counts
        else:
            n_adult_lib = self._adult_library_count()
            n_failed = sum(
                1 for name in st.get("adult_failed", {})
                if self._dir_has_files(os.path.join(
                    getattr(self, "_adult_download_root", "") or "", name)))
            self._page_counts_cache = (now_ts, n_adult_lib, n_failed)

        # ---- 第一行：状态一句话 ----
        scrape_missing = (self._adult_enabled
                          and not self._adult_scrape_configured())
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

        # ---- 第二行：大数字（全页只出现一次）----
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
                               {"component": "div", "props": {"class": "raccoon-feed__main"},
                                "text": "最近没有动态"},
                           ]}]

        # ---- 第四块：它管什么 ----
        about_lines = [
            ("成", "成人内容按番号整理入库，海报、简介、演员一次刮齐"),
            ("删", "成人库或下载目录删掉一侧，另一侧的配对文件和对应种子记录跟着清掉，空间真腾出来"),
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
        # v0.9.107（feng 拍板）：整批「一键删除」+「取消」两个
        # 按钮，不要求逐条确认。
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
                # 「类似信息肯定是有问题的，直接删掉」）。体积并进
                # 名称行尾一枚简洁计数。条目级不给任何按钮
                # （v0.9.107）：整批只有卡片底部两个按钮。
                head = [
                    {"component": "div",
                     "props": {"class": "raccoon-approval__name"},
                     "text": f"{it['kind_label']} · {it['name']}"},
                    {"component": "span",
                     "props": {"class": "raccoon-approval__tag"},
                     "text": it["scene"]},
                ]
                if it["size"]:
                    head.append({"component": "span",
                                 "props": {"class":
                                           "raccoon-approval__size"},
                                 "text": f"{it['size'] / 1e9:.2f} GB"})
                content = [
                    {"component": "div",
                     "props": {"class": "raccoon-approval__itemhead"},
                     "content": head},
                ]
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
                              "点「一键删除」整批执行，删了不能恢复；"
                              "点「取消」整批不删")},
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
