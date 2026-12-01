# -*- coding: utf-8 -*-
"""Adult metadata scraping: JavDB by direct login with
multi-account rotation (v0.9.86 — the self-hosted
service route is retired; javtxt and the actor lookups
live in-plugin since v0.9.85) — behind the per-account
rate gate and circuit breaker, the javtxt Chinese
merge, the AVEntertainments full-record route, local
fallback records and NFO writing (split from
adult_mixin in v0.9.75 — pure code motion).
"""
import json
import os
import time
from pathlib import Path
from .adult import (atomic_write_bytes, fallback_meta_from_name,
                    serialize_nfo)
from .common import (FALLBACK_RETRY_SECONDS, PLOT_RETRY_DELAYS, _PREFETCH_UNSET,
                     _pass_serialized, _state_guard, logger)
from .javdb import (JavDBClient, JavDBError, JavDBOutcomeKind,
                    JavDBProtocolError, JavDBRateLimitError,
                    pick_actor_avatar, pick_actor_id)
from .javtxt import javtxt_lookup
from .metadata import MetadataError, parse_ave_detail
from .safety import SafetyError, validate_path, verify_written_file


class AdultScrapeMixin:
    def _adult_scrape_configured(self):
        """Whether JavDB scraping is configured: at least one
        direct-login account in the rotation pool. The organize
        gate only applies when scraping exists to be resolved."""
        return bool(self._adult_pool())

    # --- JavDB flow control (anti rate-limit / ban protection) ---
    # The account behind the metadata service is a normal user
    # account; bursts are what get such accounts flagged. Three
    # structural guards, all enforced in code rather than by habit:
    _ADULT_API_MIN_INTERVAL = 3.0     # seconds between JavDB-bound requests
    _ADULT_TITLE_MIN_INTERVAL = 5.0  # seconds between title scrapes in a pass
    _ADULT_BREAKER_THRESHOLD = 3      # consecutive failures before cooldown
    _ADULT_BREAKER_COOLDOWN = 7200.0  # seconds the circuit breaker stays open

    def _adult_api_gate(self, key=None):
        """Block until at least _ADULT_API_MIN_INTERVAL seconds have
        passed since the previous JavDB-bound request in the same
        lane, then stamp the time. Every metadata-service call
        (meta / javtxt / actor / filmography) and every direct
        lookup funnels through here, so no caller can burst.
        key=None is the historical single lane (service route,
        javtxt, AVE); a JavDB username keys a per-account lane, so
        accounts in the rotation pool never wait on each other's
        requests — every account keeps its own 3-second spacing
        while the pool as a whole moves faster (v0.9.86)."""
        now = time.time()
        if key is None:
            last = float(getattr(self, "_adult_api_last_at", 0.0) or 0.0)
            wait = self._ADULT_API_MIN_INTERVAL - (now - last)
            if wait > 0:
                time.sleep(wait)
                now = time.time()
            self._adult_api_last_at = now
            return
        last_by = getattr(self, "_adult_api_last_by", None)
        if last_by is None:
            last_by = self._adult_api_last_by = {}
        last = float(last_by.get(key, 0.0) or 0.0)
        wait = self._ADULT_API_MIN_INTERVAL - (now - last)
        if wait > 0:
            time.sleep(wait)
            now = time.time()
        last_by[key] = now

    # --- Direct-login account pool (v0.9.86: multi-account rotation) ---
    # One title's lookups stick to one account; the next title takes
    # the next account. Every flow-control guard (request gate,
    # per-title spacing, failure breaker) is accounted PER ACCOUNT,
    # so adding accounts multiplies throughput without any single
    # account ever moving faster than the single-account discipline
    # that has kept accounts safe since v0.9.43.

    @staticmethod
    def _adult_parse_accounts(raw):
        """Parse the extra accounts: a list of {'user','password'}
        dicts (or pairs) as the settings page stores them, or the
        legacy text form — one account per line,
        'user----password', 'user password' or 'user:password'.
        Blank lines and '#' comments are skipped; an entry that
        does not split into two non-empty parts is ignored."""
        if isinstance(raw, (list, tuple)):
            accounts = []
            for item in raw:
                if isinstance(item, dict):
                    user = str(item.get("user") or "").strip()
                    password = str(item.get("password") or "")
                elif isinstance(item, (list, tuple)) and len(item) == 2:
                    user, password = str(item[0]).strip(), str(item[1])
                else:
                    continue
                if user and password:
                    accounts.append((user, password))
            return accounts
        accounts = []
        for line in str(raw or "").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "----" in line:
                user, _, password = line.partition("----")
            elif ":" in line and not any(ch.isspace() for ch in line):
                user, _, password = line.partition(":")
            else:
                parts = line.split(None, 1)
                if len(parts) != 2:
                    continue
                user, password = parts
            user, password = user.strip(), password.strip()
            if user and password:
                accounts.append((user, password))
        return accounts

    def _adult_pool(self):
        """All direct-login accounts in rotation order: the primary
        account (the JavDB 账号/密码 fields) first, then the extra
        accounts, de-duplicated by username (first wins)."""
        pool = []
        seen = set()
        candidates = [
            (str(getattr(self, "_adult_javdb_user", "") or "").strip(),
             str(getattr(self, "_adult_javdb_password", "") or "")),
        ] + self._adult_parse_accounts(
            getattr(self, "_adult_javdb_accounts", ""))
        for user, password in candidates:
            if user and password and user not in seen:
                seen.add(user)
                pool.append((user, password))
        return pool

    def _adult_user_cooled(self, user):
        until = float((self._state.get("adult_scrape_cooldowns")
                       or {}).get(user, 0) or 0)
        return time.time() < until

    def _adult_peek_user(self):
        """The account the next direct lookup will use, without
        changing any rotation state: the sticky current account
        while it is usable, else the next non-cooling account in
        rotation order. None when no account is configured or all
        are cooling down."""
        pool = self._adult_pool()
        if not pool:
            return None
        users = [user for user, _pw in pool]
        current = getattr(self, "_adult_current_user", None)
        if current in users and not self._adult_user_cooled(current):
            return current
        cursor = int(getattr(self, "_adult_rr_cursor", 0) or 0)
        for step in range(len(users)):
            cand = users[(cursor + step) % len(users)]
            if not self._adult_user_cooled(cand):
                return cand
        return None

    def _adult_pick_user(self):
        """Sticky account selection for one title's lookups: reuse
        the current account while usable, else advance the rotation
        cursor to the next non-cooling account. Raises JavDBError
        when accounts exist but every one is cooling down — a
        transient state that must never be mistaken for a JavDB
        miss. Returns None only when no account is configured."""
        pool = self._adult_pool()
        if not pool:
            return None
        picked = self._adult_peek_user()
        if picked is None:
            raise JavDBError("全部 JavDB 账号都在冷却中")
        users = [user for user, _pw in pool]
        self._adult_current_user = picked
        self._adult_rr_cursor = users.index(picked)
        return picked

    def _adult_rotate_account(self):
        """End the current account's turn: the next title's lookups
        start from the following account in the pool."""
        pool = self._adult_pool()
        current = getattr(self, "_adult_current_user", None)
        if pool and current:
            users = [user for user, _pw in pool]
            if current in users:
                self._adult_rr_cursor = \
                    (users.index(current) + 1) % len(users)
        self._adult_current_user = None

    def _adult_client_for(self, user, password):
        """The cached JavDBClient for one pool account, created on
        first use with that account's own device uuid (the legacy
        global uuid still seeds the primary account). A client
        injected from outside (tests, one-off scripts) is adopted
        for the first account that needs one, mirroring the
        pre-rotation single-client behaviour."""
        clients = getattr(self, "_adult_clients", None)
        if clients is None:
            clients = self._adult_clients = {}
        client = clients.get(user)
        if client is None and not clients \
                and getattr(self, "_adult_client", None) is not None:
            client = self._adult_client
            clients[user] = client
        if client is None:
            uuids = self._state.get("adult_device_uuids") or {}
            device_uuid = uuids.get(user)
            if device_uuid is None and user == str(
                    getattr(self, "_adult_javdb_user", "") or ""):
                device_uuid = self._state.get("adult_device_uuid")
            client = JavDBClient(user, password, self._jdb_request,
                                 proxies=self._jdb_proxies(),
                                 device_uuid=device_uuid)
            hosts = self._state.get("adult_api_hosts") or {}
            cached = hosts.get(user)
            if cached is None and user == str(
                    getattr(self, "_adult_javdb_user", "") or ""):
                legacy_host = self._state.get("adult_api_host")
                if legacy_host:
                    cached = [legacy_host,
                              self._state.get("adult_api_host_ts") or 0]
            if cached:
                try:
                    client._cached_host = cached[0]
                    client._cached_host_at = float(cached[1] or 0)
                except (TypeError, ValueError, IndexError):
                    pass
            clients[user] = client
        else:
            client.set_credentials(user, password)
            client.proxies = self._jdb_proxies()
        return client

    def _adult_direct_client(self):
        """The direct-login client for the current rotation pick,
        created or refreshed from the pool; None when no account
        is configured (and the cached client is dropped, mirroring
        the pre-v0.9.85 inline behaviour)."""
        pool = self._adult_pool()
        if not pool:
            self._adult_client = None
            return None
        user = self._adult_pick_user()
        client = self._adult_client_for(user, dict(pool)[user])
        self._adult_client = client
        return client

    def _adult_scrape(self, code):
        """Lookup a JavDB number; return metadata, None only for valid not-found."""
        client = self._adult_direct_client()
        if client is None:
            with _state_guard(self):
                self._state.pop("adult_api_token", None)
                self._state.pop("adult_scrape_global_retry_at", None)
            return None
        user = getattr(self, "_adult_current_user", None)
        self._adult_api_gate(user)
        # A legacy bearer token must never survive credential removal or a new login.
        with _state_guard(self):
            self._state.pop("adult_api_token", None)
        # 令牌复用 javdb.py 的指纹缓存（第三方审查 重-2）：不再每部
        # 片强制清缓存重登——那是最像异常客户端的流量形状；令牌
        # 失效由指纹变化与 AuthError 时的强制重登处理。
        result = client.search(code)
        # 搜索回来的设备/主机戳是一组相关写，一次锁内写完
        # （审查 P0-1）；搜索本身在锁外。
        with _state_guard(self):
            uuids = self._state.setdefault("adult_device_uuids", {})
            if user:
                uuids[user] = client.device_uuid
            hosts = self._state.setdefault("adult_api_hosts", {})
            if user:
                hosts[user] = [client._cached_host, client._cached_host_at]
            if user and user == str(getattr(self, "_adult_javdb_user", "") or ""):
                # The primary account keeps the legacy single-account
                # state keys, so older state readers stay valid.
                self._state["adult_device_uuid"] = client.device_uuid
                self._state["adult_api_host"] = client._cached_host
                self._state["adult_api_host_ts"] = client._cached_host_at
            self._state.pop("adult_api_token", None)
        self._save_state()
        return result.metadata if result.kind is JavDBOutcomeKind.FOUND else None

    def _adult_borrowed_scrape(self, code):
        """_adult_scrape for one borrowed-cover candidate, under
        the scrape pass's accounting discipline （审计 发现10）.

        The borrowed-cover branch used to call _adult_scrape
        bare: the lookup landed on a rotation account but
        bypassed the pass's four disciplines — the global
        rate-limit pause was never consulted, no title slot was
        waited, successes/failures went unrecorded (so the
        3-failure breaker never saw them), the rotation cursor
        never advanced (up to five candidates could pile onto
        one account), and a JavDBRateLimitError was swallowed
        by the caller's blanket except, so an IP-wide limit
        paused nothing. This wrapper wires the same four
        disciplines the pass loop runs per title into the
        branch's call site (the branch is NOT the pass: no
        per-title failed-entry bookkeeping — candidate codes
        are other titles, not ledger entries). Returns the
        metadata dict, or None when the title is a valid miss
        or the lookup could not run (global pause in effect,
        every account cooling, lookup failed) — the caller
        treats all of those as "no jacket from JavDB for this
        candidate" and moves on, exactly like the old bare call.
        """
        if time.time() < float(
                self._state.get("adult_scrape_global_retry_at", 0) or 0):
            return None
        user = self._adult_peek_user()
        if user is None:
            # No account configured, or every account cooling:
            # not a failure of any account — stay silent, like
            # the pass stopping quietly on the same condition.
            return None
        self._adult_wait_title_slot(user)
        served_by = user
        # Commit the peeked account as this lookup's account, so
        # the scrape sticks to it and the rotation below advances
        # from it (peek alone never moves the cursor) — the pass
        # loop commits its peek the same way.
        self._adult_current_user = user
        try:
            meta = self._adult_scrape(code)
        except JavDBRateLimitError as exc:
            # Same handling as the pass: an explicit JavDB limit
            # may be IP-wide, so it pauses scraping globally and
            # is never just swallowed. No failure note and no
            # rotation — the pass breaks before both, too.
            retry_after = max(float(exc.retry_after or 300), 60)
            retry_at = time.time() + retry_after
            with _state_guard(self):
                self._state["adult_scrape_global_retry_at"] = retry_at
            self._notify(
                "浣熊 · JavDB 限流",
                f"JavDB 请求受限，将在约 {int(retry_after)} 秒后重试。")
            self._save_state()
            return None
        except Exception as exc:
            self._adult_note_scrape_failure(served_by)
            self._adult_rotate_account()
            self._save_state()
            logger.warning(
                f"浣熊 借封面刮削失败 {code}: {type(exc).__name__}")
            return None
        # A valid miss (meta None) still counts as served: the
        # pass notes success for the fallback outcome a miss
        # leads to, and the account did nothing wrong.
        self._adult_note_scrape_success(served_by)
        self._adult_rotate_account()
        self._save_state()
        return meta

    def _javtxt_fetch(self, url):
        """One javtxt page fetch through the MP proxy; returns
        (status, text) and lets transport errors raise — the
        lookup treats a raise as a source error, never a miss."""
        response = self._jdb_request(
            "GET", url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                                   "Chrome/126.0 Safari/537.36",
                     "Accept-Language": "zh-CN,zh;q=0.9,ja;q=0.8"},
            proxies=self._jdb_proxies(), timeout=25)
        return int(response.status_code), str(response.text or "")

    def _adult_javtxt(self, code):
        """Chinese title/plot lookup from the javtxt source.

        Returns (status, payload): "ok" with the parsed fields,
        "miss" when the source was read but does not index the
        number, "error" when the source itself failed, and
        "unavailable" when no scraping account is configured at
        all. The lookup runs in-plugin (v0.9.85 — javtxt.py is a
        port of the retired service implementation). Never
        raises: a javtxt failure must not sink an otherwise good
        JavDB scrape — the caller schedules a plot retry instead.
        """
        if not self._adult_pool():
            return "unavailable", None
        self._adult_api_gate()
        try:
            result = javtxt_lookup(code, self._javtxt_fetch)
        except Exception:
            return "error", None
        if result.get("status") == "ok":
            return "ok", result
        if result.get("status") == "miss":
            return "miss", None
        return "error", None

    @staticmethod
    def _adult_merge_javtxt(meta, payload):
        """Merge javtxt fields into a normalized JavDB meta dict."""
        if payload.get("title_zh"):
            meta["title_zh"] = str(payload["title_zh"]).strip()
        plot_zh = str(payload.get("plot_zh") or "").strip()
        plot_jp = str(payload.get("plot_jp") or "").strip()
        # A very short Chinese plot next to a full Japanese one is
        # the site's placeholder line, not a synopsis (AVHelper's
        # rule); fall back to the Japanese text in that case.
        if plot_zh and len(plot_zh) < 30 and plot_jp:
            plot_zh = ""
        if plot_zh or plot_jp:
            meta["plot"] = plot_zh or plot_jp
        if not meta.get("actors") and payload.get("actors"):
            meta["actors"] = [str(name).strip() for name in payload["actors"]
                              if str(name).strip()]
        return meta

    def _jdb_proxies(self):
        # 插件不设自己的刮削代理（v0.9.16 feng 指示删除该字段），但要
        # 用 MP 自带的网络代理：JavDB 官方接口从容器直连不通（2026-11-30
        # 直登实测三部全败 JavDBNetworkError，feng 指出须走 MP 代理），
        # 与 DMM 图床同一条路（_dmm_proxies）。顺序：MP 全局代理
        # （settings.PROXY）→ 环境变量 HTTPS_PROXY → 直连。
        try:
            from app.core.config import settings

            proxies = getattr(settings, "PROXY", None)
            if proxies:
                return proxies
        except Exception:
            pass
        env_proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
        return {"http": env_proxy, "https": env_proxy} if env_proxy else None

    def _jdb_request(self, method, url, **kwargs):
        import requests
        return requests.request(method, url, **kwargs)

    def _adult_ave_index(self):
        """The bundled AVEntertainments code → product-id index.

        The retailer's own search sits behind a bot wall, so the
        mapping was built offline (Common Crawl captures of detail
        pages plus a sequential scan of the retailer's numbering,
        2026-11-29) and ships as assets/ave_index.json. Loaded once
        and cached on the instance; a missing or unreadable file
        simply means an empty index.
        """
        cached = getattr(self, "_ave_index_cache", None)
        if cached is not None:
            return cached
        index = {}
        try:
            raw = json.loads(
                (Path(__file__).parent / "assets" / "ave_index.json")
                .read_text(encoding="utf-8"))
            index = {str(key).upper(): int(value)
                     for key, value in raw.items()}
        except Exception:
            index = {}
        self._ave_index_cache = index
        return index

    def _adult_ave_pro_seeded(self, code):
        """The state-seeded AVEntertainments product id, or None.

        State key adult_ave_pro holds ids recorded at runtime
        (discovered or hand-seeded). A non-numeric or zero value
        counts as absent.
        """
        mapping = self._state.get("adult_ave_pro") or {}
        try:
            seeded = int(mapping.get(str(code).upper()) or 0)
        except (TypeError, ValueError):
            seeded = 0
        return seeded or None

    def _adult_ave_pro_candidates(self, code):
        """Every known product-id candidate for a number, best first.

        The state seed leads (it is the freshest record); the
        bundled offline index follows as a distinct second
        candidate. Until v0.9.116 the seed shadowed the index
        unconditionally, so one stale or mistyped seed disabled
        the AVE route for that number forever — the detail page's
        own code check is the hard fact, so a wrong candidate can
        only be rejected once more, never mis-accepted (audit
        finding 13).
        """
        candidates = []
        seeded = self._adult_ave_pro_seeded(code)
        if seeded:
            candidates.append(seeded)
        indexed = self._adult_ave_index().get(str(code).upper())
        if indexed and indexed not in candidates:
            candidates.append(indexed)
        return candidates

    def _adult_ave_pro(self, code):
        """The preferred AVEntertainments product id for a number.

        The first candidate (state seed, else bundled index);
        absence simply means the metadata route is skipped — the
        jacket route above needs no mapping.
        """
        candidates = self._adult_ave_pro_candidates(code)
        return candidates[0] if candidates else None

    def _adult_ave_fetch(self, pro):
        """Fetch one AVE detail page by product id.

        Returns (html, verdict): "ok" with the page text, or a
        failure verdict classified by what the failure says about
        the id itself — "not_found" when a route reached the site
        and it answered 404 (the id is not on the site), "http"
        when the site answered some other non-200 status (a
        site-level answer, not an id-level one), "network" when
        every route raised before any answer arrived.
        """
        url = ("https://www.aventertainments.com/dvd/detail"
               f"?pro={pro}&lang=2&cat=31")
        saw_404 = False
        saw_response = False
        for proxies in (None, self._dmm_proxies()):
            try:
                resp = self._jdb_request(
                    "GET", url, timeout=30,
                    headers={"User-Agent": "Mozilla/5.0"},
                    proxies=proxies)
            except Exception:
                continue
            status = getattr(resp, "status_code", 0)
            if status == 200:
                raw = getattr(resp, "content", b"") or b""
                if raw:
                    return raw.decode("utf-8", "replace"), "ok"
            saw_response = True
            if status == 404:
                saw_404 = True
        if saw_404:
            return None, "not_found"
        if saw_response:
            return None, "http"
        return None, "network"

    def _adult_ave_try(self, pro, code):
        """One candidate id against the detail page's hard check.

        Returns (meta, verdict): "ok" when the parsed page's own
        product code equals the requested number; "wrong" when the
        id itself is impeached — the page parsed to a different
        number, carried no parseable record, or the site 404'd it
        — so the next candidate deserves its one try; "blocked"
        when the failure is site/transport-level (non-404 HTTP
        answer, or no answer at all) and says nothing about the
        id, so burning the second candidate on it would only hit
        the same wall.
        """
        html, verdict = self._adult_ave_fetch(pro)
        if verdict == "ok":
            meta = parse_ave_detail(html)
            if meta and str(meta.get("code") or "").upper() \
                    == str(code).upper():
                meta.pop("code", None)
                return meta, "ok"
            return None, "wrong"
        if verdict == "not_found":
            return None, "wrong"
        return None, "blocked"

    def _adult_ave_meta(self, code):
        """The full AVEntertainments record for a number, or None.

        One source for the whole record — title, actors, date,
        studio, series, tags, synopsis — instead of stitching fields
        from several places (feng's rule, 2026-11-29). The parsed
        page's own product code must equal the requested number, or
        the record is rejected wholesale. Each known candidate id
        (state seed, then bundled index) gets exactly one try when
        the previous one is impeached by the page itself; the
        winning id is written back into the state seed, so a stale
        seed heals and the next lookup goes straight to the right
        id (audit finding 13).
        """
        key = str(code).upper()
        for pro in self._adult_ave_pro_candidates(code):
            meta, verdict = self._adult_ave_try(pro, code)
            if verdict == "ok":
                if self._adult_ave_pro_seeded(code) != pro:
                    mapping = self._state.setdefault(
                        "adult_ave_pro", {})
                    mapping[key] = pro
                    logger.info(
                        f"浣熊 AVE 编号自愈 {key}: 已验证编号 {pro} "
                        "种入状态")
                return meta
            if verdict == "blocked":
                return None
        return None

    def _adult_write_nfos(self, lib_dir, stems, nfo_text):
        """Write the metadata as <video stem>.nfo next to each video.

        Feiniu reads only the NFO named after the video file itself;
        a shared movie.nfo is ignored entirely (proven against the
        real app with a controlled A/B test). The first stem's file
        is written and the rest hardlink to it, like the cover
        images; existing stem NFOs are replaced, and a legacy
        movie.nfo in the folder is removed.
        """
        payload = nfo_text.encode("utf-8")
        first = None
        for stem in stems:
            target = stem + ".nfo"
            validate_path(target, self._adult_library_root, include_root=False)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if os.path.lexists(target):
                os.unlink(target)
            if first is None:
                atomic_write_bytes(target, payload)
                first = target
                verify_written_file(target, self._adult_library_root)
            else:
                os.link(first, target)
                first_stat = os.lstat(first)
                verify_written_file(
                    target, self._adult_library_root,
                    (first_stat.st_dev, first_stat.st_ino))
        legacy = os.path.join(lib_dir, "movie.nfo")
        if os.path.lexists(legacy):
            try:
                os.unlink(legacy)
            except OSError:
                logger.warning("浣熊 成人旧 movie.nfo 清理失败")

    def _adult_apply_scrape(self, name, prefetched=_PREFETCH_UNSET,
                            stems_override=None):
        if not self._side_effects_allowed():
            return "blocked"
        entry = self._state.get("adult_done", {}).get(name) or {}
        code = entry.get("code")
        if not code:
            return "skip"
        if prefetched is _PREFETCH_UNSET:
            meta = self._adult_scrape(code)
        elif prefetched[0] == "miss":
            return self._adult_apply_ave(name, stems_override) \
                or self._adult_apply_fallback(name, stems_override)
        else:
            meta = prefetched[1]
        if meta is None:
            return self._adult_apply_ave(name, stems_override) \
                or self._adult_apply_fallback(name, stems_override)
        if not meta.get("title") and not meta.get("actors") and not meta.get("date"):
            raise JavDBProtocolError()
        jt_status, jt_payload = self._adult_javtxt(code)
        if jt_status == "ok":
            self._adult_merge_javtxt(meta, jt_payload)
        lib_dir = os.path.join(self._adult_library_root, code)
        try:
            validate_path(lib_dir, self._adult_library_root, include_root=False)
        except (SafetyError, MetadataError, OSError) as exc:
            raise SafetyError("成人元数据目录无法安全校验") from exc
        stems = self._adult_effective_stems(lib_dir, stems_override)
        # 封面去重（审查 P1-1）：整理闸门在本轮已预置过封面时，
        # meta 带 _cover_done 标记，这里不再把同一张封面拉第二
        # 遍、海报管线跑第二遍；标记缺席（预置失败或非整理路径）
        # 时照常走完整管线。poster_source 已由预置时写入 meta。
        cover_done = bool(meta.pop("_cover_done", False))
        if meta.get("cover") and not cover_done and stems:
            # 只把封面 URL 交给管线（审计 发现11）：JavDB 封面在
            # 管线内惰性下载，DMM pl / AVE 命中时根本不下载；真
            # 需要时下载失败照旧抛错中止本次落盘，与原先在管线
            # 外预下载失败的语义一致。
            meta["poster_source"] = self._adult_place_cover_images(
                stems, meta["cover"], code=code)
            legacy = os.path.join(lib_dir, "folder.jpg")
            if os.path.lexists(legacy):
                try:
                    os.unlink(legacy)
                except OSError:
                    logger.warning(f"浣熊 成人旧存档封面清理失败 {name}: folder.jpg")
        if stems:
            thumbs = self._adult_actor_thumbs(meta, lib_dir)
            self._adult_write_nfos(lib_dir, stems,
                                   serialize_nfo(meta, code, thumbs))
        entry.pop("meta_missing_until", None)
        entry.pop("meta_fallback", None)
        entry.pop("fallback_retry_at", None)
        entry["meta"] = {key: meta.get(key) for key in
                          ("title", "original_title", "date", "actors", "tags",
                           "maker", "series", "score", "cover",
                           "title_zh", "plot", "actor_avatars", "poster_source")}
        entry["meta_written_at"] = time.time()
        if meta.get("plot"):
            entry.pop("plot_retry", None)
        elif jt_status in ("miss", "error"):
            # JavDB 元数据已落地、只差简介：排进重试阶梯，等 javtxt
            # 收录后再补（借鉴 AVHelper 的完整度分档）。
            entry["plot_retry"] = {"count": 0,
                                   "retry_at": time.time() + PLOT_RETRY_DELAYS[0]}
        self._audit("adult_scraped", name,
                    f"番号 {code}，标题 {str(meta.get('title', ''))[:60]}，"
                    f"演员 {'、'.join((meta.get('actors') or [])[:5])}")
        return "ok"

    def _adult_search_actors(self, actor):
        """One JavDB actor search, result shared by both pickers
        （审计 发现2）. Returns the raw actors list, or None when
        the search could not run or failed."""
        if not actor:
            return None
        client = self._adult_direct_client()
        if client is None:
            return None
        self._adult_api_gate(getattr(self, "_adult_current_user", None))
        try:
            return client.search_actors(actor)
        except JavDBError:
            return None

    def _adult_actor_avatar_url(self, actor, actors=None):
        """JavDB avatar URL for an actor name, via the current
        rotation account's actor search. Any failure returns
        None: a missing poster must never sink the fallback NFO.
        actors 是调用方已搜好的结果（兜底流程一次搜索两处共用），
        传入时不再重复搜索。"""
        if not actor:
            return None
        if actors is None:
            actors = self._adult_search_actors(actor)
            if actors is None:
                return None
        return pick_actor_avatar(actors, actor)

    def _adult_actor_titles(self, actor, actors=None):
        """(code, cover_url) pairs for an actor's best-known
        titles, hit-sorted, via the current rotation account's
        actor search + filmography. Any failure returns an
        empty list. actors 传入时复用已有搜索结果，不再重搜。"""
        if not actor:
            return []
        client = self._adult_direct_client()
        if client is None:
            return []
        self._adult_api_gate(getattr(self, "_adult_current_user", None))
        try:
            if actors is None:
                actors = client.search_actors(actor)
            actor_id = pick_actor_id(actors, actor)
            if not actor_id:
                return []
            movies = client.actor_movies(actor_id, limit=8)
        except JavDBError:
            return []
        titles = []
        for movie in movies:
            if not isinstance(movie, dict):
                continue
            code = movie.get("number")
            if isinstance(code, str) and code.strip():
                titles.append((code.strip(), movie.get("cover_url")))
        return titles

    def _adult_apply_ave(self, name, stems_override=None):
        """Write the AVEntertainments record for a number JavDB misses.

        One source for the whole record — title, actors, date,
        studio, series, tags and synopsis from its detail page, the
        poster cropped from its own bigcover jacket — instead of
        stitching a file-name title to a borrowed cover (feng's
        rule: one place for everything, no patchwork). Returns
        "fallback" when the record landed, None when the retailer
        does not carry the number either. The entry keeps the
        fallback stamps, so the periodic JavDB re-check still runs:
        if JavDB later indexes the number, its record replaces this
        one wholesale.
        """
        if not self._side_effects_allowed():
            return "blocked"
        entry = self._state.get("adult_done", {}).get(name) or {}
        code = entry.get("code")
        if not code:
            return None
        ave = self._adult_ave_meta(code)
        if not ave:
            return None
        lib_dir = os.path.join(self._adult_library_root, code)
        try:
            validate_path(lib_dir, self._adult_library_root,
                          include_root=False)
        except (SafetyError, MetadataError, OSError) as exc:
            raise SafetyError("成人元数据目录无法安全校验") from exc
        stems = self._adult_effective_stems(lib_dir, stems_override)
        poster_source = None
        if stems:
            jacket = self._adult_ave_jacket(code)
            if jacket:
                poster_source = self._adult_place_ave_images(
                    stems, jacket, code)
            self._adult_write_nfos(lib_dir, stems,
                                   serialize_nfo(ave, code, {}))
        entry.pop("meta_missing_until", None)
        entry.pop("meta_missing", None)
        entry.pop("plot_retry", None)
        entry["meta"] = {key: None for key in
                          ("original_title", "date", "tags", "maker",
                           "series", "score", "cover", "title_zh", "plot")}
        entry["meta"].update({
            "title": ave.get("title"),
            "actors": ave.get("actors") or [],
            "date": ave.get("date"),
            "tags": ave.get("tags"),
            "maker": ave.get("maker"),
            "series": ave.get("series"),
            "plot": ave.get("plot"),
            "actor_avatars": None,
            "poster_source": poster_source})
        entry["meta_fallback"] = True
        entry["meta_written_at"] = time.time()
        entry["fallback_retry_at"] = time.time() + FALLBACK_RETRY_SECONDS
        self._audit("adult_fallback", name,
                    f"番号 {code} JavDB 未收录，AVEntertainments 整包："
                    f"{str(ave.get('title') or '')[:60]}")
        return "fallback"

    def _adult_apply_fallback(self, name, stems_override=None):
        """Write a local fallback record for a number no source indexes.

        Title and actor come from the entry's own file name
        (fallback_meta_from_name); no score, plot or date is ever
        invented. With a local NFO and a poster in place — the lead
        actor's portrait cropped from her best-known cover when one
        can be borrowed, else her JavDB avatar photo — 飞牛 ingests
        local data at library build
        and never scrapes the title online. The entry is stamped
        meta_fallback and re-checked on FALLBACK_RETRY_SECONDS, so
        a later JavDB listing replaces the fallback wholesale.
        """
        if not self._side_effects_allowed():
            return "blocked"
        entry = self._state.get("adult_done", {}).get(name) or {}
        code = entry.get("code")
        if not code:
            return "skip"
        fb = fallback_meta_from_name(name, code)
        lib_dir = os.path.join(self._adult_library_root, code)
        try:
            validate_path(lib_dir, self._adult_library_root, include_root=False)
        except (SafetyError, MetadataError, OSError) as exc:
            raise SafetyError("成人元数据目录无法安全校验") from exc
        stems = self._adult_effective_stems(lib_dir, stems_override)
        poster_source = None
        if stems:
            actor = (fb.get("actors") or [None])[0]
            # Pool first: when the shared pool already holds the
            # actor's photo, neither the avatar lookup nor a download
            # is needed — the pooled file serves both the poster and
            # the NFO thumb.
            pooled = self._adult_pool_avatar(actor) if actor else None
            url = None
            actors = None
            if actor and not pooled:
                # 一次演员搜索喂两个 picker（审计 发现2）：头像
                # URL 与借封面的代表作列表此前各搜一遍，白白翻倍
                # 消耗被限速/封停过的账号请求配额。搜索失败时
                # actors 保持 None，借封面路径按原语义自行重试。
                actors = self._adult_search_actors(actor)
                if actors is not None:
                    url = self._adult_actor_avatar_url(actor, actors=actors)
            if url:
                fb["actor_avatars"] = {actor: url}
            if actor and self._adult_fallback_cover_poster(
                    actor, code, lib_dir, stems, actors=actors):
                poster_source = "actor-cover"
            elif url and self._adult_fallback_poster(url, lib_dir,
                                                      stems):
                poster_source = "actor"
            elif pooled:
                try:
                    with open(pooled, "rb") as fh:
                        pooled_raw = fh.read()
                except OSError:
                    pooled_raw = None
                if pooled_raw and self._adult_fallback_poster_bytes(
                        pooled_raw, lib_dir, stems):
                    poster_source = "actor"
            thumbs = self._adult_actor_thumbs(fb, lib_dir)
            self._adult_write_nfos(lib_dir, stems,
                                   serialize_nfo(fb, code, thumbs))
        entry.pop("meta_missing_until", None)
        entry.pop("meta_missing", None)
        entry.pop("plot_retry", None)
        entry["meta"] = {key: None for key in
                          ("original_title", "date", "tags", "maker",
                           "series", "score", "cover", "title_zh", "plot")}
        entry["meta"].update({"title": fb["title"],
                               "actors": fb["actors"],
                               "actor_avatars": fb.get("actor_avatars"),
                               "poster_source": poster_source})
        entry["meta_fallback"] = True
        entry["meta_written_at"] = time.time()
        entry["fallback_retry_at"] = time.time() + FALLBACK_RETRY_SECONDS
        self._audit("adult_fallback", name,
                    f"番号 {code} 无数据源，本地兜底：{fb['title'][:60]}")
        return "fallback"

    def _adult_retry_plot(self, name):
        """Re-ask javtxt for a title whose meta landed without a plot.

        Walks PLOT_RETRY_DELAYS; when a plot shows up, the stored
        meta is merged and the stem NFOs rewritten. When the ladder
        runs out, the retry marker is dropped and the title stays
        plot-less instead of being re-asked forever.
        """
        if not self._side_effects_allowed():
            return "blocked"
        entry = self._state.get("adult_done", {}).get(name) or {}
        code = entry.get("code")
        stored = entry.get("meta")
        if not code or not stored:
            entry.pop("plot_retry", None)
            return "skip"
        status, payload = self._adult_javtxt(code)
        if status == "ok":
            merged = dict(stored)
            self._adult_merge_javtxt(merged, payload)
            if merged.get("plot"):
                lib_dir = os.path.join(self._adult_library_root, code)
                stems = self._adult_lib_stems(lib_dir)
                if stems:
                    thumbs = self._adult_actor_thumbs(merged, lib_dir)
                    self._adult_write_nfos(lib_dir, stems,
                                           serialize_nfo(merged, code, thumbs))
                entry["meta"] = {key: merged.get(key) for key in
                                  ("title", "original_title", "date", "actors",
                                   "tags", "maker", "series", "score", "cover",
                                   "title_zh", "plot", "actor_avatars", "poster_source")}
                entry.pop("plot_retry", None)
                self._audit("adult_plot_filled", name,
                            f"番号 {code}，简介已补上")
                return "ok"
        with _state_guard(self):
            retry = entry.setdefault("plot_retry", {"count": 0})
            retry["count"] = int(retry.get("count", 0)) + 1
            if status == "unavailable" or retry["count"] >= len(PLOT_RETRY_DELAYS):
                entry.pop("plot_retry", None)
            else:
                retry["retry_at"] = time.time() + PLOT_RETRY_DELAYS[retry["count"]]
        return "retry"

    # --- Per-account pass accounting (v0.9.86 rotation) ---
    # Spacing, failure streaks and the breaker all live per
    # account: one account hitting JavDB flow control cools THAT
    # account for 2 hours while the rest of the pool keeps
    # working; the pass as a whole stops only when every account
    # is cooling (or on an explicit JavDB rate-limit answer,
    # which may be IP-wide and therefore stays global).

    def _adult_wait_title_slot(self, user):
        """Enforce the per-title spacing for one account: titles
        served by the same account start at least
        _ADULT_TITLE_MIN_INTERVAL apart, persisted in state so
        the spacing holds across passes and restarts. Different
        accounts space independently — that independence is the
        rotation speedup."""
        # 读槽与回写槽各进一次状态锁（审查 P0-1），中间的等待
        # 睡眠留在锁外——把 5 秒睡进锁里正是 重-1 要拆掉的形状。
        primary = user == str(getattr(self, "_adult_javdb_user", "") or "")
        with _state_guard(self):
            last_by = self._state.setdefault("adult_scrape_last_title_by", {})
            last = float(last_by.get(user, 0) or 0)
            if not last and primary:
                # The primary account inherits the pre-rotation
                # single-lane stamp, so an upgrade does not open with
                # a burst on the account that was scraping alone.
                last = float(self._state.get("adult_scrape_last_title_at", 0)
                             or 0)
        wait = self._ADULT_TITLE_MIN_INTERVAL - (time.time() - last)
        if wait > 0:
            time.sleep(wait)
        with _state_guard(self):
            last_by = self._state.setdefault("adult_scrape_last_title_by", {})
            last_by[user] = time.time()
            if primary:
                self._state["adult_scrape_last_title_at"] = last_by[user]

    def _adult_note_scrape_success(self, user):
        with _state_guard(self):
            fails = self._state.setdefault("adult_scrape_consec_by", {})
            fails[user] = 0
            if user == str(getattr(self, "_adult_javdb_user", "") or ""):
                self._state["adult_scrape_consec_fail"] = 0

    def _adult_note_scrape_failure(self, user):
        """Record one consecutive failure for an account; when it
        reaches the breaker threshold, cool that account alone
        for _ADULT_BREAKER_COOLDOWN and notify once."""
        # 计数与冷却戳在状态锁内一次写完（审查 P0-1）；通知是
        # 外部调用，留在锁外发。
        notify_mode = None
        with _state_guard(self):
            fails = self._state.setdefault("adult_scrape_consec_by", {})
            count = int(fails.get(user, 0) or 0) + 1
            fails[user] = count
            primary = user == str(
                getattr(self, "_adult_javdb_user", "") or "")
            if primary:
                self._state["adult_scrape_consec_fail"] = count
            if count >= self._ADULT_BREAKER_THRESHOLD:
                cooldowns = self._state.setdefault(
                    "adult_scrape_cooldowns", {})
                already = time.time() < float(cooldowns.get(user, 0) or 0)
                cooldowns[user] = time.time() + self._ADULT_BREAKER_COOLDOWN
                fails[user] = 0
                if primary:
                    self._state["adult_scrape_consec_fail"] = 0
                if not already:
                    pool = self._adult_pool()
                    others = [name for name, _pw in pool
                              if name != user
                              and not self._adult_user_cooled(name)]
                    notify_mode = "others" if others else "all"
        if notify_mode == "others":
            self._notify(
                "浣熊 · JavDB 账号冷却",
                f"账号 {user} 连续 {self._ADULT_BREAKER_THRESHOLD} 部"
                "刮削失败（多为 JavDB 限流），该账号冷却 2 小时；"
                "其余账号继续轮巡刮削。")
        elif notify_mode == "all":
            self._notify(
                "浣熊 · JavDB 刮削已暂停",
                f"全部账号都在冷却（最后失败的是 {user}），"
                "刮削暂停，冷却结束自动恢复。")

    @_pass_serialized("_adult_pass_lock")
    def _adult_scrape_pass(self, limit=3):
        if self._adult_scrape_busy or not self._adult_ready or not self._side_effects_allowed():
            return
        # Gate on the same predicate the organize flow uses
        # (review 主-3): backfill — missing-meta rescans, fallback
        # rechecks and plot retries — lives in this pass.
        if not self._adult_scrape_configured():
            return
        self._adult_scrape_busy = True
        try:
            done = self._state.get("adult_done", {})
            failed = self._state.setdefault("adult_scrape_failed", {})
            now = time.time()
            if now < float(self._state.get("adult_scrape_global_retry_at", 0) or 0):
                return
            todo = [name for name, entry in done.items()
                    if entry.get("code") and not entry.get("meta")
                    and now >= float(entry.get("meta_missing_until", 0) or 0)
                    and now >= float(failed.get(name, {}).get("retry_at", 0) or 0)]
            jobs = [(name, False) for name in todo]
            jobs += [(name, False) for name, entry in done.items()
                     if entry.get("code") and entry.get("meta_fallback")
                     and now >= float(entry.get("fallback_retry_at", 0) or 0)]
            jobs += [(name, True) for name, entry in done.items()
                     if entry.get("code") and entry.get("meta")
                     and not (entry.get("meta") or {}).get("plot")
                     and entry.get("plot_retry")
                     and now >= float((entry.get("plot_retry") or {}).get("retry_at", 0) or 0)]
            processed = 0
            for name, is_plot_retry in jobs[:max(1, min(int(limit), 20))]:
                if not self._task_current():
                    break
                if is_plot_retry:
                    # 简介重试只查 javtxt（自有节流），不碰 JavDB：
                    # 不取账号、不等标题槽、不改写标题时间戳
                    # （评审 P2-4），账号全冷却时也照常进行。
                    try:
                        self._adult_retry_plot(name)
                    except Exception as exc:
                        retry = (done.get(name) or {}).get("plot_retry")
                        if retry is not None:
                            with _state_guard(self):
                                retry["retry_at"] = time.time() + 3600
                        logger.warning(f"浣熊 成人简介重试失败 {name}: {type(exc).__name__}")
                    processed += 1
                    self._save_state()
                    continue
                user = self._adult_peek_user()
                if user is None:
                    # Every account is cooling down: stop quietly;
                    # the cooldown stamps say when to resume.
                    break
                self._adult_wait_title_slot(user)
                served_by = user
                # Commit the peeked account as this title's
                # account, so the scrape sticks to it and the
                # rotation at the end of the loop advances from
                # it (peek alone never moves the cursor).
                self._adult_current_user = user
                try:
                    result = self._adult_apply_scrape(name)
                    # _adult_apply_scrape returns ok/fallback/skip/
                    # blocked — the "missing" outcome checked here
                    # before never occurs (review 主-12).
                    if result in ("ok", "fallback"):
                        failed.pop(name, None)
                        self._adult_note_scrape_success(served_by)
                except JavDBRateLimitError as exc:
                    retry_after = max(float(exc.retry_after or 300), 60)
                    retry_at = time.time() + retry_after
                    fail = failed.setdefault(name, {"count": 0})
                    fail["count"] = min(int(fail.get("count", 0)) + 1, 12)
                    fail["reason"] = "JavDB 限流"
                    fail["retry_at"] = retry_at
                    with _state_guard(self):
                        self._state["adult_scrape_global_retry_at"] = retry_at
                    self._notify("浣熊 · JavDB 限流", f"JavDB 请求受限，将在约 {int(retry_after)} 秒后重试。")
                    processed += 1
                    self._save_state()
                    break
                except JavDBError as exc:
                    fail = failed.setdefault(name, {"count": 0})
                    fail["count"] = min(int(fail.get("count", 0)) + 1, 12)
                    fail["reason"] = str(exc)[:120]
                    fail["retry_at"] = time.time() + min(300 * (2 ** (fail["count"] - 1)), 86400)
                    self._adult_note_scrape_failure(served_by)
                    logger.warning(f"浣熊 JavDB 刮削暂时失败 {name}: {exc}")
                except Exception as exc:
                    fail = failed.setdefault(name, {"count": 0})
                    fail["count"] = min(int(fail.get("count", 0)) + 1, 12)
                    fail["reason"] = type(exc).__name__
                    fail["retry_at"] = time.time() + min(300 * (2 ** (fail["count"] - 1)), 86400)
                    self._adult_note_scrape_failure(served_by)
                    logger.warning(f"浣熊 成人刮削落盘失败 {name}: {type(exc).__name__}")
                self._adult_rotate_account()
                processed += 1
                self._save_state()
            if processed:
                logger.info(f"浣熊 成人刮削处理 {processed} 部")
        finally:
            self._adult_scrape_busy = False
            with _state_guard(self):
                self._state["adult_last_scrape"] = time.time()
            self._save_state()

    def _adult_scrape_job_entry(self):
        for _ in range(60):
            if self._adult_ready or not self._task_current():
                break
            time.sleep(5)
        self._adult_scrape_pass(limit=20)

