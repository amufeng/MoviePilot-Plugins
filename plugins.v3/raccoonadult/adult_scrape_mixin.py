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
import copy
import json
import os
import shutil
import time
from pathlib import Path
from .adult import (adult_category_of, adult_code_conflict,
                    adult_code_rule, atomic_write_bytes,
                    creator_signature_of,
                    episode_assignments, fallback_meta_from_name,
                    hybrid_bare_code, parse_cd_stem,
                    parse_episode_stem, residue_search_token,
                    returned_code_acceptable, serialize_episode_nfo,
                    serialize_nfo, serialize_tvshow_nfo,
                    unknown_meta_from_name, western_fallback_meta,
                    western_identity_name,
                    western_parse_name, western_performer_candidates,
                    western_site_hint)
from .common import (FALLBACK_RETRY_SECONDS, PLOT_RETRY_DELAYS,
                     SCRAPE_CONFLICT, _PREFETCH_UNSET, _pass_serialized,
                     _state_guard, logger)
from .javdb import (JavDBClient, JavDBError, JavDBOutcomeKind,
                    JavDBRateLimitError,
                    pick_actor_avatar, pick_actor_id)
from .javtxt import javtxt_lookup
from .theporndb import TpdbAuthError, TpdbClient, TpdbOutcomeKind
from .javrate import (JavrateClient, JavrateOutcomeKind,
                      JavrateUnavailableError)
from .western_sites import (SITE_CLIENTS, SiteOutcomeKind,
                            SiteUnavailableError)
from .myfans import MyfansClient, MyfansError, MyfansOutcomeKind
from .metadata import MetadataError, parse_ave_detail
from .safety import SafetyError, validate_path, verify_written_file


# Poster sources that mean a direct official image landed:
# ready-made portraits, jacket crops, official covers. Anything
# else (frame grab, horizontal reuse, preview rescue, centre
# crop, actor image, missing) is a fallback the poster retry
# may improve after an upgrade.
_DIRECT_POSTER_SOURCES = frozenset({
    "dmm", "mgs", "prop", "ave", "ave-redo", "javrate", "asis",
    "myfans", "wrap", "wrap-redo", "panel", "panel-redo",
    "panel-veto", "panel-veto-redo", "face", "face-wide",
    "face-wide-redo", "face-redo",
})
_MANUAL_TOKEN_LANE = "__manual_token__"


def _poster_is_direct(source):
    return source in _DIRECT_POSTER_SOURCES


class AdultScrapeMixin:
    def _adult_scrape_configured(self):
        """Whether JavDB has either a login account or a manual token."""
        return bool(self._adult_pool()) or bool(
            str(getattr(self, "_adult_javdb_token", "") or "").strip())

    def _adult_category(self, name, code):
        """adult_category_of with this configuration's
        settings-appendable classification prefixes merged in
        (screening v2 rule #9). Every routing decision goes
        through here, so a prefix added in settings takes
        effect on every line at once."""
        return adult_category_of(
            name, code,
            extra_domestic=getattr(
                self, "_adult_extra_domestic_prefixes", ()),
            extra_amateur=getattr(
                self, "_adult_extra_amateur_prefixes", ()))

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
        """Configured JavDB lanes: login accounts first, or one
        manual-token lane when no account credentials are present."""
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
        if not pool and str(
                getattr(self, "_adult_javdb_token", "") or "").strip():
            pool.append((_MANUAL_TOKEN_LANE, ""))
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
            # Manual token (2026-12-12, fixed 2026-12-13): when a
            # human-obtained JavDB token is configured, hand it to
            # EVERY account's client so all of them skip
            # username/password login (which now requires a captcha
            # and cannot succeed). The token was obtained as the
            # primary account, but a JWT authenticates the API
            # call itself; the per-client account only matters for
            # login, which is bypassed. Passing it to the backup
            # account too stops the backup from burning itself into
            # cooldown with UpgradeRequired logins.
            manual_token = str(
                getattr(self, "_adult_javdb_token", "") or "").strip() or None
            client = JavDBClient(user, password, self._jdb_request,
                                 proxies=self._jdb_proxies(),
                                 device_uuid=device_uuid,
                                 log=lambda message: logger.warning(message),
                                 manual_token=manual_token,
                                 on_token_obtained=self._adult_on_javdb_token,
                                 device_credentials=(
                                     self._state.get(
                                         "adult_javdb_device") or {}),
                                 on_device_obtained=(
                                     self._adult_on_javdb_device))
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

    def _adult_on_javdb_token(self, token):
        """Persist a JavDB token the client just obtained (or clear
        a rejected one) so the settings field always shows the
        current token -- whether the user pasted it in or the
        plugin got it by logging in with the account and
        password (feng 2026-12-13). Only writes when the value
        actually changed, so a scrape tick that reuses the
        cached token does not rewrite config. Never raises:
        config persistence is best-effort from the scrape path."""
        new = (token or "").strip() if isinstance(token, str) else ""
        current = str(getattr(self, "_adult_javdb_token", "") or "").strip()
        if new == current:
            return
        try:
            config = dict(self.get_config() or {})
            config["adult_javdb_token"] = new
            self.update_config(config)
            self._adult_javdb_token = new
        except Exception as exc:
            logger.warning(f"浣熊 保存 JavDB 令牌失败: {exc}")

    def _adult_on_javdb_device(self, device_id, device_secret):
        """Persist the registered JavDB device credentials in
        plugin state (local only) so restarts reuse the same
        device instead of registering a new one each time."""
        with _state_guard(self):
            self._state["adult_javdb_device"] = {
                "device_id": device_id,
                "device_secret": device_secret}
        self._save_state()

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
        """Lookup a JavDB number; return metadata, None only for valid not-found.

        A numeric-led amateur code (300MAAN-114) whose full form
        DEFINITELY misses earns one retry on the bare form
        (MAAN-114): JavDB often catalogues these labels without
        the maker digit segment (NAS isolation test 2026-12-18 —
        the full form missed on JavDB and TPDB alike and the
        title fell back posterless). A hit on the full form
        never retries; an error or cooldown raises before any
        retry, so the unresolved discipline is unchanged; the
        retry is a normal query through the same per-account
        gate. The conclusion's identity stays the entry's full
        code — only the query spelling changes."""
        client = self._adult_direct_client()
        if client is None:
            with _state_guard(self):
                self._state.pop("adult_api_token", None)
                self._state.pop("adult_scrape_global_retry_at", None)
            return None
        user = getattr(self, "_adult_current_user", None)
        bare = hybrid_bare_code(code)
        queries = [code, bare] if bare else [code]
        for query in queries:
            self._adult_api_gate(user)
            # A legacy bearer token must never survive credential removal or a new login.
            with _state_guard(self):
                self._state.pop("adult_api_token", None)
            # 令牌复用 javdb.py 的指纹缓存（第三方审查 重-2）：不再每部
            # 片强制清缓存重登——那是最像异常客户端的流量形状；令牌
            # 失效由指纹变化与 AuthError 时的强制重登处理。
            result = client.search(query)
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
            if result.kind is not JavDBOutcomeKind.FOUND:
                continue
            meta = result.metadata
            returned = meta.get("code") or meta.get("number")
            if returned_code_acceptable(returned, code):
                return meta
            # The record names a different number — another
            # title's metadata must never conclude this entry;
            # it counts as a miss for this query spelling.
            logger.warning(
                f"浣熊 JavDB 返回番号与查询不一致 {query}: "
                f"{returned}，按未命中处理")
        return None

    # --- ThePornDB backup source (2026-12-02 plan) ---
    # ONE backup source, consulted only where JavDB cannot
    # answer: after a definite JavDB miss for code-bearing
    # titles, and as the primary route for western titles.
    # A TPDB error is an unresolved lookup, never a miss —
    # the organize gate and the retry ladder treat it exactly
    # like a JavDB error. The single exception is an auth
    # failure: a rejected token is a configuration problem, so
    # it is logged and the backup source counts as disabled
    # for that lookup; neither the main line nor the filename
    # fallback may stall behind a bad token.

    def _adult_tpdb_enabled(self):
        """Whether the backup source is configured: a non-empty
        ThePornDB token. Empty token = backup source off, the
        JavDB main line is completely unaffected."""
        return bool(str(getattr(self, "_adult_tpdb_token", "")
                        or "").strip())

    def _adult_tpdb_client(self):
        """The cached TpdbClient for the configured token,
        rebuilt when the token changes; None when unconfigured."""
        token = str(getattr(self, "_adult_tpdb_token", "") or "").strip()
        if not token:
            return None
        client = getattr(self, "_tpdb_client", None)
        if client is None \
                or getattr(self, "_tpdb_client_token", None) != token:
            client = TpdbClient(token, self._jdb_request,
                                proxies=self._jdb_proxies())
            self._tpdb_client = client
            self._tpdb_client_token = token
        else:
            client.proxies = self._jdb_proxies()
        return client

    def _adult_tpdb_jav(self, code):
        """One opportunistic TPDB /jav lookup for a code JavDB
        definitely missed. Returns normalized metadata on a hit,
        None on a definite TPDB miss, on an unconfigured backup
        source, or on a rejected token; raises on any other TPDB
        error (unresolved — the gate stays closed)."""
        client = self._adult_tpdb_client()
        if client is None:
            return None
        # Same numeric-led spelling split as the JavDB line
        # (see _adult_scrape): a definite miss on the full form
        # earns one bare-form retry through the same gate; an
        # error raises before any retry.
        bare = hybrid_bare_code(code)
        queries = [code, bare] if bare else [code]
        for query in queries:
            self._adult_api_gate()
            try:
                outcome = client.lookup_jav(query)
            except TpdbAuthError:
                logger.warning(
                    "浣熊 ThePornDB 令牌被拒绝，备用源按未启用处理"
                    "（请检查设置页的 ThePornDB 令牌）")
                return None
            if outcome.kind is not TpdbOutcomeKind.FOUND:
                continue
            meta = outcome.metadata
            returned = meta.get("code") or meta.get("number")
            if returned_code_acceptable(returned, code):
                return meta
            logger.warning(
                f"浣熊 ThePornDB 返回番号与查询不一致 {query}: "
                f"{returned}，按未命中处理")
        return None

    def _adult_tpdb_scene(self, name):
        """One TPDB /scenes lookup for a western release name,
        with _adult_tpdb_jav's outcome discipline."""
        client = self._adult_tpdb_client()
        if client is None:
            return None
        self._adult_api_gate()
        try:
            outcome = client.lookup_scene(western_parse_name(name))
        except TpdbAuthError:
            logger.warning(
                "浣熊 ThePornDB 令牌被拒绝，备用源按未启用处理"
                "（请检查设置页的 ThePornDB 令牌）")
            return None
        if outcome.kind is TpdbOutcomeKind.FOUND:
            return outcome.metadata
        return None

    # --- Western source-site tier (2026-12-04, feng approved
    # after RT10 proved the route by hand) ---
    # Western routing is three definite tiers: TPDB -> the
    # release's own source site -> the filename fallback. The
    # site tier runs only on a definite TPDB miss and only
    # when the release name carries a site hint (western_site_
    # hint); a conclusion needs the detail page's exact title
    # AND the duration cross-check against the local file
    # (western_sites.lookup owns both proofs). EVERY failure
    # of this tier — site down, fingerprint refused, parse
    # broken, no confident match — is a quiet None here: TPDB
    # already gave the definite answer, so a site problem can
    # never make a title unresolved or stall the fallback
    # behind it (the auto-disable discipline, mirroring the
    # rejected-TPDB-token and Javrate-unavailable precedents).

    def _adult_site_client(self, site):
        """The cached client for one source site, built on the
        shared Chrome-fingerprint requester (the same transport
        as Javrate — the clients send no headers of their own,
        the impersonation profile owns the fingerprint)."""
        clients = getattr(self, "_site_clients", None)
        if clients is None:
            clients = self._site_clients = {}
        client = clients.get(site)
        if client is None:
            client = SITE_CLIENTS[site](self._javrate_request)
            clients[site] = client
        return client

    def _adult_local_duration(self, name, stems):
        """The local video's duration in seconds for the site
        tier's cross-check, or None when it cannot be probed
        (no ffprobe, no readable video yet). None means the
        tier cannot conclude — the cross-check is one of its
        two proofs, not an optional garnish."""
        ffprobe = shutil.which("ffprobe")
        if not ffprobe:
            return None
        video = self._adult_frame_source(name, stems)
        if not video:
            return None
        return self._adult_probe_duration(ffprobe, video)

    def _adult_site_lookup(self, name, duration):
        """One source-site lookup for a western release TPDB
        definitely missed. Returns normalized metadata on a
        proven hit (exact title + duration cross-check, done
        inside the client), None in every other case — no
        hint, transport unavailable, site failure, or no
        confident match."""
        site = western_site_hint(name)
        if site is None:
            return None
        if not duration:
            return None
        if not self._adult_javrate_available():
            # The fingerprint transport is the tier's only
            # route (same dependency as Javrate's); without it
            # the tier is disabled, not broken.
            return None
        title = western_fallback_meta(name).get("title")
        if not title:
            return None
        client = self._adult_site_client(site)
        self._adult_api_gate()
        try:
            outcome = client.lookup(title, duration)
        except SiteUnavailableError:
            logger.warning(
                f"浣熊 {site} 当前不可用（依赖缺失或被站点拦截），"
                "原站层按未启用处理")
            return None
        except Exception:
            return None
        if outcome.kind is SiteOutcomeKind.FOUND:
            return outcome.metadata
        return None

    def _adult_tpdb_performer(self, name):
        """One TPDB /performers exact-match lookup for a western
        fallback poster candidate: {"name", "image"} on a
        confirmed hit, else None. Unlike the scrape routes,
        every failure is a quiet None here — the fallback
        conclusion is already definite by the time this runs
        and a poster is garnish; the JAV fallback's avatar path
        swallows its failures the same way."""
        client = self._adult_tpdb_client()
        if client is None:
            return None
        self._adult_api_gate()
        try:
            outcome = client.lookup_performer(name)
        except Exception:
            return None
        if outcome.kind is TpdbOutcomeKind.FOUND:
            return outcome.metadata
        return None

    # --- Javrate: the domestic category's own source
    # (feng 2026-12-03 category routing) ---
    # Domestic titles consult Javrate DIRECTLY — never JavDB
    # (near-zero domestic coverage, and every pointless query
    # spends the rotation accounts' rate/ban budget) and never
    # ThePornDB (verified near-zero domestic coverage). The
    # shape mirrors the western line's TPDB-direct route: a hit
    # is a formal scrape, a definite miss falls back, an error
    # is unresolved. Unavailability — the curl_cffi dependency
    # missing, or the site refusing this client's fingerprint —
    # is a deployment fact: the source counts as disabled for
    # the lookup, exactly like a rejected TPDB token, so the
    # domestic line can never stall behind it.

    def _adult_javrate_available(self):
        """Whether the impersonating transport (curl_cffi,
        declared in the plugin's requirements.txt and installed
        by MoviePilot's plugin dependency system) is importable
        in this environment. Probed once and cached: a missing
        dependency disables the Javrate source cleanly instead
        of failing every domestic lookup."""
        cached = getattr(self, "_javrate_available_cache", None)
        if cached is None:
            try:
                import curl_cffi  # noqa: F401
                cached = True
            except Exception:
                cached = False
            self._javrate_available_cache = cached
        return cached

    def _javrate_request(self, method, url, **kwargs):
        """curl_cffi requester with Chrome TLS impersonation —
        the fingerprint is what gets past Javrate's Cloudflare
        challenge (plain requests/curl are challenged from the
        NAS, verified 2026-12-03; the block was the TLS
        fingerprint, not the IP). Direct route first; when the
        direct route raises or is refused (403), the MP global
        proxy gets one attempt, mirroring the AVE fetch's
        dual-route discipline. ImportError propagates — the
        client maps it to source-unavailable."""
        from curl_cffi import requests as curl_requests

        # No explicit headers anywhere on this route: the
        # impersonation profile supplies the complete browser
        # fingerprint, and a partial custom header set breaks
        # its consistency — the site's bot check refuses those
        # requests (measured live 2026-12-03; see javrate.py).
        timeout = kwargs.pop("timeout", 30)
        kwargs.pop("proxies", None)
        kwargs.pop("headers", None)
        try:
            response = curl_requests.request(
                method, url, impersonate="chrome", timeout=timeout)
        except ImportError:
            raise
        except Exception:
            proxies = self._jdb_proxies()
            if not proxies:
                raise
            return curl_requests.request(
                method, url, impersonate="chrome",
                timeout=timeout, proxies=proxies)
        if getattr(response, "status_code", None) == 403:
            proxies = self._jdb_proxies()
            if proxies:
                try:
                    return curl_requests.request(
                        method, url, impersonate="chrome",
                        timeout=timeout, proxies=proxies)
                except Exception:
                    pass
        return response

    def _adult_javrate_client(self):
        """The cached JavrateClient (stateless apart from the
        injected requester, so one instance serves the plugin)."""
        client = getattr(self, "_javrate_client", None)
        if client is None:
            client = JavrateClient(self._javrate_request)
            self._javrate_client = client
        return client

    def _adult_javrate(self, code):
        """One Javrate lookup for a domestic code — this
        category's ONLY external source. Returns normalized
        metadata on a hit, None on a definite miss or when the
        source is unavailable from here (dependency missing /
        fingerprint refused: logged, treated as disabled, the
        filename fallback proceeds); raises on any other
        Javrate error (unresolved — the gate stays closed and
        the retry ladder owns the entry)."""
        if not self._adult_javrate_available():
            return None
        client = self._adult_javrate_client()
        self._adult_api_gate()
        try:
            outcome = client.lookup(code)
        except JavrateUnavailableError:
            logger.warning(
                "浣熊 Javrate 当前不可用（依赖缺失或被站点拦截），"
                "国产源按未启用处理")
            return None
        if outcome.kind is JavrateOutcomeKind.FOUND:
            return outcome.metadata
        return None

    def _adult_scrape_routed(self, name, code):
        """The scrape conclusion for one code-bearing title,
        with _adult_scrape's exact contract — metadata on a hit,
        None only when every consulted source DEFINITELY misses,
        raise on any source error. Routing is BY CATEGORY
        (feng 2026-12-03):
        - domestic titles go DIRECTLY to Javrate, their only
          external source — JavDB and ThePornDB are never asked
          (near-zero domestic coverage on both, and a pointless
          JavDB query spends rotation-account budget);
        - the JAV family (jav / amateur / fc2) asks JavDB
          first, and a definite JavDB miss earns one TPDB /jav
          lookup.
        A non-JavDB hit is a formal scrape result and is marked
        ``_source`` so the apply step can say so in its audit
        line; the mark is popped before anything is stored."""
        if self._adult_category(name, code) == "domestic":
            jr_meta = self._adult_javrate(code)
            if jr_meta is not None:
                jr_meta["_source"] = "javrate"
                return jr_meta
            return None
        meta = self._adult_scrape(code)
        if meta is not None:
            return meta
        tpdb_meta = self._adult_tpdb_jav(code)
        if tpdb_meta is not None:
            tpdb_meta["_source"] = "theporndb"
            return tpdb_meta
        return None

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
        resolved = None
        source = "direct"
        try:
            from app.core.config import settings

            proxies = getattr(settings, "PROXY", None)
            if proxies:
                resolved = proxies
                source = "settings.PROXY"
        except Exception:
            pass
        if resolved is None:
            env_proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
            if env_proxy:
                resolved = {"http": env_proxy, "https": env_proxy}
                source = "env"
        # RT27: the resolved proxy is an input only this process
        # context can observe; log it whenever it changes so a
        # future failure never again leaves the value unrecorded.
        try:
            marker = (source, JavDBClient._diag_proxy_text(resolved))
            if getattr(self, "_jdb_proxies_marker", None) != marker:
                self._jdb_proxies_marker = marker
                logger.info(
                    f"浣熊 JavDB 代理解析: 来源={source} 值={marker[1]}")
        except Exception:
            pass
        return resolved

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

    def _adult_classification_name(self, stem):
        """The name a library stem's part is classified by
        (RT36): its download-side file name when the pairing
        ledger knows the file — the seller's own part markers
        (_1/_2/_sp) live there, while the library stem may
        already have flattened them into -CD numbers — else
        the library stem itself."""
        base = os.path.basename(stem)
        directory = os.path.dirname(stem)
        try:
            filenames = os.listdir(directory)
        except OSError:
            return base
        links = self._state.get("adult_links", {}) or {}
        for filename in filenames:
            if os.path.splitext(filename)[0] != base:
                continue
            if os.path.splitext(filename)[1].lower() \
                    not in self._ADULT_VIDEO_EXTS:
                continue
            try:
                current = os.lstat(os.path.join(directory, filename))
            except OSError:
                return base
            pair = links.get(f"{current.st_dev}:{current.st_ino}")
            if pair and pair.get("dl"):
                return os.path.splitext(
                    os.path.basename(pair["dl"]))[0]
            return base
        return base

    def _adult_episode_map(self, lib_dir, stems):
        """{stem: (season, episode)} when this landing ships in
        TV form (RT36), else None.

        TV form is a property of the landing, derived from the
        stems themselves so every apply path agrees without a
        state flag: 2+ video stems that either already carry
        episode form for one common base (a fresh organize plan
        or a converted folder — the numbering is read back off
        the names) or carry the legacy -CD form for one common
        base (a folder landed before RT36; this landing converts
        it, the numbering classified from the download-side
        names so a _sp extra becomes a Season 0 special instead
        of a flattened third part). Single-video works and
        bare original-name stems return None and keep the movie
        delivery byte for byte."""
        if not stems or len(stems) < 2:
            return None
        parsed = [parse_episode_stem(os.path.basename(stem))
                  for stem in stems]
        if all(parsed) and len({item[0] for item in parsed}) == 1:
            return {stem: (item[1], item[2])
                    for stem, item in zip(stems, parsed)}
        cds = [parse_cd_stem(os.path.basename(stem))
               for stem in stems]
        if all(cds) and len({item[0] for item in cds}) == 1:
            names = [self._adult_classification_name(stem)
                     for stem in stems]
            return {stem: assignment for stem, assignment
                    in zip(stems, episode_assignments(names))}
        return None

    def _adult_cover_stems(self, lib_dir, stems):
        """The stems cover placement should target: a TV-form
        work gets ONE series-level placement (the folder-named
        stem, whose -poster.jpg/.jpg pair and folder aliases
        are the series artwork), never a per-episode copy of
        the poster set. Anything else keeps its stems."""
        if self._adult_episode_map(lib_dir, stems):
            return [os.path.join(
                lib_dir,
                os.path.basename(os.path.normpath(lib_dir)))]
        return stems

    def _adult_write_tv_nfos(self, lib_dir, episode_map, meta,
                             code, thumbs):
        """Write the TV-form NFO set (RT36): tvshow.nfo at the
        folder root carrying the work's full record (uniqueid
        included), one same-name episodedetails NFO per episode
        stem carrying the work's identity plus that file's
        season/episode. A folder-level movie.nfo never coexists
        with the series shape — under the Emby profile it is a
        hard link this same landing would otherwise write — so
        it is removed, exactly as the Feiniu profile removes the
        legacy file in the movie path."""
        root = self._adult_library_root
        tvshow = os.path.join(lib_dir, "tvshow.nfo")
        validate_path(tvshow, root, include_root=False)
        os.makedirs(lib_dir, exist_ok=True)
        atomic_write_bytes(
            tvshow, serialize_tvshow_nfo(meta, code, thumbs).encode("utf-8"))
        verify_written_file(tvshow, root)
        legacy = os.path.join(lib_dir, "movie.nfo")
        if os.path.lexists(legacy):
            try:
                os.unlink(legacy)
            except OSError:
                logger.warning("浣熊 成人旧 movie.nfo 清理失败")
        for stem, (season, episode) in episode_map.items():
            target = stem + ".nfo"
            validate_path(target, root, include_root=False)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            atomic_write_bytes(
                target,
                serialize_episode_nfo(
                    meta, code, season, episode, thumbs).encode("utf-8"))
            verify_written_file(target, root)
        self._adult_alias_series_images(lib_dir)

    def _adult_alias_series_images(self, lib_dir):
        """Expose a TV-form work's series artwork under the
        folder-level names (RT36): poster.jpg / folder.jpg carry
        the portrait the cover placement wrote for the folder
        stem, backdrop.jpg the full jacket. Create-if-missing
        only — under the Emby profile the cover placement's own
        aliasing already wrote these names (replacing), and a
        file the seed itself supplied under one of these names
        is a registered pairing whose path must never be
        silently repointed at another inode."""
        from .mediaprofile import PROFILE_UGREEN
        folder = os.path.basename(os.path.normpath(lib_dir))
        portrait = os.path.join(lib_dir, folder + "-poster.jpg")
        jacket = os.path.join(lib_dir, folder + ".jpg")
        if getattr(self, "_media_profile", "feiniu") \
                == PROFILE_UGREEN:
            # UGREEN series art: poster.jpg plus both background
            # aliases (the docs name fanart.jpg for movies and
            # background.jpg for series). The jacket source may
            # still sit under an Emby name after a profile switch.
            jacket_source = next(
                (candidate for candidate in (
                    jacket,
                    os.path.join(lib_dir, "backdrop.jpg"),
                    os.path.join(lib_dir, folder + "-fanart.jpg"),
                    os.path.join(lib_dir, "fanart.jpg"),
                    os.path.join(lib_dir, "background.jpg"))
                 if os.path.lexists(candidate)), jacket)
            targets = (("poster.jpg", portrait),
                       ("fanart.jpg", jacket_source),
                       ("background.jpg", jacket_source))
        else:
            targets = (("poster.jpg", portrait),
                       ("folder.jpg", portrait),
                       ("backdrop.jpg", jacket))
        for target_name, source in targets:
            if not os.path.lexists(source):
                continue
            target = os.path.join(lib_dir, target_name)
            validate_path(target, self._adult_library_root,
                          include_root=False)
            if os.path.lexists(target):
                continue
            source_stat = os.lstat(source)
            os.link(source, target)
            verify_written_file(
                target, self._adult_library_root,
                (source_stat.st_dev, source_stat.st_ino))

    def _adult_write_nfos(self, lib_dir, stems, nfo_text):
        """Write the metadata NFOs for the active media-server profile.

        Feiniu reads only the NFO named after the video file itself;
        a shared movie.nfo is ignored entirely (proven against the
        real app with a controlled A/B test). The first stem's file
        is written and the rest hardlink to it, like the cover
        images; existing stem NFOs are replaced.

        Emby additionally reads the folder-level ``movie.nfo``;
        under the ``emby`` profile it hardlinks to the first stem
        NFO (the stem text already carries the Emby-mapped actor
        thumbs, so one text serves both names). Under the Feiniu
        profile a legacy ``movie.nfo`` is still removed so an old
        Emby-style file never lingers as stale metadata.
        """
        payload = nfo_text.encode("utf-8")
        profile = getattr(self, "_media_profile", "feiniu")
        write_emby = profile == "emby"
        # The video-named NFO is written under every profile: Feiniu
        # reads only it, and Emby reads it as well.
        first = None
        for stem in stems:
            target = stem + ".nfo"
            validate_path(target, self._adult_library_root, include_root=False)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if first is None:
                atomic_write_bytes(target, payload)
                first = target
                verify_written_file(target, self._adult_library_root)
            else:
                if os.path.lexists(target):
                    os.unlink(target)
                os.link(first, target)
                first_stat = os.lstat(first)
                verify_written_file(
                    target, self._adult_library_root,
                    (first_stat.st_dev, first_stat.st_ino))
        legacy = os.path.join(lib_dir, "movie.nfo")
        if write_emby and stems and first is not None:
            os.makedirs(lib_dir, exist_ok=True)
            if os.path.lexists(legacy):
                os.unlink(legacy)
            os.link(first, legacy)
            first_stat = os.lstat(first)
            verify_written_file(
                legacy, self._adult_library_root,
                (first_stat.st_dev, first_stat.st_ino))
        elif os.path.lexists(legacy):
            try:
                os.unlink(legacy)
            except OSError:
                logger.warning("浣熊 成人旧 movie.nfo 清理失败")

    def _adult_write_metadata(self, lib_dir, stems, meta, code, thumbs):
        """Serialize and write the NFOs for one title under the active
        profile. ``thumbs`` maps actor -> plugin-side pool path and is
        written as-is under both profiles: the Emby deployment sees
        the library at the same path as the plugin (RT51 — the
        separate Emby-path rewriting setting is retired), so the
        plugin-side absolute thumb paths resolve in Emby unchanged,
        and the stem NFO (which Emby reads in preference to
        movie.nfo) needs no second, rewritten copy of them."""
        from .adult import serialize_nfo
        episode_map = self._adult_episode_map(lib_dir, stems)
        if episode_map:
            # TV form (RT36): a concluded multi-part work ships
            # as one series — tvshow.nfo plus per-episode NFOs —
            # instead of one identical movie NFO per file, which
            # is what made 飞牛 build a duplicate movie card per
            # part (RT34).
            self._adult_write_tv_nfos(
                lib_dir, episode_map, meta, code, thumbs)
            return
        self._adult_write_nfos(
            lib_dir, stems, serialize_nfo(meta, code, thumbs))

    def _adult_residue_conclusion(self, name):
        """The JavDB residue lookup for one code-less title
        (feng 2026-12-04: residue goes to JavDB): ONE search
        with the raw filename token (adult.residue_search_token
        — the unmodified digit sequence, or the cleaned title
        of a Japanese-leaning name), under the account
        discipline the caller (the scrape pass) wrapped around
        this apply. Returns (code, meta) on a conclusion — the
        JavDB client's exact match is the gate at full
        strength: a FOUND means a result's number EQUALS the
        token, so the token itself becomes the entry's code,
        untransformed. A definite miss stamps the residue
        backoff (the fallback ladder's 30-day cadence: a later
        JavDB listing is the event that can flip it) and
        returns None; source errors raise, exactly like the
        coded line — unresolved is never a miss."""
        if self._adult_has_code_conflict(name):
            return None
        if not self._adult_scrape_configured():
            return None
        token = residue_search_token(name)
        if not token:
            return None
        meta = self._adult_scrape(token)
        if meta is None:
            entry = self._state.setdefault(
                "adult_done", {}).setdefault(name, {})
            entry["residue_retry_at"] = \
                time.time() + FALLBACK_RETRY_SECONDS
            self._audit(
                "adult_residue_miss", name,
                f"残差 JavDB 查询（{token}）无定论，30 天后复查")
            return None
        self._audit(
            "adult_residue_hit", name,
            f"残差 JavDB 精确命中，采纳番号 {token}")
        return token, meta

    def _adult_apply_scrape(self, name, prefetched=_PREFETCH_UNSET,
                            stems_override=None):
        if not self._side_effects_allowed():
            return "blocked"
        if self._adult_has_code_conflict(name):
            self._audit(
                "adult_code_conflict", name,
                "刮削前复核发现目录与视频番号冲突，阻断自动查询")
            return SCRAPE_CONFLICT
        entry = self._state.get("adult_done", {}).get(name) or {}
        code = entry.get("code")
        # Screening summary (v2 rule #15, reduced form): ONE
        # audit line per apply — route, code, and the
        # extraction rule that produced the code — so a
        # mis-screened title can be diagnosed from the audit
        # alone, without per-rule tracing flooding the log.
        self._audit(
            "adult_screened", name,
            f"品类 {self._adult_category(name, code)}，"
            f"番号 {code or '无'}，"
            f"提取规则 {adult_code_rule(name) or '无'}")
        if prefetched is not _PREFETCH_UNSET and prefetched \
                and prefetched[0] == "unknown":
            # The organize gate concluded this landing as an
            # unknown-category filename fallback (classify on);
            # resources land here, before the deferred video
            # links, exactly like every other conclusion.
            return self._adult_apply_unknown(
                name, stems_override, prefetched[1])
        current_dir = None
        conflict = adult_code_conflict(name) if code else None
        if conflict:
            # Tripwire (v2 rule #8): the name carries a second,
            # different code besides the ledger's — the recorded
            # code may name the wrong film, and a formal record
            # written for another title is the expensive error.
            # Low-confidence exit at full strength: no source is
            # queried; the entry stays bare on the ladder.
            entry["meta_missing_until"] = \
                time.time() + FALLBACK_RETRY_SECONDS
            self._audit(
                "adult_screen_lowconf", name,
                f"条目名另含番号 {conflict}，与账本番号 {code} 并存，"
                f"降为低置信不查库")
            return "skip"
        if not code:
            # Western releases carry no catalogue code: their
            # scrape conclusion lives on the TPDB route instead
            # (JavDB coverage there is a definite zero).
            if self._adult_tpdb_enabled() \
                    and self._adult_category(name, None) == "western":
                return self._adult_apply_western(
                    name, prefetched, stems_override)
            # Creator-platform singles (MyFans first): the
            # filename signature alone triggers the creator
            # entry (screening v2 rule #13) — no table names
            # creators in advance any more.
            if self._adult_creator_for(name) is not None:
                gate_meta = prefetched[1] if (
                    prefetched is not _PREFETCH_UNSET
                    and prefetched and prefetched[0] == "meta") \
                    else _PREFETCH_UNSET
                return self._adult_apply_creator(
                    name, stems_override, gate_meta)
            # Residue (feng 2026-12-04): a Japanese-leaning
            # unknown no route claims gets its one JavDB search
            # here. A conclusion ADOPTS the searched token as
            # the entry's code, and the entry is renamed to
            # that identity before the record lands (feng
            # 2026-12-04 追加：重新刮削以后以最新名称为准） —
            # folder and stems take the code's naming, exactly
            # as a fresh coded conclusion is organized; a
            # collision keeps the old name and the record lands
            # where the entry already sits. A miss has already
            # stamped its ladder backoff inside the lookup;
            # the entry stays bare.
            fallback_key = \
                self._adult_filename_fallback_key(name, entry)
            if fallback_key != "domestic" \
                    and self._adult_classify_key(
                        name, None) == "domestic":
                # Keyword-domestic, not yet landed (an organize
                # redo left the record bare): the gate owns
                # first landing, and domestic routing never
                # spends a JavDB residue query on it. Classify
                # on lands the filename fallback here; off
                # leaves it out, exactly as the gate would.
                if self._adult_classify_on():
                    return self._adult_apply_unknown(
                        name, stems_override,
                        {"category": "domestic"})
                return "skip"
            if fallback_key == "domestic":
                # Keyword-domestic fallback recheck: no code
                # exists for Javrate to look up and domestic
                # routing never spends a JavDB query, so the
                # recheck only refreshes the 30-day stamp. A
                # category-table change that re-judges the
                # entry moves its folder through the classify
                # migration; the record stays filename-grade
                # until a coded conclusion can claim it.
                entry["fallback_retry_at"] = \
                    time.time() + FALLBACK_RETRY_SECONDS
                self._audit(
                    "adult_keyword_domestic_recheck", name,
                    "国产关键词复查仍无番号结论，保留文件名"
                    "兜底，30 天后复查")
                return "fallback"
            unknown_fallback = fallback_key == "other"
            residue = self._adult_residue_conclusion(name)
            if residue is None:
                if unknown_fallback:
                    # Still unknown at recheck: refresh the
                    # 30-day stamp so the entry is not re-asked
                    # every pass. A residue miss already stamped
                    # residue_retry_at inside the lookup; align
                    # the fallback stamp with it. Source errors
                    # raise out of the lookup and never reach
                    # here — unresolved is not a miss.
                    stamp = time.time() + FALLBACK_RETRY_SECONDS
                    entry["fallback_retry_at"] = stamp
                    if residue_search_token(name):
                        entry["residue_retry_at"] = stamp
                    self._audit(
                        "adult_unknown_recheck", name,
                        "未知类复查仍无结论，保留文件名兜底，"
                        "30 天后复查")
                    return "fallback"
                return "skip"
            code, residue_meta = residue
            entry = self._state.setdefault(
                "adult_done", {}).setdefault(name, entry)
            entry["code"] = code
            # 残差采纳的条目若已占原名文件夹（平铺或品类层
            # 内），资源先写进那里（当前 stem），落盘完成后再
            # 改名到番号身份——改名把刚写好的同名文件一并带到
            # 新 stem（RT16）。还没落盘的新条目直接写期望目录，
            # 与整理计划的落点一致。
            current_dir = self._adult_current_lib_dir(
                name, code,
                self._adult_expected_lib_dir(name, code))
            prefetched = ("meta", residue_meta)
        if current_dir is None:
            # 资源先行、改名在后（RT16）：结论的资源先写进条目
            # 当前所在的文件夹（当前 stem），全部落盘后才把库
            # 内命名对齐最新身份（feng 2026-12-04：以最新名称
            # 为准）——改名把刚写好的同名文件一并带到新 stem，
            # 视频在新名下出现时资源已经齐备；撞名保留原名时
            # 结论本就落在当前文件夹。已按番号整理的条目改名
            # 算出的是空计划、原地不动。
            current_dir = self._adult_current_lib_dir(
                name, code,
                self._adult_expected_lib_dir(name, code))
        if prefetched is _PREFETCH_UNSET:
            meta = self._adult_scrape_routed(name, code)
        elif prefetched[0] == "miss":
            result = self._adult_apply_ave(
                name, stems_override, current_dir) \
                or self._adult_apply_fallback(
                    name, stems_override, current_dir)
            if result:
                landed_dir = self._adult_rename_to_identity(
                    name, code, current_dir)
                self._adult_reconcile_delivered(name, landed_dir)
            return result
        else:
            meta = prefetched[1]
        if meta is None:
            result = self._adult_apply_ave(
                name, stems_override, current_dir) \
                or self._adult_apply_fallback(
                    name, stems_override, current_dir)
            if result:
                landed_dir = self._adult_rename_to_identity(
                    name, code, current_dir)
                self._adult_reconcile_delivered(name, landed_dir)
            return result
        popped_source = meta.pop("_source", None)
        tpdb_sourced = popped_source == "theporndb" \
            or meta.get("source") == "theporndb"
        javrate_sourced = popped_source == "javrate" \
            or meta.get("source") == "javrate"
        if not meta.get("title") and not meta.get("actors") and not meta.get("date"):
            logger.warning(
                f"浣熊 刮削结论为空诊断 {code}: "
                f"source={meta.get('_source') or meta.get('source')} "
                f"keys={sorted(meta)}")
            raise MetadataError("刮削结论缺少可用于入库的元数据")
        if javrate_sourced:
            # Javrate 的记录本身就是中文全字段；javtxt 是日系片
            # 的中文补齐源，对国产既无收录也无必要：不查，也
            # 不排 plot_retry（与欧美 TPDB 命中的处理一致）。
            jt_status, jt_payload = "skip", None
        else:
            jt_status, jt_payload = self._adult_javtxt(code)
            if jt_status == "ok":
                self._adult_merge_javtxt(meta, jt_payload)
        lib_dir = current_dir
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
        javrate_poster_done = False
        if javrate_sourced and stems and meta.get("cover") \
                and not cover_done:
            # 国产 Javrate 命中：官方封面优先（feng 2026-12-03
            # 17:14 定案，取代同日上午「海报走抽帧」的混合口
            # 径）。封面原图放置、海报与背景同图，不走下面的
            # JAV 封面管线——官方封面最大 700×394、本就不过
            # 1200px 门槛，查证见 hidden/domestic-cover-hunt.md；
            # 封面缺失、下载失败或校验不过才回落抽帧。
            javrate_poster_done = self._adult_place_javrate_cover(
                self._adult_cover_stems(lib_dir, stems), meta["cover"])
            if javrate_poster_done:
                meta["poster_source"] = "javrate"
        if (meta.get("cover") or code) and not cover_done and stems \
                and not javrate_sourced:
            # 有番号时即使 JavDB 没有 cover，也独立尝试 DMM/MGStage
            # 官方竖版图。JavDB cover 是可选候选/背景图，失败不抹掉
            # 已取得的官方 poster。
            old_source = (entry.get("meta") or {}).get("poster_source")
            meta["poster_source"] = self._adult_place_cover_images(
                self._adult_cover_stems(lib_dir, stems), meta.get("cover"),
                code=code, previews=meta.get("previews"), name=name,
                existing_source=old_source)
            if getattr(self, "_last_cover_detail", None):
                meta["poster_detail"] = self._last_cover_detail
            # 飞牛/绿联配置下清掉旧存档封面 folder.jpg；emby
            # 配置下 folder.jpg 是 Emby 的文件夹级封面（硬链接），保留。
            if getattr(self, "_media_profile", "feiniu") != "emby":
                legacy = os.path.join(lib_dir, "folder.jpg")
                if os.path.lexists(legacy):
                    try:
                        os.unlink(legacy)
                    except OSError:
                        logger.warning(f"浣熊 成人旧存档封面清理失败 {name}: folder.jpg")
        if javrate_sourced and stems and not javrate_poster_done \
                and not cover_done:
            # 抽帧兜底：Javrate 封面没到位（页面无封面、下载失
            # 败或字节校验不过）时才走——与文件名兜底同一套
            # （先验脸选帧、整帧不裁切）。抽帧是尽力项，失败
            # 照旧无海报，绝不推翻刮削结论。
            frame_result = self._adult_frame_poster(
                name, lib_dir, self._adult_cover_stems(lib_dir, stems))
            if frame_result:
                meta["poster_source"] = "frame"
                meta["poster_frame_face"] = bool(
                    frame_result.get("face"))
                meta["poster_hash"] = frame_result.get("hash")
        if stems:
            thumbs = self._adult_actor_thumbs(meta, lib_dir)
            self._adult_write_metadata(lib_dir, stems, meta, code, thumbs)
        # 资源已备齐：此刻才把库内命名对齐最新身份（RT16）。
        lib_dir = self._adult_rename_to_identity(name, code, lib_dir)
        # 落盘收尾对账（RT39）：文件夹内容与本次交付集对齐，
        # 被新交付取代的旧文件在同一操作内清掉。
        self._adult_reconcile_delivered(name, lib_dir, stems)
        entry.pop("meta_missing_until", None)
        entry.pop("meta_fallback", None)
        entry.pop("fallback_retry_at", None)
        entry.pop("residue_retry_at", None)
        entry["meta"] = {key: meta.get(key) for key in
                          ("title", "original_title", "date", "actors", "tags",
                           "maker", "series", "score", "cover",
                           "title_zh", "plot", "actor_avatars", "poster_source", "poster_hash",
                           "poster_frame_face", "source", "tpdb_id",
                           "javrate_id", "previews", "poster_detail")}
        entry["meta_written_at"] = time.time()
        if meta.get("plot") and meta.get("title_zh"):
            entry.pop("plot_retry", None)
        elif jt_status in ("miss", "error", "ok"):
            # JavDB 元数据已落地、中文补齐未完整（简介或中文标题
            # 任一缺失）：排进重试阶梯，等 javtxt 收录后再补
            # （借鉴 AVHelper 的完整度分档）。此前只看简介——
            # javtxt 页面只有日文区块时（ADN-091 实机验证），
            # merge 把日文简介填进 plot，中文标题便被误判已
            # 补齐而永不重试。
            entry["plot_retry"] = {"count": 0,
                                   "retry_at": time.time() + PLOT_RETRY_DELAYS[0]}
        self._audit("adult_scraped", name,
                    f"番号 {code}，标题 {str(meta.get('title', ''))[:60]}，"
                    f"演员 {'、'.join((meta.get('actors') or [])[:5])}"
                    + ("，ThePornDB 备用源" if tpdb_sourced else "")
                    + ("，Javrate 国产源" if javrate_sourced else ""))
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

    def _adult_apply_ave(self, name, stems_override=None,
                         lib_dir_override=None):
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
        lib_dir = lib_dir_override or self._adult_current_lib_dir(
            name, code, self._adult_expected_lib_dir(name, code))
        try:
            validate_path(lib_dir, self._adult_library_root,
                          include_root=False)
        except (SafetyError, MetadataError, OSError) as exc:
            raise SafetyError("成人元数据目录无法安全校验") from exc
        stems = self._adult_effective_stems(lib_dir, stems_override)
        poster_source = None
        ave_detail = None
        if stems:
            jacket = self._adult_ave_jacket(code)
            if jacket:
                poster_source = self._adult_place_ave_images(
                    self._adult_cover_stems(lib_dir, stems), jacket,
                    code, name=name)
                ave_detail = getattr(self, "_last_cover_detail", None)
            self._adult_write_metadata(lib_dir, stems, ave, code, {})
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
            "poster_source": poster_source,
            "poster_detail": ave_detail})
        entry["meta_fallback"] = True
        entry["meta_written_at"] = time.time()
        entry["fallback_retry_at"] = time.time() + FALLBACK_RETRY_SECONDS
        self._adult_reconcile_delivered(name, lib_dir, stems)
        self._audit("adult_fallback", name,
                    f"番号 {code} JavDB 未收录，AVEntertainments 整包："
                    f"{str(ave.get('title') or '')[:60]}")
        return "fallback"

    def _adult_apply_fallback(self, name, stems_override=None,
                              lib_dir_override=None):
        """Write a local fallback record for a number no source indexes.

        Title and actor come from the entry's own file name
        (fallback_meta_from_name); no score, plot or date is ever
        invented. With a local NFO and a poster in place — the lead
        actor's portrait cropped from her best-known cover when one
        can be borrowed, else her JavDB avatar photo — 飞牛 ingests
        (domestic numbers are the exception: no photo source carries
        their actors, so their poster is a frame of the entry's own
        video — feng 2026-12-03)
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
        lib_dir = lib_dir_override or self._adult_current_lib_dir(
            name, code, self._adult_expected_lib_dir(name, code))
        try:
            validate_path(lib_dir, self._adult_library_root, include_root=False)
        except (SafetyError, MetadataError, OSError) as exc:
            raise SafetyError("成人元数据目录无法安全校验") from exc
        stems = self._adult_effective_stems(lib_dir, stems_override)
        poster_source = None
        frame_face = None
        poster_hash = None
        if stems and self._adult_category(name, code) == "domestic":
            # 国产兜底的海报走视频抽帧（feng 2026-12-03 拍板，
            # 取代 2026-12-02 夜「约束内无干净路线」的评估）：
            # 国产演员不在任何可借的照片源里，抽帧用的是条目
            # 自己的视频，不抓取、不猜测、不编造。抽帧是尽力
            # 项——失败照旧无海报落盘，绝不挡入库、绝不把结论
            # 改回未决；演员照片那套（JAV 兜底规则）对国产不跑，
            # 国产兜底的「演员」多是片商名，查了只会落空或错配。
            frame_result = self._adult_frame_poster(
                name, lib_dir, self._adult_cover_stems(lib_dir, stems))
            if frame_result:
                poster_source = "frame"
                frame_face = bool(frame_result.get("face"))
                poster_hash = frame_result.get("hash")
            thumbs = self._adult_actor_thumbs(fb, lib_dir)
            self._adult_write_metadata(lib_dir, stems, fb, code, thumbs)
        elif stems:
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
                    actor, code, lib_dir,
                    self._adult_cover_stems(lib_dir, stems),
                    actors=actors):
                poster_source = "actor-cover"
            elif url and self._adult_fallback_poster(
                    url, lib_dir,
                    self._adult_cover_stems(lib_dir, stems)):
                poster_source = "actor"
            elif pooled:
                try:
                    with open(pooled, "rb") as fh:
                        pooled_raw = fh.read()
                except OSError:
                    pooled_raw = None
                if pooled_raw and self._adult_fallback_poster_bytes(
                        pooled_raw, lib_dir,
                        self._adult_cover_stems(lib_dir, stems)):
                    poster_source = "actor"
            thumbs = self._adult_actor_thumbs(fb, lib_dir)
            self._adult_write_metadata(lib_dir, stems, fb, code, thumbs)
        entry.pop("meta_missing_until", None)
        entry.pop("meta_missing", None)
        entry.pop("plot_retry", None)
        entry["meta"] = {key: None for key in
                          ("original_title", "date", "tags", "maker",
                           "series", "score", "cover", "title_zh", "plot")}
        entry["meta"].update({"title": fb["title"],
                               "actors": fb["actors"],
                               "actor_avatars": fb.get("actor_avatars"),
                               "poster_source": poster_source,
                               "poster_hash": poster_hash,
                               "poster_frame_face": frame_face,
                               "source": fb.get("source")})
        entry["meta_fallback"] = True
        entry["meta_written_at"] = time.time()
        entry["fallback_retry_at"] = time.time() + FALLBACK_RETRY_SECONDS
        self._adult_reconcile_delivered(name, lib_dir, stems)
        self._audit("adult_fallback", name,
                    f"番号 {code} 无数据源，本地兜底：{fb['title'][:60]}")
        return "fallback"

    # --- Creator-platform entry (feng 2026-12-04 新入口） ---
    # No-code creator-platform singles (a MyFans post by a
    # named creator) had no scrape route at all: every chain
    # keyed on a catalogue code, so they organized bare and
    # stayed bare — the 2026-12-02 research already named the
    # gap ("需要一个新入口") and the Runa title proved it in
    # production shape (completed by hand that day; the hand
    # record lived only in the old plugin's ledger). This entry
    # is that missing route: the filename signature (creator +
    # date + title) drives a two-mirror MyFans lookup whose
    # agreement rule lives in myfans.py. The route is
    # SHAPE-TRIGGERED (screening v2 rule #13): the settings
    # mapping table the first version gated on was deleted on
    # feng's ruling (作品千千万万, mapping tables do not scale)
    # — the platform account is learned from the uraaka page
    # itself and kept in an internal cache
    # (adult_creator_accounts in state, written by conclusions,
    # never configured), which later lookups for the same
    # creator must re-prove against. Platform conclusions
    # are FINAL — no code exists for a JavDB recheck to key
    # on — and a no-conclusion outcome only stamps the platform
    # backoff, so the entry retries on the fallback cadence
    # without ever becoming a failure.

    def _adult_creator_for(self, name):
        """The creator route for one entry name: its filename
        signature when the name carries one (creator + real
        calendar date + title), else None. The shape is the
        whole gate — no table, no configuration (screening v2
        rule #13): a name that does not parse as a creator
        signature never reaches the platform mirrors, and one
        that does is checked against both of them before
        anything is concluded."""
        return creator_signature_of(name)

    def _adult_creator_known_account(self, creator):
        """The account an earlier conclusion learned for this
        creator (state cache adult_creator_accounts), or None.
        A hint the next lookup must re-prove against the
        mirror page — never an authority on its own."""
        cache = self._state.get("adult_creator_accounts") or {}
        return cache.get(self._creator_map_key(creator)) or None

    def _adult_myfans_client(self):
        client = getattr(self, "_myfans_client_obj", None)
        if client is None:
            client = MyfansClient(self._javrate_request)
            self._myfans_client_obj = client
        return client

    def _adult_myfans_detailed(self, signature, known_account=None):
        """The creator-platform lookup with its outcome kept:
        ("meta", meta) on a conclusion, ("miss", None) on a
        definite no-conclusion (the mirrors answered; no
        agreement), ("error", None) when the lookup could not
        run at all (fingerprint transport unavailable, mirror
        error). ``known_account`` is the learned cache's
        account for this creator when one exists; the mirror
        page must state it verbatim or it vouches for
        nothing (see myfans.py). The organize gate (RT16)
        needs the miss/error split — an error is 未决 there,
        exactly like a JavDB error at the coded gate — while
        the scrape-pass caller below treats both alike."""
        if not self._adult_javrate_available():
            return "error", None
        try:
            self._adult_api_gate()
            outcome = self._adult_myfans_client().lookup(
                signature["creator"], signature["date"],
                signature["title"], known_account=known_account)
        except MyfansError:
            logger.warning("浣熊 MyFans 镜像查询失败（本轮无结论）")
            return "error", None
        if outcome.kind is not MyfansOutcomeKind.FOUND:
            return "miss", None
        return "meta", outcome.metadata

    def _adult_myfans(self, signature, known_account=None):
        """One creator-platform lookup through the MyFans
        mirrors; returns the concluded metadata dict, or None
        for every no-conclusion shape — mirrors disagreeing,
        a single-source hit, a mirror unreachable. The
        creator line degrades silently by design: the entry
        is already organized, and a wrong or half record is
        worse than a bare one retried on the platform
        backoff."""
        outcome, meta = self._adult_myfans_detailed(
            signature, known_account)
        return meta if outcome == "meta" else None

    def _adult_apply_creator(self, name, stems_override=None,
                             prefetched_meta=_PREFETCH_UNSET):
        """Land a creator-platform conclusion for one no-code
        entry: official cover placed, NFO written with the
        myfans uniqueid, ledger meta recorded with the creator
        account and the post identity. Returns "ok" on a
        conclusion; a no-conclusion lookup stamps the platform
        backoff on the entry and returns "skip" (never an
        error state). ``prefetched_meta`` is a conclusion the
        organize gate already reached this round (RT16) — the
        mirrors are not asked twice for one landing."""
        if not self._side_effects_allowed():
            return "blocked"
        signature = self._adult_creator_for(name)
        if signature is None:
            return "skip"
        done = self._state.setdefault("adult_done", {})
        entry = done.setdefault(name, {})
        if prefetched_meta is _PREFETCH_UNSET:
            meta = self._adult_myfans(
                signature,
                self._adult_creator_known_account(signature["creator"]))
        else:
            meta = prefetched_meta
        if meta is None:
            entry["creator_retry_at"] = \
                time.time() + FALLBACK_RETRY_SECONDS
            return "skip"
        account = str(meta.get("creator_account") or "").strip()
        if account:
            # Learn the account this conclusion proved: the
            # next work by the same creator must state the same
            # account on its mirror page (the client enforces
            # it), so a renamed or hijacked account surfaces as
            # a no-conclusion on the backoff, never as a silent
            # swap under a concluded record.
            cache = self._state.setdefault(
                "adult_creator_accounts", {})
            cache[self._creator_map_key(
                signature["creator"])] = account
        # 资源先行、改名在后（RT16）：封面与 NFO 先写进条目
        # 当前所在的文件夹，写完再对齐命名。创作者结论的规
        # 范名就是条目原名（全新结论也落在原名文件夹）：改名
        # 对齐只在配对账本指向别的文件夹时才动手（feng
        # 2026-12-04：以最新名称为准，同一规则）。
        lib_dir = self._adult_current_lib_dir(
            name, None,
            self._adult_expected_lib_dir(
                name, None, source="myfans"))
        try:
            validate_path(lib_dir, self._adult_library_root,
                          include_root=False)
        except (SafetyError, MetadataError, OSError) as exc:
            raise SafetyError("成人元数据目录无法安全校验") from exc
        stems = self._adult_effective_stems(lib_dir, stems_override)
        poster_source = None
        if stems and meta.get("cover"):
            if self._adult_place_creator_cover(stems, meta["cover"]):
                poster_source = "myfans"
        if stems:
            # No actor-avatar lookup on this line: the creator
            # is not a JavDB actress record, and the reference
            # record for the first such title carries the name
            # alone — the NFO actor gets no thumb.
            self._adult_write_metadata(lib_dir, stems, meta, name, {})
        lib_dir = self._adult_rename_to_identity(
            name, None, lib_dir, source="myfans")
        self._adult_reconcile_delivered(name, lib_dir, stems)
        entry.pop("meta_missing_until", None)
        entry.pop("meta_fallback", None)
        entry.pop("fallback_retry_at", None)
        entry.pop("residue_retry_at", None)
        entry.pop("creator_retry_at", None)
        entry["meta"] = {
            key: meta.get(key) for key in (
                "title", "original_title", "date", "actors",
                "tags", "maker", "series", "score", "cover",
                "title_zh", "plot", "actor_avatars")
        }
        entry["meta"]["poster_source"] = poster_source
        entry["meta"]["source"] = "myfans"
        entry["meta"]["myfans_id"] = meta.get("myfans_id") or ""
        entry["meta"]["creator_account"] = account
        entry["meta_written_at"] = time.time()
        self._audit(
            "adult_scraped", name,
            f"无番号（MyFans 创作者平台，双镜像核对），"
            f"创作者 {signature['creator']}，"
            f"标题 {meta.get('title') or name}")
        return "ok"

    def _adult_apply_western(self, name, prefetched=_PREFETCH_UNSET,
                             stems_override=None):
        """Write the ThePornDB record for a western release.

        Western titles carry no catalogue code, so the JavDB
        apply path cannot key on one: the library identity is
        the scraped title itself (feng 2026-12-04: 只用刮到的
        标题） — the folder and the video stems take the
        conclusion's recorded title, never the release name —
        the lookup goes by filename to TPDB
        /scenes, a definite TPDB miss earns the source-site
        tier (the release's own Pornhub/FapHouse page, proven
        by exact title + duration cross-check), and only then
        does the title land in the western filename fallback.
        A TPDB or source-site hit is a FORMAL scrape — no
        fallback stamp, no 30-day recheck: TPDB is this
        category's primary source, not a stand-in. TPDB titles
        are English with no Chinese source behind them, so no
        javtxt merge and no plot retry are scheduled either.
        """
        if not self._side_effects_allowed():
            return "blocked"
        entry = self._state.get("adult_done", {}).get(name) or {}
        plan_identity = None
        if prefetched is _PREFETCH_UNSET:
            meta = self._adult_tpdb_scene(name)
        elif prefetched[0] == "miss":
            meta = None
            if isinstance(prefetched[1], dict):
                # The organize gate concluded this landing's
                # fallback identity up front and named the
                # deferred plan after it. While that plan is in
                # flight the landing keeps the plan's name —
                # resources and videos must share ONE folder —
                # whatever this re-check concludes; a later
                # re-scrape aligns to the concluded title if it
                # differs (RT22).
                plan_identity = prefetched[1].get("identity")
        else:
            meta = prefetched[1]
        identity = western_identity_name(meta.get("title")) \
            if meta else None

        def landing_identity(concluded_title):
            if stems_override and plan_identity:
                return plan_identity
            return western_identity_name(concluded_title) \
                or plan_identity

        # 资源先行、改名在后（RT16）：资源先写进条目当前所
        # 在的文件夹，写完再对齐命名。欧美条目的身份是刮到
        # 的标题（RT22）：新入库在闸门里已按身份定名落盘计
        # 划，这里解析出的当前文件夹与计划一致；已整理条目
        # 重刮时资源仍先落现文件夹，随后改名对齐到最新标
        # 题（feng 2026-12-04：以最新名称为准，同一规则）。
        lib_dir = self._adult_current_lib_dir(
            name, None,
            self._adult_expected_lib_dir(
                name, None, identity or plan_identity,
                source=(meta.get("source") if meta else None)))
        try:
            validate_path(lib_dir, self._adult_library_root,
                          include_root=False)
        except (SafetyError, MetadataError, OSError) as exc:
            raise SafetyError("成人元数据目录无法安全校验") from exc
        stems = self._adult_effective_stems(lib_dir, stems_override)
        if meta is None:
            # TPDB definitively missed: the source-site tier
            # gets its one chance before the filename fallback
            # (2026-12-04). A proven site hit continues down
            # this same formal path — no fallback stamp, no
            # 30-day recheck: the record is concluded, not
            # stood in for.
            meta = self._adult_site_lookup(
                name, self._adult_local_duration(name, stems))
            if meta is not None:
                identity = western_identity_name(
                    meta.get("title"))
        if meta is None:
            result = self._adult_apply_western_fallback(
                name, entry, lib_dir, stems)
            landed_dir = self._adult_rename_to_identity(
                name, None, lib_dir,
                identity=landing_identity(
                    western_fallback_meta(name).get("title")))
            self._adult_reconcile_delivered(name, landed_dir, stems)
            return result
        meta.pop("_source", None)
        poster_source = None
        if meta.get("cover") and stems:
            # RT32: a western cover (a TPDB scene poster or a
            # source site's official cover) is a finished image
            # published by the source, not a package jacket -- it
            # lands whole through the dedicated as-is placement
            # and never enters the jacket machinery (RT31: the
            # shared pipeline read a FapHouse cover as a DVD
            # wrap and shipped a slice of it).
            poster_source = self._adult_place_western_cover(
                self._adult_cover_stems(lib_dir, stems), meta["cover"])
            if getattr(self, "_last_cover_detail", None):
                meta["poster_detail"] = self._last_cover_detail
        if poster_source == "asis" \
                and meta.get("source") in ("pornhub", "faphouse"):
            # A source-site record's poster IS the site's
            # official cover, shipped whole by the placement
            # above: the ledger names the site as the poster
            # source, and poster_detail records the as-is
            # production (source chain + kind) -- provenance on
            # both axes, nothing rewritten away (RT32).
            poster_source = meta["source"]
        if stems:
            thumbs = self._adult_actor_thumbs(meta, lib_dir)
            self._adult_write_metadata(lib_dir, stems, meta, name, thumbs)
        lib_dir = self._adult_rename_to_identity(
            name, None, lib_dir,
            identity=landing_identity(meta.get("title")),
            source=meta.get("source"))
        self._adult_reconcile_delivered(name, lib_dir, stems)
        entry.pop("meta_missing_until", None)
        entry.pop("meta_fallback", None)
        entry.pop("fallback_retry_at", None)
        entry.pop("residue_retry_at", None)
        entry["meta"] = {key: meta.get(key) for key in
                          ("title", "original_title", "date", "actors",
                           "tags", "maker", "series", "score", "cover",
                           "title_zh", "plot", "actor_avatars",
                           "poster_source", "poster_detail", "source",
                           "tpdb_id", "site_id")}
        if poster_source:
            entry["meta"]["poster_source"] = poster_source
        entry["meta_written_at"] = time.time()
        origin = {"theporndb": "ThePornDB",
                  "pornhub": "Pornhub 原站",
                  "faphouse": "FapHouse 原站"}.get(
                      str(meta.get("source") or ""), "ThePornDB")
        self._audit("adult_scraped", name,
                    f"欧美（{origin}），标题 "
                    f"{str(meta.get('title', ''))[:60]}，"
                    f"演员 {'、'.join((meta.get('actors') or [])[:5])}")
        return "ok"

    def _adult_apply_western_fallback(self, name, entry, lib_dir, stems):
        """Filename fallback for a western release TPDB misses.

        Site and date are read off the release name itself
        (western_fallback_meta) — both are facts the filename
        carries, not inventions. The poster borrows the lead
        performer's own photo, but only when TPDB /performers
        confirms a candidate name from the release name by
        exact match (the JAV fallback's lead-actor-photo idea,
        with the source vouching for the name); unconfirmed
        candidates are never written as actors. The entry keeps
        the fallback stamps, so the periodic recheck asks TPDB
        again and a later listing replaces this wholesale.
        """
        fb = western_fallback_meta(name)
        poster_source = None
        if stems:
            for candidate in western_performer_candidates(name):
                hit = self._adult_tpdb_performer(candidate)
                if not hit or not hit.get("image"):
                    continue
                fb["actors"] = [hit["name"]]
                fb["actor_avatars"] = {hit["name"]: hit["image"]}
                if self._adult_fallback_poster(
                        hit["image"], lib_dir,
                        self._adult_cover_stems(lib_dir, stems)):
                    poster_source = "actor"
                break
            thumbs = self._adult_actor_thumbs(fb, lib_dir)
            self._adult_write_metadata(lib_dir, stems, fb, name, thumbs)
        entry.pop("meta_missing_until", None)
        entry.pop("meta_missing", None)
        entry.pop("plot_retry", None)
        entry["meta"] = {key: None for key in
                          ("original_title", "tags", "series", "score",
                           "cover", "title_zh", "plot", "actor_avatars",
                           "poster_source")}
        entry["meta"].update({"title": fb["title"],
                               "actors": fb.get("actors") or [],
                               "maker": fb.get("maker"),
                               "date": fb.get("date"),
                               "actor_avatars": fb.get("actor_avatars"),
                               "poster_source": poster_source,
                               "source": fb.get("source")})
        entry["meta_fallback"] = True
        entry["meta_written_at"] = time.time()
        entry["fallback_retry_at"] = time.time() + FALLBACK_RETRY_SECONDS
        self._audit("adult_fallback", name,
                    f"欧美无数据源，本地兜底：{fb['title'][:60]}")
        return "fallback"

    def _adult_filename_fallback_key(self, name, entry):
        """The category key one ledger record landed under as a
        code-less filename fallback — "other" （未知） or
        "domestic" (maker-keyword) — or None when the record
        is not such a fallback (feng 2026-12-18). The scrape
        pass rechecks these on the fallback cadence: a
        category-table or prefix change, a western/creator
        shape becoming claimable, or a residue token JavDB now
        indexes upgrades the record wholesale; still unclaimed
        only refreshes the stamp."""
        if not isinstance(entry, dict) or entry.get("code"):
            return None
        if entry.get("creator_pack"):
            # A creator pack's filename conclusion is final
            # (feng 2026-12-22): no source claims generic
            # numbering, so no 30-day recheck job.
            return None
        meta = entry.get("meta") or {}
        if not entry.get("meta_fallback") \
                or meta.get("source") != "filename":
            return None
        key = self._adult_classify_key(name, None)
        return key if key in ("other", "domestic") else None

    def _adult_apply_unknown(self, name, stems_override=None,
                             prefetched=None):
        """Land the filename fallback for an unknown-category
        or keyword-domestic entry (feng 2026-12-18): title
        from the cleaned file
        name, poster from a face-checked frame grab, NFO in
        the filename namespace keyed by the entry name — the
        western fallback's identifier convention. Frame
        failure lands poster-less and never blocks. The record
        keeps the fallback stamps, so the 30-day recheck can
        upgrade it when a source or a category row claims the
        entry later."""
        if not self._side_effects_allowed():
            return "blocked"
        done = self._state.setdefault("adult_done", {})
        entry = done.setdefault(name, {})
        if isinstance(prefetched, dict) and prefetched.get("meta"):
            meta = dict(prefetched["meta"])
            identity = prefetched.get("identity")
        else:
            meta = unknown_meta_from_name(name)
            identity = None
        identity = identity or western_identity_name(
            meta.get("title")) or western_identity_name(name) \
            or name
        pack = (isinstance(prefetched, dict)
                and prefetched.get("category") == "creator") \
            or bool(entry.get("creator_pack"))
        lib_source = "creator-pack" if pack else "filename"
        lib_dir = self._adult_current_lib_dir(
            name, None,
            self._adult_expected_lib_dir(
                name, None, identity, source=lib_source))
        try:
            validate_path(lib_dir, self._adult_library_root,
                          include_root=False)
        except (SafetyError, MetadataError, OSError) as exc:
            raise SafetyError("成人元数据目录无法安全校验") from exc
        stems = self._adult_effective_stems(lib_dir, stems_override)
        poster_source = None
        frame_face = None
        poster_hash = None
        if stems:
            frame_result = self._adult_frame_poster(
                name, lib_dir, self._adult_cover_stems(lib_dir, stems))
            if frame_result:
                poster_source = "frame"
                frame_face = bool(frame_result.get("face"))
                poster_hash = frame_result.get("hash")
            self._adult_write_metadata(lib_dir, stems, meta, name, {})
        lib_dir = self._adult_rename_to_identity(
            name, None, lib_dir, identity=identity,
            source=lib_source)
        self._adult_reconcile_delivered(name, lib_dir, stems)
        entry.pop("meta_missing_until", None)
        entry.pop("meta_missing", None)
        entry.pop("plot_retry", None)
        entry["meta"] = {key: None for key in
                          ("original_title", "date", "tags", "maker",
                           "series", "score", "cover", "title_zh",
                           "plot", "actor_avatars")}
        entry["meta"].update({
            "title": meta.get("title"),
            "actors": [],
            "poster_source": poster_source,
            "poster_hash": poster_hash,
            "poster_frame_face": frame_face,
            "source": "filename"})
        entry["meta_fallback"] = True
        if pack:
            entry["creator_pack"] = True
        entry["meta_written_at"] = time.time()
        entry["fallback_retry_at"] = \
            time.time() + FALLBACK_RETRY_SECONDS
        (self._state.get("adult_organize_hold") or {}).pop(
            name, None)
        if pack:
            self._audit(
                "adult_creator_pack_fallback", name,
                f"创作者整包（通用编号视频）文件名兜底入库："
                f"{str(meta.get('title') or '')[:60]}")
        elif isinstance(prefetched, dict) \
                and prefetched.get("category") == "domestic":
            self._audit(
                "adult_keyword_domestic_fallback", name,
                f"国产厂牌无番号体系，文件名兜底入库："
                f"{str(meta.get('title') or '')[:60]}")
        else:
            self._audit(
                "adult_unknown_fallback", name,
                f"未知类无数据源，文件名兜底入库："
                f"{str(meta.get('title') or '')[:60]}")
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
        if self._adult_has_code_conflict(name):
            self._audit(
                "adult_code_conflict", name,
                "简介补查前复核发现番号冲突，阻断自动查询")
            return SCRAPE_CONFLICT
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
            gained_plot = bool(merged.get("plot")) \
                and not stored.get("plot")
            gained_title = bool(merged.get("title_zh")) \
                and not stored.get("title_zh")
            if gained_plot or gained_title:
                lib_dir = self._adult_current_lib_dir(
                    name, code,
                    self._adult_expected_lib_dir(name, code))
                stems = self._adult_lib_stems(lib_dir)
                if stems:
                    thumbs = self._adult_actor_thumbs(merged, lib_dir)
                    self._adult_write_metadata(lib_dir, stems, merged, code, thumbs)
                    self._adult_reconcile_delivered(name, lib_dir, stems)
                entry["meta"] = {key: merged.get(key) for key in
                                  ("title", "original_title", "date", "actors",
                                   "tags", "maker", "series", "score", "cover",
                                   "title_zh", "plot", "actor_avatars", "poster_source", "poster_hash",
                                   "source", "tpdb_id", "previews")}
                if merged.get("plot") and merged.get("title_zh"):
                    entry.pop("plot_retry", None)
                    self._audit("adult_plot_filled", name,
                                f"番号 {code}，中文标题与简介已补齐")
                    return "ok"
                # Improved but still incomplete (a JP-only page can
                # fill the plot while the Chinese title is still
                # missing): keep the ladder walking instead of
                # dropping the marker — dropping it is what made
                # the ADN-091 title gap permanent.
                with _state_guard(self):
                    retry = entry.setdefault("plot_retry", {"count": 0})
                    retry["count"] = int(retry.get("count", 0)) + 1
                    if retry["count"] >= len(PLOT_RETRY_DELAYS):
                        entry.pop("plot_retry", None)
                    else:
                        retry["retry_at"] = time.time() + \
                            PLOT_RETRY_DELAYS[retry["count"]]
                self._audit("adult_plot_filled", name,
                            f"番号 {code}，中文信息已补上一部分")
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
        """Record one consecutive failure for the serving JavDB lane."""
        label = ("手动令牌通道" if user == _MANUAL_TOKEN_LANE
                 else f"账号 {user}")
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
                f"{label} 连续 {self._ADULT_BREAKER_THRESHOLD} 部"
                "刮削失败（多为 JavDB 限流），该通道冷却 2 小时；"
                "其余账号继续轮巡刮削。")
        elif notify_mode == "all":
            self._notify(
                "浣熊 · JavDB 刮削已暂停",
                f"全部 JavDB 通道都在冷却（最后失败的是 {label}），"
                "刮削暂停，冷却结束自动恢复。")

    @_pass_serialized("_adult_pass_lock")
    def _poster_retry_key(self):
        """The version stamp poster retries key on, or None
        when the user turned them off. Updates ship often
        (feng 2026-12-15), so the default trigger is a major
        release -- the second version digit (feng
        2026-12-15); "minor" retries on third-digit published
        releases. Fourth-digit local iterations never trigger.
        A title stamped with the current key (or a longer stamp
        under it) is not retried until the key moves."""
        mode = getattr(self, "_auto_poster_retry_mode", "major")
        if mode == "off":
            return None
        parts = str(self.plugin_version).split(".")
        if mode == "minor":
            return ".".join(parts[:3])
        return ".".join(parts[:2])

    @staticmethod
    def _adult_retry_image_valid(path):
        if not os.path.isfile(path) or os.path.islink(path):
            return False
        try:
            from PIL import Image

            with Image.open(path) as image:
                image.verify()
            with Image.open(path) as image:
                image.load()
                return image.width > 0 and image.height > 0
        except Exception:
            return False

    def _adult_retry_targets(self, lib_dir, stems):
        cover_stems = self._adult_cover_stems(lib_dir, stems)
        paths = [os.path.join(lib_dir, name) for name in
                 ("poster.jpg", "folder.jpg", "backdrop.jpg",
                  "fanart.jpg", "background.jpg")]
        for stem in cover_stems:
            paths.extend((stem + "-poster.jpg", stem + ".jpg",
                          stem + "-fanart.jpg"))
        if getattr(self, "_media_profile", "feiniu") == "emby" \
                and cover_stems:
            alias_dir = os.path.dirname(cover_stems[0])
            paths.extend(os.path.join(alias_dir, name) for name in
                         ("poster.jpg", "folder.jpg", "backdrop.jpg"))
        return cover_stems, list(dict.fromkeys(paths))

    def _adult_retry_restore_orphans(self, lib_dir, stems):
        _cover_stems, targets = self._adult_retry_targets(lib_dir, stems)
        for target in targets:
            backup = target + ".retry-bak"
            if not os.path.lexists(backup):
                continue
            validate_path(target, self._adult_library_root,
                          include_root=False)
            validate_path(backup, self._adult_library_root,
                          include_root=False)
            if os.path.islink(backup) or not os.path.isfile(backup):
                logger.error(
                    f"浣熊 海报重试备份不是普通文件，保留待检查: {backup}")
                continue
            target_valid = self._adult_retry_image_valid(target)
            backup_valid = self._adult_retry_image_valid(backup)
            if not os.path.lexists(target):
                os.replace(backup, target)
            elif not target_valid and backup_valid:
                os.unlink(target)
                os.replace(backup, target)
            elif target_valid and backup_valid:
                # A valid target beside its backup means a prior retry
                # committed the replacement but stopped before cleanup.
                os.unlink(backup)
                logger.info(
                    f"浣熊 已完成海报重试的备份清理 {backup}")
            elif target_valid:
                os.unlink(backup)
                logger.info(
                    f"浣熊 清理无效海报重试备份 {backup}")
            else:
                logger.warning(
                    f"浣熊 海报重试目标及备份均无法解码，保留待检查: "
                    f"{target}, {backup}")

    def _adult_retry_has_new_poster(self, name, code, fallback_dir):
        lib_dir = self._adult_current_lib_dir(
            name, code, fallback_dir)
        stems = self._adult_effective_stems(lib_dir, None)
        cover_stems, _targets = self._adult_retry_targets(lib_dir, stems)
        return bool(cover_stems) and all(
            self._adult_retry_image_valid(stem + "-poster.jpg")
            for stem in cover_stems)

    def _adult_retry_poster(self, name):
        """One poster-retry job: fresh conclusion first, old
        art kept until the new landing succeeds.

        The routed conclusion is fetched BEFORE anything on
        disk moves: a definite miss stamps the tried version
        and leaves the entry exactly as it was (the fallback
        poster stays). On a hit the current sidecar images are
        renamed aside, the conclusion lands through the normal
        apply path (which would otherwise skip existing poster
        files), and the backups are dropped; any failure
        restores them, so a retry can never leave a title
        posterless or with a half-written record."""
        if self._adult_has_code_conflict(name):
            self._audit(
                "adult_code_conflict", name,
                "海报重刮前复核发现番号冲突，阻断自动查询")
            return SCRAPE_CONFLICT
        entry = self._state.get("adult_done", {}).get(name) or {}
        code = entry.get("code")
        lib_dir = self._adult_current_lib_dir(
            name, code, self._adult_expected_lib_dir(name, code))
        stems = self._adult_effective_stems(lib_dir, None)
        validate_path(lib_dir, self._adult_library_root,
                      include_root=False)
        self._adult_retry_restore_orphans(lib_dir, stems)
        meta = self._adult_scrape_routed(name, code)
        if meta is None:
            with _state_guard(self):
                entry["poster_retry_version"] = (
                    self._poster_retry_key())
            self._audit("adult_poster_retry_miss", name,
                        f"番号 {code} 本版重刮仍无结论，保留原海报")
            return "skip"
        backups = []
        cover_stems, target_paths = self._adult_retry_targets(
            lib_dir, stems)
        previous_source = ((entry.get("meta") or {})
                           .get("poster_source"))
        previous_entry = copy.deepcopy(entry)

        def restore_backups(restore_entry):
            current_dir = self._adult_current_lib_dir(
                name, code, lib_dir)
            if not os.path.isdir(current_dir):
                current_dir = lib_dir
            for src, dst in backups:
                rel = os.path.relpath(src, lib_dir)
                current_src = os.path.join(current_dir, rel)
                current_dst = current_src + ".retry-bak"
                if not os.path.lexists(current_dst) and os.path.lexists(dst):
                    current_src, current_dst = src, dst
                try:
                    if os.path.lexists(current_src):
                        os.unlink(current_src)
                    if os.path.lexists(current_dst):
                        os.replace(current_dst, current_src)
                except OSError:
                    logger.warning(
                        f"浣熊 海报重刮恢复旧图失败 {name}: {current_src}")
            if restore_entry:
                entry.clear()
                entry.update(previous_entry)
            else:
                had_old_poster = any(
                    os.path.basename(src) == "poster.jpg"
                    or os.path.basename(src).endswith("-poster.jpg")
                    for src, _dst in backups)
                retained_source = previous_source or (
                    "existing" if had_old_poster else None)
                current_meta = entry.setdefault("meta", {})
                if retained_source:
                    current_meta["poster_source"] = retained_source
                if "poster_detail" in previous_entry.get("meta", {}):
                    current_meta["poster_detail"] = copy.deepcopy(
                        previous_entry["meta"]["poster_detail"])
                else:
                    current_meta.pop("poster_detail", None)

        try:
            validate_path(lib_dir, self._adult_library_root,
                          include_root=False)
            for src in target_paths:
                validate_path(src, self._adult_library_root,
                              include_root=False)
                if os.path.lexists(src):
                    if os.path.islink(src) or not os.path.isfile(src):
                        raise SafetyError("海报重试目标不是普通文件")
                    dst = src + ".retry-bak"
                    validate_path(dst, self._adult_library_root,
                                  include_root=False)
                    if os.path.lexists(dst):
                        raise SafetyError("存在未处理的海报重试备份")
                    os.replace(src, dst)
                    backups.append((src, dst))
            result = self._adult_apply_scrape(
                name, prefetched=("meta", meta))
            if result not in ("ok", "fallback") \
                    or not self._adult_retry_has_new_poster(
                        name, code, lib_dir):
                # No decodable new poster: keep the old art and
                # its recorded source, stamp this version as
                # tried, and skip -- never abort the pass.
                restore_backups(restore_entry=False)
                with _state_guard(self):
                    entry["poster_retry_version"] = (
                        self._poster_retry_key())
                self._audit(
                    "adult_poster_retry_no_poster", name,
                    f"番号 {code} 本版重刮未生成可解码的新海报，"
                    "保留原海报")
                return "skip"
        except Exception:
            restore_backups(restore_entry=True)
            raise
        for src, dst in backups:
            current_dir = self._adult_current_lib_dir(
                name, code, lib_dir)
            current_src = os.path.join(
                current_dir, os.path.relpath(src, lib_dir))
            current_dst = current_src + ".retry-bak"
            replaced = self._adult_retry_image_valid(current_src)
            if not replaced:
                try:
                    if os.path.lexists(current_src):
                        os.unlink(current_src)
                    if os.path.lexists(current_dst):
                        os.replace(current_dst, current_src)
                    elif os.path.lexists(dst):
                        os.replace(dst, src)
                except OSError as exc:
                    logger.warning(
                        f"浣熊 海报重刮恢复未替换资源失败 {name}: "
                        f"{current_src}: {type(exc).__name__}")
                continue
            try:
                if os.path.lexists(current_dst):
                    os.unlink(current_dst)
                elif os.path.lexists(dst):
                    os.unlink(dst)
            except OSError as exc:
                logger.warning(
                    f"浣熊 海报重刮备份清理失败 {name}: "
                    f"{current_dst}: {type(exc).__name__}")
        with _state_guard(self):
            entry["poster_retry_version"] = (
                self._poster_retry_key())
        new_source = ((entry.get("meta") or {})
                      .get("poster_source"))
        self._audit("adult_poster_retry", name,
                    f"番号 {code} 海报来源更新为 {new_source}")
        logger.info(
            f"浣熊 海报重刮 {code}: 来源 {new_source}")
        return result

    def _adult_scrape_pass(self, limit=3):
        if self._adult_scrape_busy or not self._adult_ready or not self._side_effects_allowed():
            return
        # Gate on the same predicate the organize flow uses
        # (review 主-3): backfill — missing-meta rescans, fallback
        # rechecks and plot retries — lives in this pass. A
        # TPDB-only configuration (no JavDB accounts) also runs
        # the pass: western jobs are its only work then. A
        # Javrate-only configuration likewise runs it: domestic
        # jobs (and their fallback rechecks) are its work, and
        # signature-shaped creator jobs ride the same mirror
        # transport (the creator accessor checks availability
        # itself).
        if not self._adult_scrape_configured() \
                and not self._adult_tpdb_enabled() \
                and not self._adult_javrate_available():
            return
        self._adult_scrape_busy = True
        try:
            done = self._state.get("adult_done", {})
            failed = self._state.setdefault("adult_scrape_failed", {})
            now = time.time()
            if now < float(self._state.get("adult_scrape_global_retry_at", 0) or 0):
                return
            code_conflicts = self._state.get(
                "adult_code_conflicts") or {}

            def _job_eligible(entry_name, entry):
                if entry_name in code_conflicts:
                    return False
                if entry.get("creator_pack"):
                    return False
                # Code-bearing entries ride the JavDB route;
                # code-less western entries ride TPDB, and only
                # when the backup source is configured; code-less
                # creator entries ride the creator entry on
                # their signature shape alone; the residue —
                # Japanese-leaning unknowns no route claims —
                # rides JavDB when it is configured.
                if entry.get("code"):
                    return True
                if self._adult_tpdb_enabled() and \
                        self._adult_category(entry_name, None) == "western":
                    return True
                if self._adult_creator_for(entry_name) is not None:
                    return True
                if self._adult_filename_fallback_key(
                        entry_name, entry):
                    # Code-less filename fallback （未知 or
                    # keyword-domestic): the 30-day recheck
                    # re-judges the category and the residue
                    # token, so the job exists even when no
                    # token or no JavDB account does — the
                    # apply refreshes the stamp without
                    # spending a query in that case.
                    return True
                return self._adult_scrape_configured() and \
                    residue_search_token(entry_name) is not None

            todo = [name for name, entry in done.items()
                    if _job_eligible(name, entry) and not entry.get("meta")
                    and now >= float(entry.get("meta_missing_until", 0) or 0)
                    and now >= float(entry.get("creator_retry_at", 0) or 0)
                    and now >= float(entry.get("residue_retry_at", 0) or 0)
                    and now >= float(failed.get(name, {}).get("retry_at", 0) or 0)]
            jobs = [(name, False) for name in todo]
            jobs += [(name, False) for name, entry in done.items()
                     if _job_eligible(name, entry) and entry.get("meta_fallback")
                     and now >= float(entry.get("fallback_retry_at", 0) or 0)
                     and now >= float(entry.get("creator_retry_at", 0) or 0)
                     and now >= float(entry.get("residue_retry_at", 0) or 0)
                     and now >= float(failed.get(name, {}).get(
                         "retry_at", 0) or 0)]
            jobs += [(name, True) for name, entry in done.items()
                     if name not in code_conflicts
                     and entry.get("code") and entry.get("meta")
                     and (not (entry.get("meta") or {}).get("plot")
                          or not (entry.get("meta") or {}).get("title_zh"))
                     and entry.get("plot_retry")
                     and now >= float((entry.get("plot_retry") or {}).get("retry_at", 0) or 0)]
            if self._poster_retry_key() is not None:
                # Poster retry (feng 2026-12-15): after a version
                # upgrade, titles whose poster came from a
                # fallback (frame / horizontal reuse / preview
                # rescue / actor image) get one fresh scrape per
                # version, so pipeline improvements reach the
                # existing library without the user hunting
                # titles down. The tried-version stamp on the
                # entry keeps a title whose source still has no
                # direct poster from retrying every tick.
                jobs += [(name, "poster") for name, entry
                         in done.items()
                         if name not in code_conflicts
                         and entry.get("code") and entry.get("meta")
                         and not _poster_is_direct(
                             (entry.get("meta") or {})
                             .get("poster_source"))
                         and not str(entry.get(
                             "poster_retry_version") or "")
                         .startswith(
                             self._poster_retry_key() + ".")
                         and entry.get("poster_retry_version")
                         != self._poster_retry_key()
                         and now >= float(
                             failed.get(name, {})
                             .get("retry_at", 0) or 0)]
            processed = 0
            for name, job_kind in jobs[:max(1, min(int(limit), 20))]:
                is_plot_retry = job_kind is True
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
                entry_code = (done.get(name) or {}).get("code")
                is_domestic = bool(entry_code) and \
                    self._adult_category(name, entry_code) == "domestic"
                is_creator = not entry_code and \
                    self._adult_creator_for(name) is not None
                fallback_key = not entry_code and \
                    self._adult_filename_fallback_key(
                        name, done.get(name) or {})
                is_unknown_recheck = (
                    bool(fallback_key) and (
                        fallback_key == "domestic"
                        or not (self._adult_scrape_configured()
                                and residue_search_token(name)))
                ) or (not entry_code and self._adult_classify_key(
                    name, None) == "domestic")
                # 国产 job 走 Javrate 直查：不取 JavDB 账号、不等
                # 标题槽、不记账号成败（feng 2026-12-03 品类
                # 直查；形状与欧美 job 不占账号相同）。无番号
                # 创作者 job 走镜像直查，同样不占账号。
                user = None if (is_domestic or is_creator
                                or is_unknown_recheck) \
                    else self._adult_peek_user()
                if user is None and not is_domestic \
                        and not is_creator \
                        and not is_unknown_recheck and not (
                        self._adult_tpdb_enabled()
                        and self._adult_category(
                            name, entry_code)
                        == "western"):
                    if not self._adult_pool():
                        # No JavDB route at all (TPDB-only setup):
                        # this job's route is off — skip it, other
                        # jobs may still have a live route.
                        continue
                    # Every account is cooling down: stop quietly;
                    # the cooldown stamps say when to resume.
                    break
                served_by = user
                if user is not None:
                    self._adult_wait_title_slot(user)
                    # Commit the peeked account as this title's
                    # account, so the scrape sticks to it and the
                    # rotation at the end of the loop advances from
                    # it (peek alone never moves the cursor).
                    self._adult_current_user = user
                try:
                    if job_kind == "poster":
                        result = self._adult_retry_poster(name)
                    else:
                        result = self._adult_apply_scrape(name)
                    # _adult_apply_scrape returns ok/fallback/skip/
                    # blocked — the "missing" outcome checked here
                    # before never occurs (review 主-12).
                    if result in ("ok", "fallback", "skip"):
                        failed.pop(name, None)
                        if served_by is not None:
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
                    retry_label = time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(retry_at))
                    self._notify(
                        "浣熊 · JavDB 限流",
                        f"JavDB 请求受限，将在约 {int(retry_after)} 秒后重试"
                        f"（下次时间 {retry_label}）。")
                    processed += 1
                    self._save_state()
                    break
                except JavDBError as exc:
                    fail = failed.setdefault(name, {"count": 0})
                    fail["count"] = min(int(fail.get("count", 0)) + 1, 12)
                    fail["reason"] = str(exc)[:120]
                    if served_by is not None:
                        self._adult_note_scrape_failure(served_by)
                    retry_at = time.time() + min(
                        300 * (2 ** (fail["count"] - 1)), 86400)
                    fail["retry_at"] = retry_at
                    retry_label = time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(retry_at))
                    logger.warning(
                        f"浣熊 JavDB 刮削暂时失败 {name}: {exc}；"
                        f"下次重试 {retry_label}")
                except Exception as exc:
                    fail = failed.setdefault(name, {"count": 0})
                    fail["count"] = min(int(fail.get("count", 0)) + 1, 12)
                    fail["reason"] = type(exc).__name__
                    retry_at = time.time() + min(
                        300 * (2 ** (fail["count"] - 1)), 86400)
                    fail["retry_at"] = retry_at
                    retry_label = time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(retry_at))
                    logger.warning(
                        f"浣熊 成人刮削或落盘暂时失败 {name}: "
                        f"{type(exc).__name__}；下次重试 {retry_label}")
                if served_by is not None:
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

