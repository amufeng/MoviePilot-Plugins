# -*- coding: utf-8 -*-
"""Adult cover pipeline: DMM official poster -> DMM
jacket -> AVE bigcover -> JavDB covers -> borrowed
jacket / actor photo, YuNet face-union cropping, the
shared actor-avatar pool and verified image writes
(split from adult_mixin in v0.9.75 — pure code
motion).
"""
import os
import re
from .adult import atomic_write_bytes
from .facedetect import detect_faces
from .javdb import JavDBProtocolError
from .metadata import (CoverFetchError, ave_bigcover_urls,
                       build_poster, dmm_cid_candidates, dmm_image_url,
                       jacket_acceptable, portrait_acceptable,
                       safe_fetch_cover)
from .safety import SafetyError, validate_path, verify_written_file


class AdultCoverMixin:
    def _fetch_cover(self, url, proxies=None):
        """safe_fetch_cover with the transport chosen by route: the
        direct path pins the connection to the DNS answer the SSRF
        check validated (review 2026-11-30 J-3); the proxied path
        resolves at the (trusted) proxy and cannot pin."""
        return safe_fetch_cover(
            url, self._jdb_request, proxies=proxies,
            transport=None if proxies else "pinned")

    def _adult_fetch_cover(self, url):
        """Download only recognizable image content; never persist HTML as a poster."""
        if not self._side_effects_allowed():
            raise RuntimeError("试运行或安全状态下不写入封面")
        try:
            return self._fetch_cover(url, proxies=self._jdb_proxies())
        except CoverFetchError as exc:
            raise JavDBProtocolError() from exc

    def _dmm_proxies(self):
        # DMM 的图床从插件容器直连不通、走 MoviePilot 全局代理可达
        # （2026-11-28 实测）；没有全局代理时退回环境代理/直连。
        try:
            from app.core.config import settings

            proxies = getattr(settings, "PROXY", None)
            if proxies:
                return proxies
        except Exception:
            pass
        return self._jdb_proxies()

    def _adult_dmm_image(self, code, kind):
        """Fetch a ready-made DMM image for a catalogue number.

        kind "ps" is the official portrait poster, "pl" the full
        jacket at high resolution. Returns validated image bytes or
        None — every failure (no cid for this code form, host
        unreachable, placeholder-sized poster) simply means the
        caller falls back to cropping the JavDB cover. The padded
        cid is tried first, then the depadded variant.
        """
        cids = dmm_cid_candidates(code)
        if not cids:
            return None
        gate = portrait_acceptable if kind == "ps" else jacket_acceptable
        for candidate in cids:
            url = dmm_image_url(candidate, kind)
            for proxies in (self._dmm_proxies(), None):
                try:
                    data = self._fetch_cover(url, proxies=proxies)
                except CoverFetchError as exc:
                    if exc.status == 404:
                        break  # the origin's own 404: this cid does not
                        # exist — the other route would only re-ask it
                    continue
                except Exception:
                    continue
                if gate(data):
                    return data
                break  # fetched but failed the gate — no proxy retry
        return None

    def _adult_ave_jacket(self, code):
        """Fetch the AVEntertainments bigcover jacket for a number.

        Second only to DMM in the poster chain (feng's ranking,
        2026-11-29): AVEntertainments retails the uncensored export
        lines FANZA never carried, so for those older titles this is
        the only full jacket that exists. The URL is a pure function
        of the number, no catalogue lookup needed. Returns validated
        jacket bytes or None — a 404 or an undersized image simply
        falls through to the next source.
        """
        for url in ave_bigcover_urls(code):
            for proxies in (None, self._dmm_proxies()):
                try:
                    data = self._fetch_cover(url, proxies=proxies)
                except CoverFetchError as exc:
                    if exc.status == 404:
                        break  # the origin's own 404 for this host —
                        # re-asking it over the other route cannot help
                    continue
                except Exception:
                    continue
                if jacket_acceptable(data):
                    return data
                break  # fetched but failed the gate — no proxy retry
        return None

    def _adult_write_image(self, target, payload):
        """Write one library image through the safety gate.

        Review S-9: the main cover path validated its targets, but
        the borrowed-cover, fallback-poster, AVE and avatar-pool
        paths called atomic_write_bytes bare. Every image write now
        validates the target against the library root first and
        re-verifies the written file afterwards.
        """
        validate_path(target, self._adult_library_root, include_root=False)
        atomic_write_bytes(target, payload)
        verify_written_file(target, self._adult_library_root)

    def _adult_actors_pool_dir(self):
        """The shared actor-avatar pool: ``<library root>/.actors``.

        One copy of each actor's photo lives here and every title's
        NFO references it (feng's rule, 2026-11-29), instead of a
        private duplicate inside each title folder.
        """
        return os.path.join(self._adult_library_root, ".actors")

    def _adult_pool_avatar(self, actor):
        """Pooled avatar path for an actor, or None when the pool has
        no usable photo for her yet. A file counts as usable when it
        exists and starts with a real image signature — JPEG, PNG,
        GIF or WebP. (Not JPEG-only: a few actors' JavDB avatars are
        PNG bytes under a .jpg name, and a JPEG-only check would
        re-download those on every scrape forever.)"""
        safe = re.sub(r'[\\/:*?"<>|]', "_", str(actor)).strip() or "actor"
        target = os.path.join(self._adult_actors_pool_dir(), safe + ".jpg")
        try:
            with open(target, "rb") as fh:
                head = fh.read(12)
        except OSError:
            return None
        if head[:2] == b"\xff\xd8" or head[:4] == b"\x89PNG" \
                or head[:4] == b"GIF8" or (
                head[:4] == b"RIFF" and head[8:12] == b"WEBP"):
            return target
        return None

    def _adult_actor_thumbs(self, meta, lib_dir):
        """Resolve actor avatar images for an NFO from the shared pool.

        JavDB's image CDN serves avatar bytes XOR-wrapped just like
        the covers, so a remote URL in the NFO would hand 飞牛
        undecodable bytes (verified 2026-11-28: it retries, then
        gives up and the actor shows no photo). Avatars therefore
        live as local files in the shared pool
        ``<library root>/.actors/<name>.jpg`` and every NFO points at
        the pooled file, which 飞牛 copies into its own image store.
        The pool is checked FIRST for each actor: a photo already
        pooled by an earlier title is referenced as-is — no service
        lookup, no download, no duplicate work. Only a pool miss with
        a known avatar URL downloads (once, into the pool).
        Per-actor failures simply omit that actor's thumb.
        """
        avatars = meta.get("actor_avatars") or {}
        thumbs = {}
        actors_dir = self._adult_actors_pool_dir()
        for actor in meta.get("actors") or []:
            pooled = self._adult_pool_avatar(actor)
            if pooled:
                thumbs[actor] = pooled
                continue
            url = avatars.get(actor)
            if not url:
                continue
            safe = re.sub(r'[\\/:*?"<>|]', "_", str(actor)).strip() or "actor"
            target = os.path.join(actors_dir, safe + ".jpg")
            try:
                data = self._adult_fetch_cover(url)
            except Exception:
                data = None
            if data:
                try:
                    os.makedirs(actors_dir, exist_ok=True)
                    self._adult_write_image(target, data)
                    thumbs[actor] = target
                except (OSError, SafetyError):
                    pass
        return thumbs

    def _adult_place_cover_images(self, stems, cover_url, code=None):
        """Place the two cover images for each video stem.

        <stem>-poster.jpg is the portrait poster Feiniu reads;
        <stem>.jpg is the full jacket Feiniu reads as the backdrop,
        and doubles as the archive copy — there is no separate
        folder.jpg. Existing files are kept; repeated stems hardlink
        to the first file written per kind.

        Poster pipeline (v0.9.30, following the mainstream scrapers —
        see the research summary in metadata.build_poster): the
        ready-made DMM portrait wins whenever it exists and passes
        the size gate; cropping is only the fallback, positioned by
        face detection when available so a fixed crop never slices a
        face, and verified before it ships. When DMM's high-res
        jacket is reachable it also replaces the backdrop and becomes
        the crop source. Second only to DMM (v0.9.41, feng's
        ranking): the AVEntertainments bigcover jacket — the export
        lines' only full jacket — takes the same crop-source role
        when DMM has nothing. Returns a short tag naming the poster
        source ("dmm", "ave", "face", "face-wide", "panel", "center",
        "asis", "original", with a "-redo" suffix when the face
        check forced a rebuild), recorded on the entry for later
        diagnosis.

        The JavDB cover arrives as its URL, not its bytes, and is
        downloaded lazily at the first branch that actually needs
        it （审计 发现11）: beside a ready-made DMM portrait it is
        the backdrop, and when no higher source has the title it is
        the crop source and backdrop. On the DMM-pl and AVE branches
        the bytes are never used at all — callers used to download
        them up front and throw them away. A lazy download failure
        raises exactly as the old up-front download did, before any
        file is written.
        """
        poster_bytes = None
        source = "crop"
        hi_jacket = None
        if code:
            try:
                poster_bytes = self._adult_dmm_image(code, "ps")
            except Exception:
                poster_bytes = None
            if poster_bytes is not None:
                source = "dmm"
            else:
                try:
                    hi_jacket = self._adult_dmm_image(code, "pl")
                except Exception:
                    hi_jacket = None
        ave_jacket = None
        if poster_bytes is None and hi_jacket is None and code:
            try:
                ave_jacket = self._adult_ave_jacket(code)
            except Exception:
                ave_jacket = None
        if hi_jacket is not None:
            backdrop_bytes = crop_bytes = hi_jacket
        elif ave_jacket is not None:
            backdrop_bytes = crop_bytes = ave_jacket
        else:
            backdrop_bytes = crop_bytes = self._adult_fetch_cover(
                cover_url)
        if poster_bytes is None:
            faces = detect_faces(crop_bytes)
            poster_bytes, source = build_poster(crop_bytes, code,
                                                faces)
            if faces and source in ("face", "face-wide", "wrap"):
                # yamdc's check: the finished poster must still
                # contain a face; if detection finds none there, the
                # window was wrong — rebuild with the fixed crop.
                poster_faces = detect_faces(poster_bytes)
                if poster_faces is not None and not poster_faces:
                    poster_bytes, kind = build_poster(crop_bytes, code,
                                                      None)
                    source = kind + "-redo"
            if ave_jacket is not None:
                # The crop source was the AVE jacket — but keep the
                # redo marker when the face check forced a rebuild
                # (review 主-11: this used to overwrite it with a
                # plain "ave", erasing the diagnostic).
                source = "ave-redo" if source.endswith("-redo") else "ave"
        first = {}
        for stem in stems:
            for suffix, payload in (("-poster.jpg", poster_bytes),
                                    (".jpg", backdrop_bytes)):
                target = stem + suffix
                validate_path(target, self._adult_library_root, include_root=False)
                if os.path.lexists(target):
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                if suffix not in first:
                    atomic_write_bytes(target, payload)
                    first[suffix] = target
                    verify_written_file(target, self._adult_library_root)
                else:
                    os.link(first[suffix], target)
                    first_stat = os.lstat(first[suffix])
                    verify_written_file(
                        target, self._adult_library_root,
                        (first_stat.st_dev, first_stat.st_ino))
        return source

    @staticmethod
    def _adult_tight_portrait(jacket, faces):
        """Crop a head-and-shoulders portrait around the main face.

        Borrowed-cover posters use this instead of the standard
        poster window: the standard window keeps the jacket's full
        height and with it the other title's cover text, while a
        tighter window around the front panel's face frames the
        actor herself. Returns poster bytes, or None when no face
        qualifies or the window would cut the face.
        """
        try:
            import io
            from PIL import Image
            with Image.open(io.BytesIO(jacket)) as image:
                image.load()
                width, height = image.size
                rgb = image.convert("RGB")
        except Exception:
            return None
        front = [f for f in faces if f[0] + f[2] / 2 >= width * 0.4]
        if not front:
            return None
        # The detector reports a real face as several overlapping
        # fragments on these covers, so frame the union of the
        # front-zone fragments, not any single box; the window is at
        # least 62% of the jacket height so a partial fragment still
        # yields a head-and-shoulders portrait.
        ux0 = min(f[0] for f in front)
        uy0 = min(f[1] for f in front)
        ux1 = max(f[0] + f[2] for f in front)
        uy1 = max(f[1] + f[3] for f in front)
        win_h = min(height, max((uy1 - uy0) * 2.6, height * 0.62))
        win_w = win_h * 0.70
        if win_w >= width or win_h >= height:
            return None
        if win_w < 200:
            # a borrowed crop must beat the 125px avatar it replaces
            return None
        cx = (ux0 + ux1) / 2
        left = min(max(cx - win_w / 2, 0), width - win_w)
        top = min(max(uy0 - win_h * 0.15, 0), height - win_h)
        if (ux0 < left + 2 or uy0 < top + 2
                or ux1 > left + win_w - 2
                or uy1 > top + win_h - 2):
            return None
        out = io.BytesIO()
        rgb.crop((int(left), int(top), int(left + win_w),
                  int(top + win_h))).save(out, "JPEG", quality=88)
        return out.getvalue()

    def _adult_borrowed_jacket(self, code, cover_url):
        """Best jacket bytes for a borrowed cover.

        DMM's jacket first, at a relaxed size gate: older titles
        ship 800px jackets, below the main pipeline's 1200px
        gate. Then the filmography cover_url: it is already in
        hand from the actor's title list and measures 800px in
        practice — comfortably past the borrowed-cover portrait
        gate downstream (face-union window at least 200px wide;
        production sampling: 6 of 8 straight through, zero size
        rejections) — so it no longer sits behind a full JavDB
        scrape of the candidate （审计 发现10）. The scrape is
        the last resort, run under the scrape pass's accounting
        discipline via _adult_borrowed_scrape. Each source's
        failure falls through to the next; None when nothing
        fetchable.
        """
        for candidate in dmm_cid_candidates(code) or []:
            url = dmm_image_url(candidate, "pl")
            for proxies in (self._dmm_proxies(), None):
                try:
                    data = self._fetch_cover(url, proxies=proxies)
                except CoverFetchError as exc:
                    if exc.status == 404:
                        break  # origin 404: no such cid on either route
                    continue
                except Exception:
                    continue
                if data and self._image_width(data) >= 700:
                    return data
                break  # fetched but too small — no proxy retry
        if cover_url:
            try:
                data = self._adult_fetch_cover(cover_url)
            except Exception:
                data = None
            if data:
                return data
        meta = self._adult_borrowed_scrape(code)
        if meta and meta.get("cover"):
            try:
                data = self._adult_fetch_cover(meta["cover"])
            except Exception:
                data = None
            if data:
                return data
        return None

    @staticmethod
    def _image_width(data):
        try:
            import io
            from PIL import Image
            with Image.open(io.BytesIO(data)) as image:
                return image.size[0]
        except Exception:
            return 0

    def _adult_fallback_cover_poster(self, actor, own_code, lib_dir,
                                     stems, actors=None):
        """Borrow the lead actor's best-known cover as a poster.

        Walks the actor's hit-sorted titles; for each, takes the
        high-resolution DMM jacket when reachable, else the
        title-list cover already in hand, else the JavDB detail
        jacket (full scrape, last resort), and crops a tight
        portrait around her face. Only a
        face-verified crop ships — a fixed crop of someone else's
        cover could frame a back-cover still or a title block — and
        the finished poster must still contain a face (the same
        post-crop check the main poster pipeline runs). The portrait
        doubles as the backdrop: the borrowed jacket itself carries
        another title's artwork, so it is never placed as-is.
        Returns True when a poster was written.
        """
        for code, cover_url in self._adult_actor_titles(actor, actors=actors)[:5]:
            if code.upper() == str(own_code or "").upper():
                continue
            jacket = self._adult_borrowed_jacket(code, cover_url)
            if not jacket:
                continue
            faces = detect_faces(jacket)
            if not faces:
                continue
            poster = self._adult_tight_portrait(jacket, faces)
            if poster is None:
                continue
            poster_faces = detect_faces(poster)
            if poster_faces is not None and not poster_faces:
                continue
            for stem in stems:
                self._adult_write_image(
                    os.path.join(lib_dir, f"{stem}-poster.jpg"), poster)
                self._adult_write_image(
                    os.path.join(lib_dir, f"{stem}.jpg"), poster)
            return True
        return False

    def _adult_fallback_poster(self, url, lib_dir, stems):
        """Write the lead actor's JavDB photo as a fallback poster.

        The photo is centre-cropped to the portrait ratio for
        <stem>-poster.jpg; the photo itself becomes <stem>.jpg.
        Returns True when images were written.
        """
        raw = self._adult_fetch_cover(url)
        if not raw:
            return False
        return self._adult_fallback_poster_bytes(raw, lib_dir, stems)

    def _adult_fallback_poster_bytes(self, raw, lib_dir, stems):
        """Fallback poster from already-fetched photo bytes (a fresh
        download, or the shared pool's copy of the actor's photo)."""
        try:
            import io
            from PIL import Image
            with Image.open(io.BytesIO(raw)) as image:
                image = image.convert("RGB")
                width, height = image.size
                target = height * 0.70
                if width > target:
                    left = int((width - target) / 2)
                    poster_img = image.crop(
                        (left, 0, int(left + target), height))
                else:
                    poster_img = image
                buffer = io.BytesIO()
                poster_img.save(buffer, "JPEG", quality=88)
                poster = buffer.getvalue()
        except Exception:
            return False
        for stem in stems:
            self._adult_write_image(
                os.path.join(lib_dir, f"{stem}-poster.jpg"), poster)
            self._adult_write_image(
                os.path.join(lib_dir, f"{stem}.jpg"), raw)
        return True

    def _adult_place_ave_images(self, stems, jacket, code):
        """Write the AVEntertainments jacket as an entry's two images.

        The poster is cropped from the jacket by the same pipeline
        the main scrape uses (face-positioned when detection works,
        face-verified before it ships); the jacket itself becomes
        the backdrop. Existing files are replaced — unlike the main
        pipeline's keep-existing rule, this runs on the fallback
        path, where it must be able to supersede a borrowed poster.
        """
        faces = detect_faces(jacket)
        poster, kind = build_poster(jacket, code, faces)
        if faces and kind in ("face", "face-wide"):
            poster_faces = detect_faces(poster)
            if poster_faces is not None and not poster_faces:
                poster, kind = build_poster(jacket, code, None)
        for stem in stems:
            self._adult_write_image(stem + "-poster.jpg", poster)
            self._adult_write_image(stem + ".jpg", jacket)
        return "ave"

